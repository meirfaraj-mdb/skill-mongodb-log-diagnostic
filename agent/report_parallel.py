"""Overlap the model calls of the report stage; everything else still runs one piece at a time.

A node report is mostly waiting for the model, so the nodes (and the clusters of a project) wait together.
The rest of the stage (evidence, matplotlib graphs, storage clients, notifications, PDF) is not written for
threads: it runs under ``turn``, a process-wide lock that is given up only during a model call.

``slots`` limits the node reports in progress and the cluster-summary calls of the whole process. A thread
never waits for a slot while it holds the turn, so the two cannot deadlock.
"""
from __future__ import annotations

import contextlib
import os
import threading

from .common import logger

AUTO_CALLS = 4
_REMOTE = {"vertex", "bedrock", "anthropic"}  # a local model has one engine: overlapping calls gain nothing
# A node in progress keeps its parsed extract in memory; another one starts only with this much left.
MIN_FREE_MB = 1000


def calls(config: dict) -> int:
    """Model calls at the same time: MONGODB_LOG_DIAG_REPORT_CONCURRENCY, or auto (4 for a remote provider)."""
    setting = os.environ.get("MONGODB_LOG_DIAG_REPORT_CONCURRENCY", "auto").strip().lower() or "auto"
    if setting == "auto":
        return AUTO_CALLS if config.get("llm_provider") in _REMOTE else 1
    return max(1, int(setting))


class Turn:
    """Lock for the code between model calls. ``hold`` does nothing in a thread that already has it."""

    def __init__(self):
        self._lock, self._local = threading.Lock(), threading.local()

    @contextlib.contextmanager
    def hold(self):
        if getattr(self._local, "held", False):
            yield
            return
        self._lock.acquire()
        self._local.held = True
        try:
            yield
        finally:
            self._local.held = False
            self._lock.release()

    @contextlib.contextmanager
    def released(self):
        if not getattr(self._local, "held", False):
            yield
            return
        self._local.held = False
        self._lock.release()
        try:
            yield
        finally:
            self._lock.acquire()
            self._local.held = True


class Slots:
    def __init__(self, free_mb=None):
        self._cond, self.active, self._free_mb = threading.Condition(), 0, free_mb

    def _memory_ok(self) -> bool:
        if self._free_mb is None:
            from .extract_stage import _free_memory_mb as free_mb
        else:
            free_mb = self._free_mb
        free = free_mb()
        return free is None or free >= MIN_FREE_MB

    @contextlib.contextmanager
    def take(self, limit: int, memory: bool = False):
        """``memory``: also wait for free memory, unless nothing else is running (always makes progress)."""
        with self._cond:
            waited = False
            while self.active and (self.active >= limit or (memory and not self._memory_ok())):
                if self.active < limit and not waited:
                    waited = True
                    logger.info("Report concurrency: under %d MB free, next node waits (%d running)",
                                MIN_FREE_MB, self.active)
                self._cond.wait(5)
            self.active += 1
        try:
            yield
        finally:
            with self._cond:
                self.active -= 1
                self._cond.notify_all()


turn, slots = Turn(), Slots()


class Overlapping:
    """The LLM with the turn given up during ``generate``. ``limit``: take a slot too (cluster summaries; the
    node reports already have one)."""

    def __init__(self, llm, limit: int | None = None):
        self._llm, self._limit = llm, limit

    def __getattr__(self, name):
        return getattr(self._llm, name)

    def generate(self, system_prompt: str, user_content: str) -> str:
        with turn.released():
            with slots.take(self._limit) if self._limit else contextlib.nullcontext():
                return self._llm.generate(system_prompt, user_content)
