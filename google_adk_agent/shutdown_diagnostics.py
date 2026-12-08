"""SIGTERM and heartbeat diagnostics for long ADK pipeline stages on Agent Engine.

A stage runs in a worker thread (asyncio.to_thread). When the Agent Engine request that started it
ends (request time limit, client disconnect), the awaiting task is cancelled but the thread is NOT:
the stage keeps running on an instance that now has no active request, until Agent Engine stops the
instance (idle scale-down, revision rollout) with SIGTERM.

These logs show which case happened:
- ``ADK stage heartbeat`` every MONGODB_LOG_DIAG_ADK_HEARTBEAT_SECONDS (default 60, 0 disables);
- ``ADK stage request ended`` when the request side is cancelled while the thread keeps working;
- ``ADK stage finished after its request ended`` when such a detached stage completes;
- ``SIGTERM received`` with the active stages, their elapsed time and the process uptime.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import os
import signal
import threading
import time

logger = logging.getLogger(__name__)

_PROCESS_STARTED = time.monotonic()
_LOCK = threading.Lock()
_ACTIVE: dict[int, dict] = {}
_IDS = itertools.count(1)
_HEARTBEAT: threading.Thread | None = None
_WARNED_NOT_MAIN = False


def _heartbeat_seconds() -> float:
    raw = os.environ.get("MONGODB_LOG_DIAG_ADK_HEARTBEAT_SECONDS", "60").strip()
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return 60.0


def active_stages() -> list[str]:
    now = time.monotonic()
    with _LOCK:
        items = list(_ACTIVE.values())
    return [f"{i['stage']}(log_date={i['log_date']} elapsed_s={now - i['started']:.0f} "
            f"request_open={i['request_open']})" for i in items]


def _flush_logs() -> None:
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except Exception:
            pass


def _step_detail() -> str:
    """Running pipeline step and memory from agent/runtime_diagnostics.py, when it is importable."""
    try:
        from agent import runtime_diagnostics as diag
        cur = diag.current()
        if cur.get("step") and cur.get("step") != "idle":
            diag.set_step(cur["step"], node=cur.get("node"), extra={"sigterm_at": round(time.time(), 1)})
        return " step=%s node=%s %s" % (cur.get("step"), cur.get("node"), diag.fmt(diag.snapshot()))
    except Exception:
        return ""


def _sigterm_handler(previous):
    def handler(signum, frame):
        try:
            logger.warning("SIGTERM received uptime_s=%.0f active_stages=%s pid=%s%s",
                           time.monotonic() - _PROCESS_STARTED, active_stages() or "none", os.getpid(),
                           _step_detail())
            _flush_logs()
        except Exception:
            pass
        if callable(previous):
            previous(signum, frame)
        elif previous != signal.SIG_IGN:  # SIG_DFL or unknown: keep the default termination
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
    handler._mongodb_log_diag = True  # type: ignore[attr-defined]
    return handler


def install_sigterm_logger() -> None:
    """Log SIGTERM, then chain to the handler already installed (uvicorn/ADK) or the default.

    Re-checked at every stage: a server that re-installs its own handler later just chains again.
    Signal handlers can only be set from the main thread; elsewhere this is a no-op.
    """
    global _WARNED_NOT_MAIN
    current = signal.getsignal(signal.SIGTERM)
    if getattr(current, "_mongodb_log_diag", False):
        return
    try:
        signal.signal(signal.SIGTERM, _sigterm_handler(current))
    except ValueError:  # not the main thread
        if not _WARNED_NOT_MAIN:
            _WARNED_NOT_MAIN = True
            logger.info("SIGTERM logger not installed: stages do not run in the main thread")


def _heartbeat_loop(interval: float) -> None:
    while True:
        time.sleep(interval)
        stages = active_stages()
        if stages:
            logger.info("ADK stage heartbeat uptime_s=%.0f active_stages=%s",
                        time.monotonic() - _PROCESS_STARTED, stages)


def _start_heartbeat() -> None:
    global _HEARTBEAT
    interval = _heartbeat_seconds()
    if interval <= 0 or (_HEARTBEAT is not None and _HEARTBEAT.is_alive()):
        return
    _HEARTBEAT = threading.Thread(target=_heartbeat_loop, args=(interval,), name="adk-stage-heartbeat",
                                  daemon=True)
    _HEARTBEAT.start()


async def run_in_thread(stage: str, log_date: str | None, fn, *args):
    """``asyncio.to_thread(fn, *args)`` with stage tracking, heartbeat and SIGTERM logging."""
    install_sigterm_logger()
    _start_heartbeat()
    entry_id = next(_IDS)
    with _LOCK:
        _ACTIVE[entry_id] = {"stage": stage, "log_date": log_date, "started": time.monotonic(),
                             "request_open": True}

    def target():
        try:
            return fn(*args)
        finally:
            with _LOCK:
                info = _ACTIVE.pop(entry_id, None)
            if info and not info["request_open"]:
                logger.warning("ADK stage finished after its request ended stage=%s log_date=%s elapsed_s=%.0f",
                               stage, log_date, time.monotonic() - info["started"])

    try:
        return await asyncio.to_thread(target)
    except asyncio.CancelledError:
        with _LOCK:
            info = _ACTIVE.get(entry_id)
            if info:
                info["request_open"] = False
        if info:
            logger.warning("ADK stage request ended (request time limit or client disconnect) stage=%s "
                           "log_date=%s elapsed_s=%.0f; the worker thread keeps running until it finishes "
                           "or the instance is stopped", stage, log_date, time.monotonic() - info["started"])
        raise
