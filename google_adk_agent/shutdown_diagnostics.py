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

The Agent Engine time limit applies to the whole request, not to one stage: a stagewise run (extract, report,
cluster-summary) in ONE request adds the stages up. ``ADK stage request ended`` therefore also logs
``request_elapsed_s`` (since the first stage of the same ADK invocation) and the stages that request ran, so a
fixed value (the platform limit) can be told from a client disconnect.

A stage whose request ended keeps running in its thread. A later call for the same stage and date (for example
the client re-sending "run stage cluster-summary") joins that thread and returns its result instead of starting
the same work twice (``ADK stage joined a running stage``).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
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
_RUNNING: dict[tuple, concurrent.futures.Future] = {}   # (stage, log_date) -> result of the running thread
_REQUESTS: dict[str, dict] = {}                          # ADK invocation id -> first stage start, stage list
_MAX_REQUESTS = 20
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


def _request_entry(request: str | None, stage: str, started: float) -> dict | None:
    """Per-invocation record: when its first stage started and each stage's [name, start, end]."""
    if not request:
        return None
    with _LOCK:
        entry = _REQUESTS.get(request)
        if entry is None:
            while len(_REQUESTS) >= _MAX_REQUESTS:
                _REQUESTS.pop(next(iter(_REQUESTS)))
            entry = _REQUESTS[request] = {"started": started, "stages": []}
        entry["stages"].append([stage, started, None])
    return entry


def _request_detail(entry: dict | None, now: float) -> str:
    if not entry:
        return ""
    with _LOCK:
        stages = ",".join(f"{name}:{(end or now) - start:.0f}s" + ("" if end else "(running)")
                          for name, start, end in entry["stages"])
        return f" request_elapsed_s={now - entry['started']:.0f} request_stages={stages}"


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


async def run_in_thread(stage: str, log_date: str | None, fn, *args, request: str | None = None):
    """``asyncio.to_thread(fn, *args)`` with stage tracking, heartbeat and SIGTERM logging.

    ``request``: ADK invocation id (one per user request), used to log the request's total elapsed time.
    A call for a (stage, log_date) whose thread is still running joins it instead of starting a second one.
    """
    install_sigterm_logger()
    _start_heartbeat()
    key = (stage, log_date)
    started = time.monotonic()
    req = _request_entry(request, stage, started)
    with _LOCK:
        running = _RUNNING.get(key)
    if running is not None and not running.done():
        logger.warning("ADK stage joined a running stage stage=%s log_date=%s (started by an earlier request); "
                       "waiting for its result instead of starting it again", stage, log_date)
        try:
            return await _await_future(running, stage, log_date, started, req)
        finally:
            _close_stage(req, started)
    entry_id = next(_IDS)
    future: concurrent.futures.Future = concurrent.futures.Future()
    with _LOCK:
        _ACTIVE[entry_id] = {"stage": stage, "log_date": log_date, "started": started, "request_open": True}
        _RUNNING[key] = future

    def target():
        try:
            result = fn(*args)
            future.set_result(result)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with _LOCK:
                info = _ACTIVE.pop(entry_id, None)
                if _RUNNING.get(key) is future:
                    _RUNNING.pop(key, None)
            if info and not info["request_open"]:
                logger.warning("ADK stage finished after its request ended stage=%s log_date=%s elapsed_s=%.0f "
                               "outcome=%s", stage, log_date, time.monotonic() - info["started"],
                               "failed" if future.exception() else "completed")

    thread = threading.Thread(target=_quiet(target), name=f"adk-stage-{stage}", daemon=True)
    thread.start()
    try:
        return await _await_future(future, stage, log_date, started, req, entry_id)
    finally:
        _close_stage(req, started)


def _quiet(target):
    """Thread body: the exception is delivered through the future, not printed by threading."""
    def run():
        try:
            target()
        except BaseException:  # noqa: BLE001 - re-raised in the awaiting request via the future
            pass
    return run


def _close_stage(req: dict | None, started: float) -> None:
    if not req:
        return
    with _LOCK:
        for item in req["stages"]:
            if item[1] == started and item[2] is None:
                item[2] = time.monotonic()


async def _await_future(future, stage, log_date, started, req, entry_id=None):
    try:
        # shield: cancelling the request must not cancel the shared future (the thread still sets it, and a
        # later request for the same stage joins it).
        inner = asyncio.wrap_future(future)
        inner.add_done_callback(lambda f: f.cancelled() or f.exception())  # no "never retrieved" after a cancel
        return await asyncio.shield(inner)
    except asyncio.CancelledError:
        info = None
        if entry_id is not None:
            with _LOCK:
                info = _ACTIVE.get(entry_id)
                if info:
                    info["request_open"] = False
        if info or entry_id is None:
            now = time.monotonic()
            logger.warning("ADK stage request ended (request time limit or client disconnect) stage=%s "
                           "log_date=%s elapsed_s=%.0f%s; the worker thread keeps running until it finishes "
                           "or the instance is stopped. Re-send the same stage in a new request to wait for it "
                           "(it is joined, not restarted)", stage, log_date, now - started,
                           _request_detail(req, now))
        raise
