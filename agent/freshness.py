"""What a stored result was built from, so that a later run redoes only what is missing, damaged or out of date.

* Log: ``<log>.gz.receipt.json``, written after a complete download (size, sha256, whether the day was over), or by the
  extraction when the stored file cannot be read (``damaged``).
* Extract: the sha256 of its logs, in ``source-files.json``.
* Node report: ``report-inputs.json``, the logs of its extract and whether metrics and query statistics were there.

A result written by an older version has no such record. It is kept, unless one of its logs was downloaded again since.
"""
from __future__ import annotations

import json
import time

from .common import logger

LATE_SECONDS = 15 * 60  # Atlas publishes the logs about every five minutes: the end of a day arrives after midnight
REFRESH_SECONDS = 3600  # a day still in progress is downloaded again after this time
RETENTION_SECONDS = 30 * 86400  # Atlas keeps 30 days: an older log is never replaced by what is left of it
REPORT_INPUTS = "report-inputs.json"


def _json(store, key: str) -> dict:
    try:
        data = json.loads(store.get_text(key)) if store.exists(key) else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# ----------------------------------------------------------------------------- logs
def receipt_key(log_key: str) -> str:
    return log_key + ".receipt.json"


def record_download(store, key: str, *, size, sha256, started: float, window_end: int) -> None:
    store.put_text(receipt_key(key), json.dumps({
        "version": 1, "status": "complete", "size": size, "sha256": sha256, "downloaded_at": int(started),
        "window_end": window_end, "complete_day": started >= window_end + LATE_SECONDS}, indent=2), "application/json")


def record_damaged(store, key: str, error: str) -> None:
    """The next download replaces this log."""
    store.put_text(receipt_key(key), json.dumps({"version": 1, "status": "damaged", "error": error[:300]}, indent=2),
                   "application/json")


def is_damaged(store, key: str) -> bool:
    return _json(store, receipt_key(key)).get("status") == "damaged"


def _call(store, name: str, key: str):
    method = getattr(store, name, None)
    try:
        return method(key) if callable(method) else None
    except Exception as exc:  # noqa: BLE001 - unknown: the stored log is then judged on the rest
        logger.warning("Stored log %s not readable error_type=%s", name, type(exc).__name__)
        return None


def log_state(store, key: str, window_end: int, now: float | None = None) -> str:
    """``current`` when the stored log can be kept, else why it is downloaded: ``missing``, ``damaged``,
    ``empty``, ``size_changed``, ``incomplete_day`` (downloaded before the end of its day reached Atlas)."""
    if not store.exists(key):
        return "missing"
    now = time.time() if now is None else now
    receipt = _json(store, receipt_key(key))
    if receipt.get("status") == "damaged":
        return "damaged"
    size = _call(store, "size", key)
    if size == 0:
        return "empty"
    if receipt:
        if None not in (size, receipt.get("size")) and size != receipt["size"]:
            return "size_changed"
        complete, taken = receipt.get("complete_day") is not False, receipt.get("downloaded_at") or 0
    else:
        taken = _call(store, "modified", key)
        complete = taken is None or taken >= window_end + LATE_SECONDS
    if complete or now > window_end + RETENTION_SECONDS:
        return "current"
    return "incomplete_day" if now >= window_end + LATE_SECONDS or now - taken > REFRESH_SECONDS else "current"


def log_ids(store, keys: list[str]) -> dict:
    """``{log key: sha256}`` of the logs with a receipt."""
    found = {key: _json(store, receipt_key(key)).get("sha256") for key in keys}
    return {key: value for key, value in found.items() if value}


def logs_changed(recorded: dict | None, current: dict) -> bool:
    """Whether a log was downloaded again since ``recorded``. Unknown now: not changed."""
    return any((recorded or {}).get(key) != value for key, value in current.items())


# ----------------------------------------------------------------------------- node reports
def _metrics_state(store, key: str) -> str:
    from .observability_stage import _transient
    data = _json(store, key)
    if not data.get("data"):
        return "missing"
    window = data.get("window") if isinstance(data.get("window"), dict) else {}
    lost = any(_transient(e) for e in (data.get("errors") or []) + (data.get("disk_errors") or []))
    return "incomplete" if lost or window.get("complete_day") is False else "complete"


def _query_stats_state(store, key: str) -> str:
    from .observability_stage import _query_stats_rows
    return "complete" if store.exists(key) and _query_stats_rows(store.get_text(key)) else "missing"


def report_inputs(store, layout, log_date: str, host: str, name: str) -> dict:
    """What a report written now is built from."""
    from .extract_stage import MANIFEST
    return {"version": 1, "logs": _json(store, layout.extract(log_date, host, name, MANIFEST)).get("source_ids") or {},
            "metrics": _metrics_state(store, layout.observability(log_date, host, "metrics")),
            "query_stats": _query_stats_state(store, layout.observability(log_date, host, "query_stats"))}


def report_stale(store, layout, log_date: str, host: str, name: str) -> str | None:
    """Why a stored complete report must be written again: ``logs_changed``, ``metrics_completed`` or
    ``query_stats_completed`` (missing or partial when it was written, complete now). None: up to date."""
    try:
        recorded = _json(store, layout.report(log_date, host, name, REPORT_INPUTS))
        current = report_inputs(store, layout, log_date, host, name)
    except Exception as exc:  # noqa: BLE001 - a doubt never costs a model call
        logger.warning("Report inputs not compared node=%s/%s error_type=%s", host, name, type(exc).__name__)
        return None
    if logs_changed(recorded.get("logs"), current["logs"]):
        return "logs_changed"
    for kind in ("metrics", "query_stats"):
        if recorded.get(kind, "complete") != "complete" and current[kind] == "complete":
            return f"{kind}_completed"
    return None
