#!/usr/bin/env python3
"""Create a structured MongoDB log handoff with bundled analyzers."""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import gc
import gzip
import hashlib
import io
import json
import os
import re
import sys
import time
from pathlib import Path
from statistics import mean, median
from typing import Any, Iterable

try:
    from ftdc_decoder import decode_ftdc_bytes, emit_source_debug
    from driver_compatibility import DriverCompatibilityAccumulator, extract_driver_compatibility
    from query_shape_constants import mark_group_literals, track_literals
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from query_shape_constants import mark_group_literals, track_literals
    from ftdc_decoder import decode_ftdc_bytes, emit_source_debug
    from driver_compatibility import DriverCompatibilityAccumulator, extract_driver_compatibility

VERSION = "1.13"


def _select_fast_loads():
    """Optional faster JSON decoder for log lines: msgspec, then orjson, else stdlib only.

    ``MONGODB_LOG_DIAG_JSON`` = auto (default) | msgspec | orjson | stdlib. Only *reading* uses it; output is
    always written with the stdlib encoder so the result files stay byte-identical whichever library is present.
    """
    choice = os.environ.get("MONGODB_LOG_DIAG_JSON", "auto").strip().lower() or "auto"
    if choice in {"auto", "msgspec"}:
        try:
            import msgspec  # type: ignore
            return "msgspec", msgspec.json.Decoder().decode
        except ImportError:
            pass
    if choice in {"auto", "orjson"}:
        try:
            import orjson  # type: ignore
            return "orjson", orjson.loads
        except ImportError:
            pass
    return "json", None


JSON_BACKEND, _FAST_LOADS = _select_fast_loads()
# Inputs where a fast decoder could legitimately differ from json.loads always go through json.loads:
# lone surrogate escapes, integers beyond 64 bits, NaN/Infinity literals, raw control characters
# (json.loads rejects them -> legacy-text path), and exponents large enough to overflow a float.
_FAST_UNSAFE = re.compile(r"\\[uU][dD][89a-fA-F]|\d{19}|NaN|Infinity|[\x00-\x1f]|[eE][+-]?\d{3}")


# _FAST_UNSAFE costs as much as json.loads itself and rejects every line with a 19-digit integer, such as the
# $clusterTime signature keyId of nearly all commands. Numbers matter only outside strings, where they follow
# ":", ",", "[" or a space; a 19-digit non-negative integer always fits 64 bits unsigned.
# One pattern per leading character: a fixed first character makes the search several times faster.
_NUMBER_COLON, _NUMBER_COMMA, _NUMBER_BRACKET, _NUMBER_SPACE = (
    re.compile(lead + r"(?![0-9]{19}[,}\] ])-?[0-9](?:[0-9.]{18}|[0-9.]*[eE][+-]?[0-9]{3})").search
    for lead in (":", ",", r"\[", " "))


def _decodes_uint64(loads: Any) -> bool:
    try:
        value = loads("[7654512125343170566,9999999999999999999]")
    except Exception:
        return False
    return value == [7654512125343170566, 9999999999999999999] and all(type(item) is int for item in value)


_FAST_UINT64 = _FAST_LOADS is not None and _decodes_uint64(_FAST_LOADS)


def _fast_safe(text: str) -> bool:
    """True when a fast decoder must agree with json.loads (see :data:`_FAST_UNSAFE`)."""
    if _FAST_UINT64 and text.isprintable() and "\\ud" not in text and "\\uD" not in text and "NaN" not in text \
            and "Infinity" not in text and not (_NUMBER_COLON(text) or _NUMBER_COMMA(text) or _NUMBER_BRACKET(text) or _NUMBER_SPACE(text)):
        return True
    return not _FAST_UNSAFE.search(text)


def _loads_line(text: str) -> Any:
    if _FAST_LOADS is not None and _fast_safe(text):
        try:
            return _FAST_LOADS(text)
        except Exception:  # decoder-specific error type; the stdlib decides the final outcome
            pass
    return json.loads(text)


LEGACY_RE = re.compile(
    r"^(?P<ts>\S+)\s+(?P<sev>[DIWFE])\s+(?P<component>\S+)(?:\s+(?P<id>\d+))?\s+(?:\[(?P<ctx>[^\]]+)\])?\s*(?P<msg>.*)$"
)
ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")

CATEGORY_PATTERNS = {
    "fatal_assertion": re.compile(r"assert|invariant|panic|crash|fassert|corrupt|fatal", re.I),
    # 1.6: write-conflict / transaction-abort / lock-timeout language (checked before the generic categories).
    "concurrency_conflict": re.compile(r"write.?conflict|transienttransactionerror|nosuchtransaction|lock.?timeout|temporarily.?unavailable|prepare.?conflict|transaction.{0,40}abort|abort.{0,40}transaction", re.I),
    "availability_replication": re.compile(r"election|heartbeat|rollback|step.?down|sync.?source|replication lag|majority|flow.?control", re.I),
    "storage_resource": re.compile(r"wiredtiger|checkpoint|journal|cache|disk|filesystem|out of memory|memory pressure|resource", re.I),
    "connection_network": re.compile(r"handshake|authentication|auth failed|tls|timeout|connection|socket|network", re.I),
    "sharding_topology": re.compile(r"balancer|chunk|migration|stale config|mongos|topology|router", re.I),
}



FTDC_RESOURCE_TOKENS = {
    "cpu", "mem", "memory", "cache", "disk", "filesystem", "file_system", "io", "iops",
}
FTDC_EXCLUDED_TOKENS = {
    "config", "collection", "collections", "collectionstats", "collstats",
    "database", "databases", "dbstats", "indexstats", "stats", "statistics",
    "network", "connection", "connections", "socket", "query", "queries",
    "operation", "operations",
}
FTDC_TIME_KEYS = {"t", "ts", "timestamp", "time", "wall", "date", "start"}
# 1.6: serverStatus concurrency counters. The generic resource filter excludes the "operation"/"connection"
# tokens, which silently dropped metrics.operation.writeConflicts; these are analyzed in ftdc.concurrency.
FTDC_CONCURRENCY_RE = re.compile(
    r"(?:^|\.)(?:metrics\.operation\.(?:writeConflicts|temporarilyUnavailableErrors[A-Za-z]*)"
    r"|transactions\.(?:totalAborted|totalCommitted|totalStarted|totalPrepared|totalPreparedThenAborted|totalPreparedThenCommitted|currentActive|currentInactive|currentOpen|currentPrepared)"
    r"|flowControl\.(?:timeAcquiringMicros|isLagged|isLaggedCount|targetRateLimit)"
    r"|locks\.[A-Za-z]+\.(?:timeAcquiringMicros|acquireWaitCount|deadlockCount)\.[A-Za-z]+"
    r"|(?:wiredTiger\.concurrentTransactions|queues\.execution)\.(?:read|write)\.(?:out|available|totalTimeQueuedMicros))$"
)
FTDC_CONCURRENCY_GAUGES = re.compile(r"\.(?:current[A-Za-z]+|out|available|isLagged|targetRateLimit)$")

# WiredTiger cache gauges behind the three eviction triggers (not spillWiredTiger, a separate instance).
# Names are joined with "/" in binary FTDC and with "." in JSON exports.
FTDC_CACHE_RE = re.compile(r"(?:^|[./])wiredTiger[./]cache[./](maximum bytes configured|bytes currently in the cache"
                           r"|tracked dirty bytes in the cache|bytes allocated for updates)$")
FTDC_CACHE_RATIOS = {"fill": "bytes currently in the cache", "dirty": "tracked dirty bytes in the cache",
                     "updates": "bytes allocated for updates"}


def _ftdc_cache(timed_samples: list[tuple[float, str, dict[str, float]]]) -> dict[str, Any]:
    """Cache fill, dirty and updates as % of the configured cache: peak, and maximum per minute (UTC)."""
    minutes: dict[str, dict[str, dict[str, float]]] = collections.defaultdict(dict)
    peaks: dict[str, dict[str, Any]] = {}
    for _, timestamp, values in sorted(timed_samples, key=lambda item: item[0]):
        compact, size = _compact_timestamp(timestamp), values.get("maximum bytes configured")
        if not compact or not size:
            continue
        day, minute = compact[0], compact[1][:2] + "H" + compact[1][3:5]
        for key, metric in FTDC_CACHE_RATIOS.items():
            if metric not in values:
                continue
            percent = round(100.0 * values[metric] / size, 2)
            if key not in peaks or percent > peaks[key]["max_percent"]:
                peaks[key] = {"max_percent": percent, "at": timestamp}
            if len(minutes) < 14 or day in minutes:  # 14 UTC days, same horizon as the log timeline
                bucket = minutes[day].setdefault(minute, {})
                bucket[key] = max(bucket.get(key, percent), percent)
    return {"peaks": peaks, "occurrence_timestamps": {
        day: [{minute: values} for minute, values in sorted(items.items())] for day, items in sorted(minutes.items())}}


def _short_metric(name: str) -> str:
    """Drop the serverStatus. prefix so per-minute keys stay short but unambiguous."""
    return name.split("serverStatus.", 1)[-1]


def _ftdc_concurrency(timed_samples: list[tuple[float, str, dict[str, float]]]) -> dict[str, Any]:
    """Per-minute deltas (cumulative counters) and maxima (gauges) of FTDC concurrency counters."""
    timed_samples.sort(key=lambda item: item[0])
    previous: dict[str, float] = {}
    minutes: dict[str, dict[str, dict[str, float]]] = collections.defaultdict(dict)
    peaks: dict[str, dict[str, Any]] = {}
    found: set[str] = set()
    for _, timestamp, metrics in timed_samples:
        compact = _compact_timestamp(timestamp)
        if not compact:
            continue
        day, minute = compact[0], compact[1][:2] + "H" + compact[1][3:5]
        for name, value in metrics.items():
            short = _short_metric(name)
            found.add(short)
            if FTDC_CONCURRENCY_GAUGES.search(name):
                observed = value
            else:
                before = previous.get(name)
                previous[name] = value
                if before is None or value < before:  # first sample or counter reset (restart)
                    continue
                observed = value - before
            if not observed:
                continue
            if len(minutes) >= 14 and day not in minutes:  # 14 UTC days, same horizon as the log timeline
                continue
            bucket = minutes[day].setdefault(minute, {})
            if FTDC_CONCURRENCY_GAUGES.search(name):
                bucket[short] = max(bucket.get(short, observed), observed)
            else:
                bucket[short] = bucket.get(short, 0.0) + observed
            peak = peaks.get(short)
            if peak is None or observed > peak["max"]:
                peaks[short] = {"max": observed, "at": timestamp, "kind": "gauge" if FTDC_CONCURRENCY_GAUGES.search(name) else "delta"}
    occurrences = {day: [{minute: values} for minute, values in sorted(items.items())] for day, items in sorted(minutes.items())}
    return {"metrics_found": sorted(found)[:200], "peaks": dict(sorted(peaks.items())), "occurrence_timestamps": occurrences}


def _ftdc_paths(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(item for item in path.rglob("*") if item.is_file() and not item.name.endswith(".lock"))
    return sorted(set(files))


def _ftdc_timestamp(record: dict[str, Any]) -> str | None:
    for key, value in record.items():
        if str(key).lower() in FTDC_TIME_KEYS:
            parsed = parse_time(value)
            if parsed:
                return parsed
    for value in record.values():
        if isinstance(value, dict):
            parsed = _ftdc_timestamp(value)
            if parsed:
                return parsed
    return None


def _numeric_metrics(value: Any, prefix: str = "") -> dict[str, float]:
    metrics: dict[str, float] = {}
    if isinstance(value, bool):
        return metrics
    if isinstance(value, (int, float)):
        if prefix:
            metrics[prefix] = float(value)
        return metrics
    if isinstance(value, dict):
        for key, child in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            metrics.update(_numeric_metrics(child, child_prefix))
    elif isinstance(value, list):
        for index, child in enumerate(value[:20]):
            metrics.update(_numeric_metrics(child,f"{prefix}[{index}]"))
    return metrics


_METRIC_TOKEN = re.compile(r"[a-z0-9]+")


def _is_resource_metric(name: str) -> bool:
    tokens = set(_METRIC_TOKEN.findall(name.lower().replace("-", "_")))
    if tokens & FTDC_EXCLUDED_TOKENS:
        return False
    return bool(tokens & FTDC_RESOURCE_TOKENS)


def _epoch(timestamp: str | None) -> float | None:
    if not timestamp:
        return None
    try:
        return dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def analyze_ftdc(paths: list[Path] | None, event_window: Iterable[dict[str, Any]], window_minutes: int, debug_source_json: bool = False) -> dict[str, Any]:
    log_timestamps = sorted(str(event["timestamp"]) for event in event_window if event.get("timestamp"))
    log_epochs = [_epoch(timestamp) for timestamp in log_timestamps]
    log_epochs = [value for value in log_epochs if value is not None]
    log_time_range = {
        "first": log_timestamps[0] if log_timestamps else None,
        "last": log_timestamps[-1] if log_timestamps else None,
    }
    base = {
        "files": [],
        "records": 0,
        "resource_samples": 0,
        "resource_metrics": [],
        "contention_windows": [],
        "find_correlations": [],
        "correlation_window_minutes": window_minutes,
        "log_time_range": log_time_range,
        "ftdc_time_range": {"first": None, "last": None},
        "timeline_status": "matched" if log_epochs else "unavailable",
        "filtered_outside_log_timeline": 0,
        "filtered_without_timestamp": 0,
        "concurrency": {"metrics_found": [], "peaks": {}, "occurrence_timestamps": {}},
        "cache": {"peaks": {}, "occurrence_timestamps": {}},
    }
    if not paths:
        return {"status": "not_provided", **base}

    files = _ftdc_paths(paths)
    records: list[dict[str, Any]] = []
    file_status = []
    for path in files:
        step_started = time.perf_counter()
        try:
            opener = gzip.open if path.name.lower().endswith(".gz") else open
            with opener(path, "rb") as handle:
                data = handle.read()
            decoded_result = decode_ftdc_bytes(data)
            decoded = decoded_result["records"]
            if debug_source_json:
                emit_source_debug(path, {**decoded_result, "data": data})
            records.extend(decoded)
            file_status.append({
                "file": path.name,
                "status": "parsed" if decoded else "no_records",
                "records": len(decoded),
                "decoder_errors": decoded_result.get("errors", []),
            })
        except (OSError, ValueError) as exc:
            file_status.append({"file": path.name, "status": "error", "error": str(exc)[:200], "records": 0})
        elapsed = round(time.perf_counter() - step_started, 3)
        file_status[-1]["duration_seconds"] = elapsed
        print(f"Loading FTDC {path.name}: {elapsed:.3f}s", file=sys.stderr)

    samples = []
    concurrency_samples: list[tuple[float, str, dict[str, float]]] = []
    cache_samples: list[tuple[float, str, dict[str, float]]] = []
    in_timeline_by_file: dict[str, int] = collections.defaultdict(int)
    filtered_outside = 0
    filtered_without_timestamp = 0
    log_start = min(log_epochs, default=None)
    log_end = max(log_epochs, default=None)
    for record in records:
        timestamp = _ftdc_timestamp(record)
        record_epoch = _epoch(timestamp)
        if record_epoch is None:
            filtered_without_timestamp += 1
            continue
        if log_start is None or log_end is None:
            continue
        if record_epoch < log_start or record_epoch > log_end:
            filtered_outside += 1
            continue
        all_metrics = _numeric_metrics(record)
        concurrency = {name: value for name, value in all_metrics.items() if FTDC_CONCURRENCY_RE.search(name)}
        if concurrency:
            concurrency_samples.append((record_epoch, timestamp, concurrency))
        cache = {m.group(1): value for name, value in all_metrics.items() if (m := FTDC_CACHE_RE.search(name))}
        if cache:
            cache_samples.append((record_epoch, timestamp, cache))
        metrics = {name: value for name, value in all_metrics.items() if _is_resource_metric(name)}
        if not metrics:
            continue
        samples.append({"timestamp": timestamp, "metrics": metrics})
    contention_windows = []
    for sample in samples:
        active = {name: value for name, value in sample["metrics"].items() if value != 0}
        if active:
            contention_windows.append({"timestamp": sample["timestamp"], "signal_count": len(active), "signals": dict(list(sorted(active.items()))[:30])})

    find_events = [
        event for event in event_window
        if str(event.get("operation_name") or "").lower() == "find"
        and (event.get("duration_ms") is not None or category_for(event) == "inefficient_query")
    ]
    correlations = []
    window_seconds = max(window_minutes, 0) * 60
    for event in find_events:
        event_epoch = _epoch(event.get("timestamp"))
        if event_epoch is None:
            continue
        nearby = [sample for sample in contention_windows if abs((_epoch(sample["timestamp"]) or event_epoch) - event_epoch) <= window_seconds]
        if nearby:
            correlations.append({
                "find_issue": {
                    "timestamp": event.get("timestamp"),
                    "namespace": event.get("namespace"),
                    "query_hash": event.get("query_hash"),
                    "duration_ms": event.get("duration_ms"),
                    "plan_summary": event.get("plan_summary"),
                },
                "ftdc_samples": nearby[:20],
                "interpretation": "Temporal overlap within the log timeline only; validate with workload and host metrics before inferring causality.",
            })

    sample_timestamps = [sample["timestamp"] for sample in samples]
    status = "no_records"
    if records and not log_epochs:
        status = "no_log_timeline"
    elif records and not samples:
        status = "no_records_in_log_timeline"
    elif records:
        status = "parsed"
    base.update({
        "status": status,
        "files": file_status,
        "records": len(records),
        "resource_samples": len(samples),
        "resource_metrics": samples[:200],
        "contention_windows": contention_windows[:200],
        "find_correlations": correlations[:200],
        "ftdc_time_range": {"first": min(sample_timestamps, default=None), "last": max(sample_timestamps, default=None)},
        "filtered_outside_log_timeline": filtered_outside,
        "filtered_without_timestamp": filtered_without_timestamp,
        "concurrency": _ftdc_concurrency(concurrency_samples),
        "cache": _ftdc_cache(cache_samples),
    })
    return base


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("inputs", nargs="+", type=Path)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--slow-ms", type=float, default=1000.0)
    p.add_argument("--bucket-minutes", type=int, default=60)
    p.add_argument("--ftdc", action="append", type=Path, help="Optional FTDC file or diagnostic.data directory; repeat for multiple paths")
    p.add_argument("--ftdc-window-minutes", type=int, default=5, help="Correlation window around find issues")
    p.add_argument("--debug-ftdc-json", action="store_true", help="Print the loaded FTDC source JSON or decoded source records to stderr")
    p.add_argument("--input-name", help="File name recorded for input '-' (decompressed log streamed on stdin)")
    p.add_argument("--no-compress", action="store_true",
                   help="Write plain extractionOccurence.json / extractionshort.json (default: .json.gz, gzip; "
                        "also MONGODB_LOG_DIAG_EXTRACT_COMPRESS=false)")
    return p.parse_args()


def read_lines(path: Path) -> Iterable[str]:
    if str(path) == "-":
        # Streamed input (already decompressed bytes on stdin): same decoding and universal-newline
        # handling as gzip.open(..., "rt"), so the lines are identical to reading the staged file.
        yield from io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
        return
    opener = gzip.open if path.name.lower().endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
        yield from fh


def parse_time(value: Any) -> str | None:
    return parse_time_checked(value)[0]


_SECONDS = frozenset(f"{n:02d}" for n in range(60))
_MINUTE_VALID: dict[str, bool] = {}


def _minute_valid(prefix: str) -> bool:
    ok = _MINUTE_VALID.get(prefix)
    if ok is None:
        try:
            digits = prefix[:4] + prefix[5:7] + prefix[8:10] + prefix[11:13] + prefix[14:16]
            ok = (prefix.isascii() and digits.isdigit() and prefix[4] == "-" and prefix[7] == "-" and prefix[:4] >= "1000"
                  and dt.datetime.fromisoformat(prefix + ":00") is not None)
        except ValueError:
            ok = False
        if len(_MINUTE_VALID) >= _CACHE_LIMIT: _MINUTE_VALID.clear()
        _MINUTE_VALID[prefix] = ok
    return ok


def parse_time_checked(value: Any) -> tuple[str | None, bool]:
    """Normalized UTC timestamp plus whether it came from a real datetime (canonical ISO form).

    Fast path: "YYYY-MM-DDTHH:MM:SS[.mmm](Z|+00:00)" (the Atlas form) is normalized by string slicing
    after the date/hour/minute prefix is validated once per minute; anything else takes the datetime path.
    """
    text = value.get("$date") if isinstance(value, dict) else value
    if type(text) is str and text[10:11] == "T" and text[13:14] == ":" and text[16:17] == ":":
        size = len(text)
        if text.endswith("Z"): body = size - 1
        elif text.endswith("+00:00"): body = size - 6
        else: body = -1
        if (body == 19 or (body == 23 and text[19] == "." and text[20:23].isdigit() and text[20:23].isascii())) \
                and text[17:19] in _SECONDS and _minute_valid(text[:16]):
            fraction = text[20:23] if body == 23 else "000"
            return text[:19] + ("." + fraction + "000" if fraction != "000" else "") + "Z", True
    return _parse_time_slow(value)


def _parse_time_slow(value: Any) -> tuple[str | None, bool]:
    if isinstance(value, dict):
        value = value.get("$date")
    if value is None:
        return None, False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value) / 1000 if abs(float(value)) >= 100_000_000_000 else float(value)
        try:
            return dt.datetime.fromtimestamp(seconds, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z"), True
        except (OverflowError, OSError, ValueError):
            return None, False
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None: parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"), True
    except ValueError:
        match = ISO_RE.search(text)
        return (match.group(0) if match else None), False


def scalar(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return None


SEVERITY_ALIASES = {"DEBUG": "D", "INFO": "I", "WARNING": "W", "WARN": "W", "ERROR": "E", "FATAL": "F"}
ERROR_PATTERN = re.compile(r"\b(error|failed|failure|exception|fatal|panic|assert|corrupt)\b", re.I)
# Warning lines without an error word that must still be counted in error_scan (priority rule
# storage_stats_timeouts): mongod could not take the lock to collect the storage statistics of a slow
# operation ("Unable to gather storage statistics for a slow operation due to lock aquire timeout").
COUNTED_WARNING_PATTERN = re.compile(r"\bunable to gather storage statistics\b", re.I)


def normalize_severity(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).upper()
    return SEVERITY_ALIASES.get(text, text) or None


def is_error_event(event: dict[str, Any]) -> bool:
    return event.get("severity") in {"E", "F"} or _message_info(str(event.get("message") or ""))[2]


_FP_DUPKEY = re.compile(r"(dup(?:licate)? key\s*:\s*)\{.*?\}", re.I)
_FP_QUOTED = re.compile(r"([\"]).*?\1")
_FP_NUMBER = re.compile(r"\b\d+(?:\.\d+)?\b")
_FP_HEX = re.compile(r"[0-9a-f]{8,}")
_FP_SPACE = re.compile(r"\s+")


def fingerprint(text: str) -> str:
    normalized = text.lower()
    normalized = _FP_DUPKEY.sub(r"\1{#}", normalized)
    normalized = _FP_QUOTED.sub(r"\1?\1", normalized)
    normalized = _FP_NUMBER.sub("#", normalized)
    normalized = _FP_HEX.sub("#", normalized)
    normalized = _FP_SPACE.sub(" ", normalized).strip()
    return hashlib.sha1(normalized.encode()).hexdigest()[:12]


SENSITIVE_QUERY_KEYS = {"lsid", "$clusterTime", "signature", "clientMetadata", "remote"}

# Top-level command options whose values are driver/deployment settings, not user data. Their real values
# are kept (validated) in query shapes: a shape that says `"$readPreference": "?"` or `"batchSize": "?"`
# cannot support a read-routing, cursor-batching or timeout diagnosis. Only applied at the top level of a
# command document (never inside filter/pipeline/update bodies, where a user field may share the name).
OPTION_VALUE_KEYS = frozenset({
    "$db", "$readPreference", "readConcern", "writeConcern", "batchSize", "maxTimeMS", "maxAwaitTimeMS",
    "singleBatch", "limit", "skip", "allowDiskUse", "hint", "cursor", "tailable", "awaitData",
    "noCursorTimeout", "allowPartialResults", "ordered", "readOnce", "apiVersion", "apiStrict",
})
# Inside option values: drop opaque cluster-time / op-time payloads (noise, never diagnostic).
_OPTION_OPAQUE_KEYS = frozenset({"afterClusterTime", "atClusterTime", "afterOpTime", "$timestamp", "$oid"})
_SAFE_OPTION_TEXT = re.compile(r"^[A-Za-z0-9_.:$\-]{1,128}$")
_OPTION_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def _option_value(value: Any, depth: int = 0) -> Any:
    """Return an option value unchanged when it is a short, plain setting; otherwise ``?``."""
    if depth > 3:
        return "?"
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if abs(value) < 10**12 else "?"
    if isinstance(value, str):
        return value if _SAFE_OPTION_TEXT.match(value) else "?"
    if isinstance(value, dict):
        if len(value) == 1 and next(iter(value)) in {"$numberLong", "$numberInt", "$numberDouble"}:
            raw = str(next(iter(value.values())))
            return raw if _OPTION_NUMBER.fullmatch(raw) else "?"
        return {str(k): ("?" if str(k) in _OPTION_OPAQUE_KEYS else _option_value(v, depth + 1))
                for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        return [_option_value(v, depth + 1) for v in value[:10]]
    return "?"


def query_shape(value: Any, depth: int = 0, keep_options: bool = False) -> Any:
    """Keep command structure and field names while replacing literal values.

    With ``keep_options`` (top level of a command document), :data:`OPTION_VALUE_KEYS` keep their
    validated real values (``$db``, read preference/concern, batchSize, maxTimeMS, singleBatch, ...).
    """
    if depth > 8:
        return "..."
    if isinstance(value, dict):
        shaped = {}
        for key, item in value.items():
            if str(key) in SENSITIVE_QUERY_KEYS:
                continue
            if keep_options and depth == 0 and str(key) in OPTION_VALUE_KEYS:
                shaped[str(key)] = _option_value(item)
            else:
                shaped[str(key)] = query_shape(item, depth + 1)
        return shaped
    if isinstance(value, list):
        return [query_shape(item, depth + 1) for item in value[:10]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return "?"
    return "?"


def _command_source(attr: dict[str, Any]) -> dict[str, Any] | None:
    """The command document a record's query shape describes: the originating command of a getMore, else the command."""
    origin, command = attr.get("originatingCommand"), attr.get("command")
    source = origin if isinstance(origin, dict) else command
    return source if isinstance(source, dict) else None


def _command_shape(attr: dict[str, Any]) -> dict[str, Any] | None:
    """Shape of the originating command (getMore) or the command, with option values kept.

    For a getMore, the getMore's own cursor options (``batchSize``, ``maxTimeMS``) are added under
    ``getMoreOptions`` because the originating find/aggregate carries the first-batch settings only.
    """
    source, command = _command_source(attr), attr.get("command")
    if source is None:
        return None
    shaped = query_shape(source, keep_options=True)
    if source is not command and isinstance(command, dict) and "getMore" in command:
        extra = {k: _option_value(command[k]) for k in ("batchSize", "maxTimeMS", "maxAwaitTimeMS") if k in command}
        if extra:
            shaped["getMoreOptions"] = extra
    return shaped


def _event_source(event: dict[str, Any]) -> dict[str, Any] | None:
    obj = event.get("_driver_obj")
    attr = obj.get("attr") if obj is not None else None
    return _command_source(attr) if isinstance(attr, dict) else None


def event_shape(event: dict[str, Any]) -> dict[str, Any] | None:
    """The record's query shape, built on first use: most records of a slow group never need it."""
    if "query_shape" not in event:
        source = _event_source(event)
        event["query_shape"] = None if source is None else _command_shape(event["_driver_obj"]["attr"])
    return event["query_shape"]


_READ_COMMANDS = frozenset({"find", "aggregate", "count", "distinct", "getmore", "mapreduce", "geonear"})
_WRITE_COMMANDS = frozenset({"insert", "update", "delete", "findandmodify", "remove", "bulkwrite"})
_READ_PREF_MODES = frozenset({"primary", "primaryPreferred", "secondary", "secondaryPreferred", "nearest"})
REPL_STATE_TRANSITION_IDS = frozenset({21358})


def read_preference(attr: dict[str, Any]) -> str | None:
    """1.12: ``$readPreference.mode`` of the command (or of the originating command of a getMore).

    ``not_sent`` when a read command carries no ``$readPreference`` (drivers omit it for mode primary on a
    replica-set connection), ``write`` for write commands (always executed on the primary), None otherwise.
    """
    origin, command = attr.get("originatingCommand"), attr.get("command")
    for source in (command, origin):
        if isinstance(source, dict) and isinstance(source.get("$readPreference"), dict):
            mode = source["$readPreference"].get("mode")
            if isinstance(mode, str) and mode in _READ_PREF_MODES:
                return mode
            return "other"
    source = origin if isinstance(origin, dict) else command
    first = next((str(k) for k in source if str(k) not in _NOT_COMMAND_KEYS), "") if isinstance(source, dict) else ""
    if first in _STATEMENT_KEYS:  # WRITE-component update/remove record: statement fields, the type names it
        first = ""
    name = str(attr.get("commandName") or first or attr.get("type") or "").lower()
    if name in _WRITE_COMMANDS:
        return "write"
    if name in _READ_COMMANDS:
        return "not_sent"
    return None


def repl_transition(obj: dict[str, Any], attr: dict[str, Any], msg: str) -> tuple[str, str] | None:
    """1.12: (oldState, newState) of a "Replica set state transition" record (log id 21358)."""
    if obj.get("id") not in REPL_STATE_TRANSITION_IDS and msg != "Replica set state transition":
        return None
    new, old = attr.get("newState"), attr.get("oldState")
    if not isinstance(new, str):
        return None
    return (old if isinstance(old, str) else "UNKNOWN"), new


_REDACT_STEPS = (
    (re.compile(r"mongodb(?:\+srv)?://\S+", re.I), "<redacted-uri>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f-]{27,}\b", re.I), "<redacted-id>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), "<redacted-address>"),
    (re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b"), "<redacted-email>"),
    (re.compile(r"((?:password|passwd|token|secret|key)=)\S+", re.I), r"\1<redacted>"),
    (re.compile(r"(dup(?:licate)? key\s*:\s*\{).*?(\})", re.I), r"\1<redacted>\2"),
)
_REDACT_CACHE: dict[str, str] = {}


def _redact_uncached(value: str) -> str:
    for pattern, replacement in _REDACT_STEPS:
        value = pattern.sub(replacement, value)
    return value[:300]


def redact_message(value: str) -> str:
    cached = _REDACT_CACHE.get(value)
    if cached is None:
        if len(_REDACT_CACHE) >= _CACHE_LIMIT: _REDACT_CACHE.clear()
        cached = _REDACT_CACHE[value] = _redact_uncached(value)
    return cached


_INFER_INDEX_OP = re.compile(r"index\s+build|index\s+creation|create\s+indexes?|createIndexes|building\s+index|unique\s+index", re.I)
_INFER_CODE = re.compile(r"\bE\d{4,5}\b", re.I)
_INFER_DUPKEY_NAME = re.compile(r"duplicate\s+key", re.I)
_INFER_COLLECTION = re.compile(r"\bcollection\s*:\s*([A-Za-z0-9_.$-]+)", re.I)
_INFER_INDEX = re.compile(r"\bindex\s*:\s*[\"']?([^,\s\"']+)", re.I)
_INFER_DUPKEY = re.compile(r"dup(?:licate)?\s+key\s*:\s*\{([^}]*)\}", re.I)
_INFER_FIELD = re.compile(r"([A-Za-z0-9_.$-]+)\s*:")


def infer_error_metadata(message: str) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    if _INFER_INDEX_OP.search(message):
        metadata["operation_name"] = "createIndexes"
    codes = _INFER_CODE.findall(message)
    if codes:
        metadata["error_code"] = codes[0].upper()
    if _INFER_DUPKEY_NAME.search(message):
        metadata["error_code_name"] = "DuplicateKey"
    collection = _INFER_COLLECTION.search(message)
    if collection:
        metadata["namespace"] = collection.group(1)
    index = _INFER_INDEX.search(message)
    if index:
        metadata["index_name"] = index.group(1)
    duplicate = _INFER_DUPKEY.search(message)
    if duplicate:
        metadata["duplicate_key_fields"] = sorted(set(_INFER_FIELD.findall(duplicate.group(1))))[:20]
    return metadata


# Per-message caches. MongoDB log messages are mostly constant strings ("Slow query", "Connection
# accepted"), so fingerprint/inference/category regexes run once per distinct message, not per line.
_CACHE_LIMIT = 50000
_MSG_CACHE: dict[str, tuple[str, dict[str, Any], bool, str | None]] = {}


def _message_info(msg: str) -> tuple[str, dict[str, Any], bool, str | None]:
    """(fingerprint, inferred metadata, error-word match, message-only category) for one message."""
    info = _MSG_CACHE.get(msg)
    if info is None:
        category = None
        for name in ("fatal_assertion", "concurrency_conflict", "availability_replication", "storage_resource", "connection_network", "sharding_topology"):
            if CATEGORY_PATTERNS[name].search(msg):
                category = name
                break
        if len(_MSG_CACHE) >= _CACHE_LIMIT: _MSG_CACHE.clear()
        info = _MSG_CACHE[msg] = (fingerprint(msg), infer_error_metadata(msg),
                                  bool(ERROR_PATTERN.search(msg) or COUNTED_WARNING_PATTERN.search(msg)), category)
    return info


def numeric_summary(group: list[dict[str, Any]], field: str) -> dict[str, float] | None:
    values = []
    for event in group:
        if event.get(field) is not None:
            values.append(float(event[field]))
    if not values:
        return None
    return {"min": min(values), "median": median(values), "max": max(values), "avg": round(mean(values), 2)}


def repeated_operation_details(group: list[dict[str, Any]]) -> dict[str, Any] | None:
    shapes = []
    seen_shapes = set()
    for event in group:
        shape = event.get("query_shape")
        if shape is None:
            continue
        encoded = json.dumps(shape, sort_keys=True)
        if encoded not in seen_shapes:
            seen_shapes.add(encoded)
            shapes.append(shape)
    details: dict[str, Any] = {
        "namespaces": sorted({str(e["namespace"]) for e in group if e.get("namespace")})[:20],
        "operations": sorted({str(e["operation_name"]) for e in group if e.get("operation_name")} | {str(next(iter(shape))) for shape in shapes if isinstance(shape, dict) and shape}),
        "query_hashes": sorted({str(e["query_hash"]) for e in group if e.get("query_hash")})[:20],
        "error_codes": sorted({str(e["error_code"]) for e in group if e.get("error_code")})[:20],
        "error_code_names": sorted({str(e["error_code_name"]) for e in group if e.get("error_code_name")})[:20],
        "index_names": sorted({str(e["index_name"]) for e in group if e.get("index_name")} | {str(name) for e in group for name in e.get("index_names", [])})[:20],
        "duplicate_key_fields": sorted({str(field) for e in group for field in e.get("duplicate_key_fields", [])})[:20],
        "plan_summaries": sorted({str(e["plan_summary"]) for e in group if e.get("plan_summary")})[:20],
        "app_names": sorted({str(e["app_name"]) for e in group if e.get("app_name")})[:20],
        "query_shapes": shapes[:5],
        "duration_ms": numeric_summary(group, "duration_ms"),
        "keys_examined": numeric_summary(group, "keys_examined"),
        "docs_examined": numeric_summary(group, "docs_examined"),
        "n_returned": numeric_summary(group, "n_returned"),
        "queue_time_us": numeric_summary(group, "queue_time_us"),
    }
    if not any(details.values()):
        return None
    return details


def redact_original_log(raw_line: str | None) -> str | None:
    """Preserve the first source record while removing query and secret values."""
    if not raw_line:
        return None
    try:
        original = json.loads(raw_line)

        def scrub(value: Any, key: str = "") -> Any:
            key_lower = key.lower()
            if key in SENSITIVE_QUERY_KEYS or any(token in key_lower for token in ("password", "passwd", "token", "secret", "credential")):
                return "<redacted>"
            if key_lower in {"command", "originatingcommand"}:
                return query_shape(value, keep_options=True)
            if key_lower in {"query", "filter", "updates", "update", "insert", "documents", "deletes", "q", "u", "keyvalue", "keys", "indexspec", "keypattern"}:
                return query_shape(value)
            if key_lower in {"msg", "message"}:
                return redact_message(str(value))
            if isinstance(value, dict):
                return {str(child_key): scrub(child_value, str(child_key)) for child_key, child_value in value.items()}
            if isinstance(value, list):
                return [scrub(item, key) for item in value[:20]]
            if isinstance(value, str):
                return redact_message(value)
            return value

        return json.dumps(scrub(original), sort_keys=True)
    except (json.JSONDecodeError, TypeError):
        return redact_message(raw_line)


def sample_log(event: dict[str, Any]) -> dict[str, Any]:
    """Return the first occurrence as safe source-line and structured evidence."""
    return {
        "raw_line": redact_original_log(event.get("raw_line")),
        "source_file": event.get("source_file"),
        "timestamp": event.get("timestamp"),
        "severity": event.get("severity"),
        "component": event.get("component"),
        "event_id": event.get("event_id"),
        "message": redact_message(str(event.get("message") or "")),
        "namespace": event.get("namespace"),
        "operation_name": event.get("operation_name"),
        "error_code": event.get("error_code"),
        "error_code_name": event.get("error_code_name"),
        "index_name": event.get("index_name"),
        "index_names": event.get("index_names", []),
        "duplicate_key_fields": event.get("duplicate_key_fields", []),
        "query_hash": event.get("query_hash"),
        "plan_summary": event.get("plan_summary"),
        "app_name": event.get("app_name"),
        "query_shape": event_shape(event),
        "duration_ms": event.get("duration_ms"),
        "keys_examined": event.get("keys_examined"),
        "docs_examined": event.get("docs_examined"),
        "n_returned": event.get("n_returned"),
    }


def parse_line(line: str) -> tuple[dict[str, Any] | None, str | None]:
    text = line.strip()
    if not text:
        return None, "blank"
    try:
        obj = _loads_line(text)
        if not isinstance(obj, dict):
            return None, "non_object_json"
        event = _full_event(obj, text)
        event_shape(event)
        return {**_EVENT_DEFAULTS, **event}, None
    except json.JSONDecodeError:
        return _legacy_event(text)


def _wait_totals(value: Any) -> tuple[float | None, float | None]:
    """(timeAcquiringMicros total, acquireWaitCount total) across every lock resource and mode."""
    if not isinstance(value, dict):
        return None, None
    micros = waits = 0.0
    seen = False
    for resource in value.values():
        if not isinstance(resource, dict):
            continue
        for key, total in (("timeAcquiringMicros", "micros"), ("acquireWaitCount", "waits")):
            modes = resource.get(key)
            if isinstance(modes, dict):
                for mode_value in modes.values():
                    if isinstance(mode_value, (int, float)) and not isinstance(mode_value, bool):
                        seen = True
                        if total == "micros": micros += mode_value
                        else: waits += mode_value
    return (micros, waits) if seen else (None, None)


_TARGET_KEY = os.environ.get("MONGODB_LOG_DIAG_TARGET_KEY", "mongodb-log-diagnostic").encode()
_VALUE_WRAPPERS = frozenset({"$oid", "$numberLong", "$numberInt", "$numberDouble", "$numberDecimal", "$date", "$uuid", "$binary", "$timestamp"})
_WRITE_TYPES = frozenset({"update", "remove", "delete", "findandmodify"})


def _equality_value(value: Any) -> tuple[bool, Any]:
    """(is equality, comparable value) for one filter value; operators other than $eq are not equality."""
    if isinstance(value, dict):
        keys = list(value)
        if len(keys) == 1 and keys[0] in _VALUE_WRAPPERS and isinstance(value[keys[0]], (str, int, float)):
            return True, f"{keys[0]}:{value[keys[0]]}"  # canonical string keeps the hashing fast path
        if keys and all(str(k) in _VALUE_WRAPPERS for k in keys):
            return True, value
        if keys == ["$eq"]:
            return _equality_value(value["$eq"])
        if any(str(k).startswith("$") for k in keys):
            return False, None
        return True, value  # embedded-document equality
    if isinstance(value, list):
        return False, None
    return True, value


def write_target(namespace: Any, filter_doc: Any) -> dict[str, Any] | None:
    """Redacted identity of the document(s) a write addresses: equality field names plus a keyed hash of
    their values. Literal values are never emitted; set MONGODB_LOG_DIAG_TARGET_KEY to change the key."""
    if not isinstance(filter_doc, dict) or not filter_doc:
        return None
    fields: dict[str, Any] = {}
    for key, value in filter_doc.items():
        name = str(key)
        if name.startswith("$"):
            continue
        equal, comparable = _equality_value(value)
        if equal:
            fields[name] = comparable
    if not fields:
        return None
    names = sorted(fields)[:5]
    values = [fields[n] if isinstance(fields[n], str) or isinstance(fields[n], (dict, list)) else f"#{type(fields[n]).__name__}:{fields[n]}" for n in names]
    if all(isinstance(v, str) for v in values):
        material = "\x1f".join([str(namespace), *names, "\x1e", *values])  # fast path: plain string values
    else:
        material = json.dumps([str(namespace), names, values], sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.blake2b(material.encode(), key=_TARGET_KEY[:64], digest_size=8).hexdigest()
    return {"id": digest, "fields": names}


_STATEMENT_KEYS = frozenset({"q", "u", "multi", "upsert", "arrayFilters", "hint", "collation", "limit", "c"})


def _write_filter(attr: dict[str, Any], command: dict[str, Any]) -> tuple[str | None, Any]:
    """(write type, filter) for update/delete/findAndModify records, else (None, None)."""
    op_type = str(attr.get("type") or "").lower()
    if "findAndModify" in command or "findandmodify" in command:
        return "findAndModify", command.get("query")
    for key, kind, statement_key in (("updates", "update", "q"), ("deletes", "delete", "q")):
        statements = command.get(key)
        if isinstance(statements, list):
            if len(statements) == 1 and isinstance(statements[0], dict):
                return kind, statements[0].get(statement_key)
            return kind, None
    if op_type in _WRITE_TYPES:
        return op_type, command.get("q") if "q" in command else command.get("query")
    return None, None


# attr fields copied to the event when they hold a scalar.
_ATTR_FIELDS = {
    "durationMillis": "duration_ms", "workingMillis": "working_millis", "cpuNanos": "cpu_nanos",
    "waitForWriteConcernDurationMillis": "wait_for_write_concern_duration_millis", "reslen": "reslen", "numYields": "num_yields",
    "totalOplogSlotDurationMicros": "total_oplog_slot_duration_micros", "ninserted": "ninserted", "keysInserted": "keys_inserted",
    "nMatched": "n_matched", "nModified": "n_modified", "nUpserted": "n_upserted", "keysDeleted": "keys_deleted", "ordered": "ordered",
    "keysExamined": "keys_examined", "docsExamined": "docs_examined", "nreturned": "n_returned", "nBatches": "n_batches",
    "cursorid": "cursor_id", "planCacheShapeHash": "plan_cache_shape_hash", "planCacheKey": "plan_cache_key",
    "queryFramework": "query_framework", "planSummary": "plan_summary", "appName": "app_name", "type": "op_type",
    "connectionCount": "connection_count",  # 1.11
    # 1.6 concurrency evidence
    "writeConflicts": "write_conflicts", "temporarilyUnavailableErrors": "temporarily_unavailable_errors",
    "prepareReadConflicts": "prepare_read_conflicts", "prepareConflictDurationMillis": "prepare_conflict_duration_millis",
}
# What parse_line() reports for a field the record does not have. Inside the extractor such keys are simply absent.
_EVENT_DEFAULTS = {
    **dict.fromkeys(_ATTR_FIELDS.values()), "duration_millis": None, "storage": None, "query_hash": None, "has_sort_stage": False,
    "queue_time_us": None, "lock_wait_micros": None, "lock_wait_count": None, "flow_control_micros": None, "flow_control_wait_count": None,
    "write_kind": None, "write_target": None, "termination_cause": None, "abort_cause": None, "was_prepared": None,
    "time_active_micros": None, "time_inactive_micros": None, "query_shape": None, "repl_transition": None, "is_change_stream": False,
    "error_code": None, "error_code_name": None, "index_name": None, "index_names": [],
}


def _full_event(obj: dict[str, Any], text: str, msg: str | None = None, info: tuple | None = None,
                timestamp: tuple[str | None, bool] | None = None) -> dict[str, Any]:
    """Every field of one structured record (used for error, slow and other non-routine lines).

    Fields the record does not have are left out; ``query_shape`` is built by :func:`event_shape` on demand."""
    attr = obj.get("attr")
    if not isinstance(attr, dict): attr = {}
    get = attr.get
    if msg is None: msg = str(obj.get("msg") or obj.get("message") or "")
    if info is None: info = _message_info(msg)
    if timestamp is None: timestamp = parse_time_checked(obj.get("t"))
    inferred = info[1]
    event = {
        "timestamp": timestamp[0], "_ts_ok": timestamp[1], "severity": normalize_severity(obj.get("s")), "component": scalar(obj.get("c")),
        "event_id": scalar(obj.get("id")), "context": scalar(obj.get("ctx")), "message": msg, "fingerprint": info[0],
        "namespace": scalar(get("ns")) or inferred.get("namespace"), "duplicate_key_fields": list(inferred.get("duplicate_key_fields", ())),
        "raw_line": text, "_driver_obj": obj,
    }
    field = _ATTR_FIELDS.get
    for key, value in attr.items():
        name = field(key)
        if name is not None and value is not None and value.__class__ is not dict and value.__class__ is not list:
            event[name] = value
    if "duration_ms" in event: event["duration_millis"] = event["duration_ms"]
    storage = get("storage")
    if storage and isinstance(storage, dict): event["storage"] = storage
    query_hash = scalar(get("queryHash") or get("queryShapeHash"))
    if query_hash is not None: event["query_hash"] = query_hash
    if get("hasSortStage"): event["has_sort_stage"] = True
    queues = get("queues")
    if isinstance(queues, dict):
        queued = scalar(queues.get("execution", {}).get("totalTimeQueuedMicros"))
        if queued is not None: event["queue_time_us"] = queued
    # 1.6 concurrency evidence (transaction outcome, lock/flow-control waits, write target).
    lock_micros, lock_waits = _wait_totals(get("locks"))
    if lock_micros is not None: event["lock_wait_micros"], event["lock_wait_count"] = lock_micros, lock_waits
    flow = get("flowControl")
    if flow and isinstance(flow, dict):
        event["flow_control_micros"], event["flow_control_wait_count"] = scalar(flow.get("timeAcquiringMicros")), scalar(flow.get("acquireWaitCount"))
    command = get("command")
    if not isinstance(command, dict): command = {}
    write_kind, write_filter = _write_filter(attr, command)
    if write_kind: event["write_kind"], event["write_target"] = write_kind, write_target(get("ns"), write_filter)
    if "terminationCause" in attr:
        event.update(termination_cause=scalar(get("terminationCause")), abort_cause=scalar(get("abortCause")),
                     was_prepared=get("wasPrepared") if isinstance(get("wasPrepared"), bool) else None,
                     time_active_micros=scalar(get("timeActiveMicros")), time_inactive_micros=scalar(get("timeInactiveMicros")))
    event["read_preference"] = read_preference(attr)  # 1.12
    transition = repl_transition(obj, attr, msg)  # 1.12
    if transition: event["repl_transition"] = transition
    # Raw-text pre-check: the key can only be present if "$changeStream" (or an escape) is in the line.
    if ("$changeStream" in text or "\\u" in text) and (_contains_change_stream(get("command")) or _contains_change_stream(get("originatingCommand"))):
        event["is_change_stream"] = True
    operation = scalar(get("commandName") or get("operation") or get("op"))
    if not operation:
        first = next((key for key in command if key not in _NOT_COMMAND_KEYS), None)
        # 1.7: a WRITE-component update/remove record logs the statement ({q, u, multi, ...}), not the
        # command; its first key is a statement field, so use the record type instead of "q".
        operation = scalar(get("type")) if first in _STATEMENT_KEYS and get("type") else first if first is not None else inferred.get("operation_name")
    event["operation_name"] = operation
    nested_error = get("error")
    if not isinstance(nested_error, dict): nested_error = {}
    for name, value in (("error_code", scalar(get("code")) or scalar(nested_error.get("code")) or scalar(get("errCode")) or inferred.get("error_code")),
                        ("error_code_name", scalar(get("codeName")) or scalar(nested_error.get("codeName")) or scalar(get("errName")) or inferred.get("error_code_name")),
                        ("index_name", scalar(get("indexName")) or inferred.get("index_name"))):
        if value is not None: event[name] = value
    indexes = command.get("indexes")
    if indexes and isinstance(indexes, list):
        event["index_names"] = [str(item.get("name")) for item in indexes if isinstance(item, dict) and item.get("name")][:20]
    return event


def _legacy_event(text: str) -> tuple[dict[str, Any] | None, str | None]:
    if True:
        match = LEGACY_RE.match(text)
        if not match:
            return None, "unparsed"
        gd = match.groupdict()
        message = gd.get("msg") or ""
        timestamp = parse_time_checked(gd.get("ts"))
        event = {
            "timestamp": timestamp[0],
            "_ts_ok": timestamp[1],
            "severity": normalize_severity(gd.get("sev")),
            "component": gd.get("component"),
            "event_id": gd.get("id"),
            "context": gd.get("ctx"),
            "message": message,
            "fingerprint": fingerprint(message),
            "namespace": None,
            "duration_ms": None,
            "working_millis": None,
            "duration_millis": None,
            "cpu_nanos": None,
            "storage": None,
            "wait_for_write_concern_duration_millis": None,
            "reslen": None,
            "num_yields": None,
            "total_oplog_slot_duration_micros": None,
            "ninserted": None,
            "keys_inserted": None,
            "n_matched": None,
            "n_modified": None,
            "n_upserted": None,
            "keys_deleted": None,
            "ordered": None,
            "keys_examined": None,
            "docs_examined": None,
            "n_returned": None,
            "n_batches": None,
            "cursor_id": None,
            "plan_cache_shape_hash": None,
            "plan_cache_key": None,
            "query_framework": None,
            "is_change_stream": False,
            "plan_summary": None,
            "query_hash": None,
            "has_sort_stage": False,
            "queue_time_us": None,
            "app_name": None,
            "query_shape": None,
            "operation_name": infer_error_metadata(message).get("operation_name"),
            "error_code": infer_error_metadata(message).get("error_code"),
            "error_code_name": infer_error_metadata(message).get("error_code_name"),
            "index_name": infer_error_metadata(message).get("index_name"),
            "index_names": [],
            "duplicate_key_fields": infer_error_metadata(message).get("duplicate_key_fields", []),
            "raw_line": text,
        }
        return event, None



_NOT_COMMAND_KEYS = frozenset({"$db", "lsid", "$clusterTime"})


def parse_record(line: str, slow_ms: float) -> tuple[dict[str, Any] | None, str | None, bool, bool]:
    """(event, skip reason, is_error, is_slow). Routine lines get a light event with only the fields
    the summary reads for counts, categories, buckets and find samples; error and slow lines get the
    full event (:func:`parse_line`). Both produce identical summaries."""
    text = line.strip()
    if not text:
        return None, "blank", False, False
    try:
        obj = _loads_line(text)
    except json.JSONDecodeError:
        event, reason = _legacy_event(text)
        if event is None: return None, reason, False, False
        return event, None, is_error_event(event), is_slow_operation(event, slow_ms)
    if not isinstance(obj, dict):
        return None, "non_object_json", False, False
    attr = obj.get("attr")
    if not isinstance(attr, dict): attr = {}
    msg = str(obj.get("msg") or obj.get("message") or "")
    info = _message_info(msg)
    severity = normalize_severity(obj.get("s"))
    timestamp = parse_time_checked(obj.get("t"))
    duration = scalar(attr.get("durationMillis"))
    error = severity in {"E", "F"} or info[2]
    lowered = msg.strip().lower()
    slow = lowered == "slow query" or lowered.startswith("slow query ") or (duration is not None and float(duration) >= slow_ms)
    if error or slow or "writeConflicts" in attr or "terminationCause" in attr or "temporarilyUnavailableErrors" in attr:
        return _full_event(obj, text, msg, info, timestamp), None, error, slow
    inferred = info[1]
    operation = scalar(attr.get("commandName") or attr.get("operation") or attr.get("op"))
    if not operation:
        command = attr.get("command")
        first = next((str(key) for key in command if str(key) not in _NOT_COMMAND_KEYS), None) if isinstance(command, dict) else None
        operation = first if first is not None else inferred.get("operation_name")
    event = {
        "timestamp": timestamp[0], "_ts_ok": timestamp[1], "severity": severity, "component": scalar(obj.get("c")),
        "message": msg, "fingerprint": info[0], "namespace": scalar(attr.get("ns")) or inferred.get("namespace"),
        "duration_ms": duration, "plan_summary": scalar(attr.get("planSummary")), "keys_examined": scalar(attr.get("keysExamined")),
        "docs_examined": scalar(attr.get("docsExamined")), "n_returned": scalar(attr.get("nreturned")),
        "operation_name": operation, "raw_line": text, "_driver_obj": obj, "event_id": obj.get("id"),
    }
    if "connectionCount" in attr: event["connection_count"] = scalar(attr.get("connectionCount"))  # 1.11
    transition = repl_transition(obj, attr, msg)  # 1.12
    if transition: event["repl_transition"] = transition
    return event, None, False, False


def needs_driver_scan(event: dict[str, Any], have_version: bool) -> bool:
    """Raw-text pre-filter for the driver accumulator: a record can only add a driver observation if
    it names a driver key, or set the server version if it has buildInfo. Escaped keys are scanned."""
    if "_driver_obj" not in event:
        return False  # legacy text line: the accumulator cannot decode it either
    raw = event.get("raw_line") or ""
    return "river" in raw or "\\u" in raw or (not have_version and "buildInfo" in raw)


def _contains_change_stream(value: Any) -> bool:
    if isinstance(value, dict):
        if "$changeStream" in value:
            return True
        return any(_contains_change_stream(child) for child in value.values())
    if isinstance(value, list):
        return any(_contains_change_stream(child) for child in value)
    return False


def is_slow_operation(event: dict[str, Any], slow_ms: float) -> bool:
    message = str(event.get("message") or "").strip().lower()
    # MongoDB explicitly labels these records even when duration is below the configured threshold.
    explicitly_slow = message == "slow query" or message.startswith("slow query ")
    duration = event.get("duration_ms")
    return explicitly_slow or (duration is not None and float(duration) >= slow_ms)


def category_for(event: dict[str, Any]) -> str | None:
    sev = event.get("severity") or ""
    message_category = _message_info(event["message"])[3]
    if sev in {"F", "E"} or message_category == "fatal_assertion":
        return "fatal_assertion"
    if message_category:
        return message_category
    if (event.get("write_conflicts") or 0) > 0 or (event.get("temporarily_unavailable_errors") or 0) > 0 or str(event.get("error_code_name") or "") in CONFLICT_ERROR_NAMES:
        return "concurrency_conflict"
    duration = event.get("duration_ms")
    plan = str(event.get("plan_summary") or "")
    examined = max(float(event.get("keys_examined") or 0), float(event.get("docs_examined") or 0))
    returned = float(event.get("n_returned") or 0)
    if (duration is not None and float(duration) >= 1000) or "COLLSCAN" in plan.upper() or (returned > 0 and examined / returned >= 100):
        return "inefficient_query"
    if sev == "W":
        return "warning_pattern"
    return None


# Error code names that indicate concurrency conflicts or transaction retries (MongoDB error codes).
CONFLICT_ERROR_NAMES = frozenset({"WriteConflict", "NoSuchTransaction", "LockTimeout", "LockBusy", "TemporarilyUnavailable", "TransactionTooOld", "TransientTransactionError", "PreparedTransactionInProgress"})
CONFLICT_ERROR_CODES = {"112": "WriteConflict", "251": "NoSuchTransaction", "24": "LockTimeout", "46": "LockBusy", "365": "TemporarilyUnavailable", "225": "TransactionTooOld", "267": "PreparedTransactionInProgress"}


def _conflict_error_name(event: dict[str, Any]) -> str | None:
    name = event.get("error_code_name")
    if name and str(name) in CONFLICT_ERROR_NAMES:
        return str(name)
    code = event.get("error_code")
    if code is not None and str(code) in CONFLICT_ERROR_CODES:
        return CONFLICT_ERROR_CODES[str(code)]
    if _message_info(str(event.get("message") or ""))[3] == "concurrency_conflict":
        return "message:" + _message_info(str(event.get("message") or ""))[0]
    return None


# Keys derived from "YYYY-MM-DDTHH:MM" are the same for every record of a minute.
_MINUTE_KEYS: dict[str, tuple[str, str]] = {}
_BUCKET_KEYS: dict[tuple[str, int], str] = {}


def _minute_key(event: dict[str, Any]) -> tuple[str, str] | None:
    timestamp = event.get("timestamp")
    if timestamp and event.get("_ts_ok") and timestamp[:4] >= "1000":
        prefix = timestamp[:16]
        key = _MINUTE_KEYS.get(prefix)
        if key is None:
            if len(_MINUTE_KEYS) >= _CACHE_LIMIT: _MINUTE_KEYS.clear()
            key = _MINUTE_KEYS[prefix] = (prefix[:4] + prefix[5:7] + prefix[8:10], prefix[11:13] + "H" + prefix[14:16])
        return key
    compact = _compact_timestamp(timestamp)
    return (compact[0], compact[1][:2] + "H" + compact[1][3:5]) if compact else None


def bucket(timestamp: str | None, minutes: int) -> str | None:
    if not timestamp:
        return None
    try:
        value = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        minute = (value.minute // minutes) * minutes
        return value.replace(minute=minute, second=0, microsecond=0).isoformat().replace("+00:00", "Z")
    except ValueError:
        return None


def _bucket_event(event: dict[str, Any], minutes: int) -> str | None:
    timestamp = event.get("timestamp")
    if timestamp and event.get("_ts_ok"):
        prefix = timestamp[:16], minutes
        key = _BUCKET_KEYS.get(prefix)
        if key is None:
            if len(_BUCKET_KEYS) >= _CACHE_LIMIT: _BUCKET_KEYS.clear()
            key = _BUCKET_KEYS[prefix] = f"{timestamp[:14]}{(int(timestamp[14:16]) // minutes) * minutes:02d}:00Z"
        return key
    return bucket(timestamp, minutes)


def _compact_event(event: dict[str, Any]) -> tuple[str, str] | None:
    timestamp = event.get("timestamp")
    if timestamp and event.get("_ts_ok") and timestamp[:4] >= "1000":
        return timestamp[0:4] + timestamp[5:7] + timestamp[8:10], timestamp[11:19] + "." + (timestamp[20:22] if len(timestamp) > 20 else "00")
    return _compact_timestamp(timestamp)


def _compact_timestamp(timestamp: Any) -> tuple[str, str] | None:
    """Return UTC YYYYMMDD and HH:MM:SS.cc keys for occurrence maps."""
    if not timestamp:
        return None
    try:
        value = dt.datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(dt.timezone.utc)
    centiseconds = value.microsecond // 10000
    return value.strftime("%Y%m%d"), f"{value:%H:%M:%S}.{centiseconds:02d}"


def _slow_message_after_plan_summary(message: Any) -> str | None:
    text = redact_message(str(message or ""))
    index = text.find("planSummary")
    return text[index:] if index >= 0 else None


def _bounded_add(values: list[Any], value: Any, limit: int = 2048) -> None:
    if value is not None and len(values) < limit:
        values.append(value)


def _add_stat(state: dict[str, Any], name: str, value: Any) -> None:
    if value.__class__ is int and value < 9007199254740992:
        number = float(value)
    elif value is None or isinstance(value, bool):
        return
    else:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return
    item = state.get(name)
    if item is None:
        state[name] = {"values": [number], "count": 1, "total": 0.0 + number, "min": number, "max": number}
        return
    item["count"] += 1
    item["total"] += number
    if number < item["min"]: item["min"] = number
    if number > item["max"]: item["max"] = number
    values = item["values"]
    if len(values) < 2048: values.append(number)


def _add_stats(state: dict[str, Any], metrics: list[tuple[str, Any]]) -> None:
    """``_add_stat`` for each (name, value): same result, without a call per metric."""
    get = state.get
    for name, value in metrics:
        if value.__class__ is not int or value > 9007199254740992:
            _add_stat(state, name, value)
            continue
        item = get(name)
        if item is None:
            _add_stat(state, name, value)
            continue
        number = float(value)
        item["count"] += 1
        item["total"] += number
        if number < item["min"]: item["min"] = number
        elif number > item["max"]: item["max"] = number
        values = item["values"]
        if len(values) < 2048: values.append(number)


def _render_stat(item: dict[str, Any] | None) -> dict[str, float] | None:
    """1.9: every statistic object carries ``total`` (sum over the records that reported the metric) and
    ``count`` (how many records reported it), not only CPU; ``avg`` is ``total / count``."""
    if not item or not item.get("count"):
        return None
    values = item["values"]
    return {"min": item["min"], "median": median(values) if values else item["total"] / item["count"], "max": item["max"],
            "avg": round(item["total"] / item["count"], 2), "total": round(item["total"], 2), "count": item["count"]}


# 1.9: storage-engine cost of a slow operation, aggregated at the group and global level (the occurrences keep
# the raw ``storage`` object). MongoDB logs the counters under ``attr.storage.data``; some versions put them
# directly under ``attr.storage``. Output names carry a ``storage`` prefix so they cannot be confused with other
# counters. Zero values are skipped (like writeConflicts): each statistic covers the records that read/wrote.
STORAGE_STAT_FIELDS = (("bytesRead", "storageBytesRead"), ("timeReadingMicros", "storageTimeReadingMicros"),
                       ("bytesWritten", "storageBytesWritten"), ("timeWritingMicros", "storageTimeWritingMicros"))


def _storage_stats(storage: Any) -> list[tuple[str, float]]:
    if not isinstance(storage, dict):
        return []
    data = storage.get("data") if isinstance(storage.get("data"), dict) else storage
    out = []
    for source, name in STORAGE_STAT_FIELDS:
        value = data.get(source)
        if isinstance(value, dict):  # extended JSON {"$numberLong": "123"}
            value = value.get("$numberLong", value.get("$numberInt", value.get("$numberDouble")))
        if value is None or isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number:
            out.append((name, number))
    return out


# 1.10: per trend bucket, the CPU time and storage bytes of slow operations and the query hashes that used the
# most of each. Totals are exact; the per-hash table is bounded per bucket (operations of hashes beyond the cap
# still count in the totals and are reported as ``top_query_hashes_capped_ops``).
# 1.11: connections created and closed per trend bucket, from "Connection accepted" (id 22943) and
# "Connection ended" (id 22944) records, or the legacy text lines "connection accepted from ..." and
# "end connection ...". ``connections_open_max`` is the highest open-connection count those records report in
# the bucket (attr.connectionCount, legacy "(N connections now open)").
_CONN_CREATED_IDS = frozenset({22943, "22943"})
_CONN_CLOSED_IDS = frozenset({22944, "22944"})
_LEGACY_CONN_OPEN_RE = re.compile(r"\((\d+) connections? now open\)")


def connection_change(event_id: Any, message: str) -> str | None:
    """"created", "closed" or None for one log record (by log id, else by the legacy message text)."""
    if event_id is not None and event_id != "":
        if event_id in _CONN_CREATED_IDS: return "created"
        if event_id in _CONN_CLOSED_IDS: return "closed"
        if not isinstance(event_id, str): return None
    head = message[:20].lower()
    if head.startswith("connection accepted"): return "created"
    if head.startswith("end connection") or head.startswith("connection ended"): return "closed"
    return None


def _open_connections(event: dict[str, Any]) -> int | None:
    count = event.get("connection_count")
    if count is None:
        match = _LEGACY_CONN_OPEN_RE.search(str(event.get("message") or ""))
        return int(match.group(1)) if match else None
    try:
        return int(count)
    except (TypeError, ValueError):
        return None


TREND_TOP_QUERY_HASHES = 3
TREND_MAX_HASHES_PER_BUCKET = 5000
TREND_HASH_METRICS = (("top_cpu_query_hashes", 0, "cpu_nanos"), ("top_disk_read_query_hashes", 1, "bytes_read"),
                      ("top_disk_write_query_hashes", 2, "bytes_written"))


def _number(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, dict):  # extended JSON {"$numberLong": "123"}
        value = value.get("$numberLong", value.get("$numberInt", value.get("$numberDouble")))
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if number > 0 else 0.0


_OCCURRENCE_FIELDS = {
    "duration_ms": "duration_ms", "working_millis": "workingMillis", "duration_millis": "durationMillis", "cpu_nanos": "cpuNanos",
    "storage": "storage", "wait_for_write_concern_duration_millis": "waitForWriteConcernDurationMillis", "reslen": "reslen", "num_yields": "numYields",
    "total_oplog_slot_duration_micros": "totalOplogSlotDurationMicros", "ninserted": "ninserted", "keys_inserted": "keysInserted", "n_matched": "nMatched",
    "n_modified": "nModified", "n_upserted": "nUpserted", "keys_deleted": "keysDeleted", "ordered": "ordered",
    "docs_examined": "docs_examined", "keys_examined": "keys_examined", "n_returned": "n_returned", "n_batches": "nBatches",
    "cursor_id": "cursorid", "plan_cache_shape_hash": "planCacheShapeHash", "plan_cache_key": "planCacheKey", "query_framework": "queryFramework",
    "write_conflicts": "writeConflicts", "temporarily_unavailable_errors": "temporarilyUnavailableErrors", "prepare_read_conflicts": "prepareReadConflicts", "prepare_conflict_duration_millis": "prepareConflictDurationMillis",
    "lock_wait_micros": "lockWaitMicros", "lock_wait_count": "lockWaitCount", "flow_control_micros": "flowControlMicros", "queue_time_us": "queueTimeMicros",
    "op_type": "opType", "termination_cause": "terminationCause",
}


def _occurrence_detail(event: dict[str, Any]) -> dict[str, Any]:
    """The retained detail of one slow operation (built only for occurrences the sample keeps)."""
    field = _OCCURRENCE_FIELDS.get
    detail = {}
    for src, value in event.items():
        dest = field(src)
        if dest is not None and value is not None: detail[dest] = value
    # Zero-valued wait/conflict counters carry no evidence; drop them to keep occurrences compact.
    for name in ("writeConflicts", "temporarilyUnavailableErrors", "prepareReadConflicts", "prepareConflictDurationMillis", "lockWaitMicros", "lockWaitCount", "flowControlMicros", "queueTimeMicros"):
        if detail.get(name) == 0:
            del detail[name]
    target = event.get("write_target")
    if target:
        detail["target"] = target["id"]
    # 1.5: lossless trimming. namespace is part of the group key; a false has_sort_stage equals "absent";
    # durationMillis is a duplicate of duration_ms whenever the two are equal.
    if event.get("has_sort_stage"):
        detail["has_sort_stage"] = True
    if "durationMillis" in detail and detail["durationMillis"] == detail.get("duration_ms"):
        del detail["durationMillis"]
    slow_message = _slow_message_after_plan_summary(event.get("message"))
    if slow_message:
        detail["slow_message"] = slow_message
    return detail


GROUP_LEVEL_OCCURRENCE_FIELDS = ("planCacheShapeHash", "planCacheKey", "queryFramework", "opType")


def _slow_group_occurrences(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Group-constant occurrence fields hoisted to the group, plus the trimmed occurrence map.

    A field moves to the group only when every retained occurrence carries the same value, and a
    per-occurrence slow_message is dropped only when it equals the group's sample_message, so
    every occurrence's original detail can be rebuilt from group + occurrence."""
    for items in state["occurrences"].values():  # occurrences parsed by a worker process are still packed
        for entry in items:
            for key, detail in entry.items():
                if detail.__class__ is tuple: entry[key] = dict(zip(*detail))
    details = [detail for items in state["occurrences"].values() for entry in items for detail in entry.values()]
    hoisted: dict[str, Any] = {}
    for field in GROUP_LEVEL_OCCURRENCE_FIELDS:
        if details and all(field in d for d in details):
            first = details[0][field]
            if all(d[field] == first for d in details):
                hoisted[field] = first
    sample = state["sample_message"]
    if not hoisted and not any("slow_message" in d for d in details):
        return hoisted, {date: values for date, values in sorted(state["occurrences"].items())}
    occurrences = {}
    for date, items in sorted(state["occurrences"].items()):
        occurrences[date] = [{key: {k: v for k, v in detail.items() if k not in hoisted and not (k == "slow_message" and v == sample)} for key, detail in entry.items()} for entry in items]
    return hoisted, occurrences


class StreamingSummary:
    """Bounded, one-pass summary state; raw events are never retained."""
    MAX_GROUPS = 10000
    MAX_OCCURRENCES_PER_GROUP = 2000
    MAX_MESSAGES = 5000
    MAX_BUCKET_HASHES = TREND_MAX_HASHES_PER_BUCKET
    # Order-dependent steps are methods (_accumulate, _count_message, _count_group_target, _minute,
    # _track_target, _keep_occurrence) so that parallel_extract.ChunkSummary can log them for an in-order
    # replay while sharing the rest of add().
    _set = set

    def __init__(self, slow_ms: float, bucket_minutes: int) -> None:
        self.slow_ms = slow_ms
        self.bucket_minutes = bucket_minutes
        self.severity = collections.Counter()
        self.components = collections.Counter()
        self.messages = collections.Counter()
        self.categories = collections.Counter()
        self.category_details: dict[str, dict[str, Any]] = {}
        self.buckets: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        # 1.10: slow-operation cost per trend bucket (CPU, storage) and per (query hash, namespace).
        self.bucket_slow: dict[str, dict[str, Any]] = {}
        self.bucket_open_connections: dict[str, int] = {}  # 1.11: highest open-connection count per bucket
        self.error_groups: dict[str, dict[str, Any]] = {}
        self.slow_groups: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.slow_global = {"count": 0, "collscan_count": 0, "change_stream_count": 0, "stats": {}}
        self.first_timestamp = None
        self.last_timestamp = None
        self.parsed_records = 0
        self.error_events = 0
        self.find_events: list[dict[str, Any]] = []
        # 1.6: bounded concurrency and per-minute timeline state.
        self.timeline: dict[str, dict[str, collections.Counter]] = collections.defaultdict(dict)
        self.timeline_dropped = 0
        self.targets: dict[tuple[Any, str], dict[str, Any]] = {}
        self.target_pruned = 0
        self.target_cells = 0
        # 1.8: write conflicts grouped by (namespace, query): distinct conflicting documents per query.
        self.conflict_queries: dict[tuple[str, str], dict[str, Any]] = {}
        self.conflict_queries_dropped = 0
        self.namespace_writes = collections.Counter()
        self.concurrency = {"records_with_write_conflicts": 0, "write_conflicts_total": 0.0, "temporarily_unavailable_total": 0.0,
                            "prepare_read_conflicts_total": 0.0, "lock_wait_micros_total": 0.0, "lock_wait_records": 0,
                            "flow_control_micros_total": 0.0, "flow_control_records": 0, "queue_time_micros_total": 0.0,
                            "conflict_errors": collections.Counter(), "write_conflicts_by_namespace": collections.Counter(),
                            "write_conflicts_by_operation": collections.Counter(), "write_conflicts_by_app": collections.Counter(),
                            "write_conflicts_stat": {}, "first_conflict": None, "last_conflict": None}
        self.transactions = {"records": 0, "termination_causes": collections.Counter(), "abort_causes": collections.Counter(),
                             "prepared": 0, "stats": {}, "first_seen": None, "last_seen": None}
        # 1.12: replica-set state transitions; segment i = time after the i-th transition (0 = before the first).
        self.repl_transitions: list[dict[str, Any]] = []
        self.repl_transitions_dropped = 0
        self.repl_segment = 0
        self.segment_writes = collections.Counter()           # slow client writes per segment (primary evidence)
        self.segment_secondary_reads = collections.Counter()  # slow reads with a secondary* / nearest mode
        # Both are filled by finish() from the groups' "segment_modes".

    MAX_REPL_TRANSITIONS = 200
    MAX_TIMELINE_MINUTES = 20160  # 14 days of UTC minutes
    MAX_TARGETS = 10000
    MAX_CONFLICT_QUERIES = 500           # distinct (namespace, query) pairs with write conflicts
    MAX_CONFLICT_QUERY_TARGETS = 1000    # distinct documents counted per conflicting query
    MAX_CONFLICT_QUERIES_PER_TARGET = 10
    MAX_TARGET_MINUTES = 1440
    MAX_TARGET_CELLS = 200000  # global budget of (target, minute) cells across all tracked targets
    KEEP_MINUTES_FOR_TOP = 100

    @staticmethod
    def _accumulate(store: dict[str, Any], name: str, value: float) -> None:
        store[name] += value

    def _count_message(self, fp: str) -> None:
        messages = self.messages
        messages[fp] += 1
        if len(messages) > self.MAX_MESSAGES: self.messages = collections.Counter(dict(messages.most_common(2500)))

    @staticmethod
    def _count_group_target(state: dict[str, Any], target_id: str) -> None:
        targets = state["targets"]
        targets[target_id] += 1
        if len(targets) > 2000: state["targets"] = collections.Counter(dict(targets.most_common(1000)))

    def _minute(self, key: tuple[str, str] | None, records: int = 1) -> collections.Counter | None:
        if key is None:
            return None
        day = self.timeline[key[0]]
        counter = day.get(key[1])
        if counter is None:
            if sum(len(v) for v in self.timeline.values()) >= self.MAX_TIMELINE_MINUTES:
                self.timeline_dropped += records
                return None
            counter = day[key[1]] = collections.Counter()
        return counter

    def _track_target(self, event: dict[str, Any], minute: tuple[str, str] | None, conflict_query: str | None = None) -> None:
        target = event.get("write_target")
        namespace = event.get("namespace")
        if not target:
            return
        key = (namespace, target["id"])
        state = self.targets.get(key)
        if state is None:
            if len(self.targets) >= self.MAX_TARGETS:
                # Keep the heaviest half (Misra-Gries style); counts for later-seen targets become lower bounds.
                # 1.8: targets with write conflicts are kept first, so a conflicting document is never pruned
                # in favour of a merely busy one.
                keep = sorted(self.targets.items(), key=lambda item: (item[1]["write_conflicts"] <= 0, -item[1]["count"]))[: self.MAX_TARGETS // 2]
                self.target_pruned += len(self.targets) - len(keep)
                self.targets = dict(keep)
                self.target_cells = sum(len(item["minutes"]) for item in self.targets.values())
            # Light state: sums/maxima only (no median sample lists) so many distinct targets stay cheap.
            state = self.targets[key] = {"namespace": namespace, "target_id": target["id"], "filter_fields": target["fields"], "count": 0,
                                         "write_conflicts": 0.0, "records_with_write_conflicts": 0, "write_kinds": {},
                                         "app_names": set(), "query_hashes": set(), "plan_summaries": set(),
                                         "operation_names": set(), "max_write_conflicts_per_record": 0.0, "conflict_queries": {},
                                         "first_conflict": None, "last_conflict": None,
                                         "duration_total": 0.0, "duration_max": 0.0, "cpu_total": 0.0, "cpu_max": 0.0,
                                         "first_seen": None, "last_seen": None, "minutes": {}, "minutes_partial": False, "seen_after_pruning": self.target_pruned > 0}
        state["count"] += 1
        conflicts = float(event.get("write_conflicts") or 0)
        if conflicts > 0:
            state["write_conflicts"] += conflicts
            state["records_with_write_conflicts"] += 1
            state["max_write_conflicts_per_record"] = max(state["max_write_conflicts_per_record"], conflicts)
            # 1.8: which query (shape) produced the conflicts on this document: {query_key: [records, conflicts]}.
            qkey = conflict_query
            per_query = state["conflict_queries"]
            if qkey is not None and (qkey in per_query or len(per_query) < self.MAX_CONFLICT_QUERIES_PER_TARGET):
                bucket = per_query.setdefault(qkey, [0, 0.0])
                bucket[0] += 1; bucket[1] += conflicts
            ts = event.get("timestamp")
            if ts and (state["first_conflict"] is None or ts < state["first_conflict"]): state["first_conflict"] = ts
            if ts and (state["last_conflict"] is None or ts > state["last_conflict"]): state["last_conflict"] = ts
        kind = str(event.get("write_kind"))
        state["write_kinds"][kind] = state["write_kinds"].get(kind, 0) + 1
        for field, value in (("app_names", event.get("app_name")), ("query_hashes", event.get("query_hash")), ("plan_summaries", event.get("plan_summary")),
                             ("operation_names", event.get("operation_name") or event.get("op_type"))):
            if value is not None and len(state[field]) < 10: state[field].add(str(value))
        duration, cpu = event.get("duration_ms"), event.get("cpu_nanos")
        if duration is not None:
            state["duration_total"] += float(duration); state["duration_max"] = max(state["duration_max"], float(duration))
        if cpu is not None:
            state["cpu_total"] += float(cpu); state["cpu_max"] = max(state["cpu_max"], float(cpu))
        timestamp = event.get("timestamp")
        if timestamp and (state["first_seen"] is None or timestamp < state["first_seen"]): state["first_seen"] = timestamp
        if timestamp and (state["last_seen"] is None or timestamp > state["last_seen"]): state["last_seen"] = timestamp
        if minute:
            label = minute[0] + " " + minute[1]
            bucket = state["minutes"].get(label)
            if bucket is None:
                if self.target_cells >= self.MAX_TARGET_CELLS:
                    self._compact_target_minutes()
                if len(state["minutes"]) < self.MAX_TARGET_MINUTES and self.target_cells < self.MAX_TARGET_CELLS:
                    bucket = state["minutes"][label] = [0, 0.0]
                    self.target_cells += 1
                else:
                    state["minutes_partial"] = True
            if bucket is not None:
                bucket[0] += 1
                bucket[1] += conflicts

    def _track_conflict_query(self, event: dict[str, Any], conflicts: float) -> str:
        """1.8: fold one conflict-bearing record into its (namespace, query) group.

        Answers "which query conflicts, on how many distinct documents, with how many conflicts". Only
        records with writeConflicts > 0 reach this point: a busy query without conflicts is never listed.
        """
        get = event.get
        shape = None
        if get("query_hash"):
            qkey = "qh:" + str(get("query_hash"))
        elif (shape := event_shape(event)) is not None:
            qkey = "shape:" + hashlib.blake2b(json.dumps(shape, sort_keys=True, default=str).encode(), digest_size=6).hexdigest()
        else:
            qkey = "op:" + str(get("operation_name") or get("op_type") or "unknown")
        key = (str(get("namespace")), qkey)
        state = self.conflict_queries.get(key)
        if state is None:
            if len(self.conflict_queries) >= self.MAX_CONFLICT_QUERIES:
                self.conflict_queries_dropped += 1
                return qkey
            state = self.conflict_queries[key] = {"namespace": get("namespace"), "query_key": qkey, "query_hash": get("query_hash"),
                                                  "operation_names": self._set(), "plan_summaries": self._set(), "app_names": self._set(),
                                                  "write_conflicts": 0.0, "records_with_write_conflicts": 0, "max_write_conflicts_per_record": 0.0,
                                                  "targets": collections.Counter(), "targets_overflow": False, "records_without_target": 0,
                                                  "sample_query_shape": event_shape(event), "first_seen": None, "last_seen": None}
        state["write_conflicts"] += conflicts
        state["records_with_write_conflicts"] += 1
        state["max_write_conflicts_per_record"] = max(state["max_write_conflicts_per_record"], conflicts)
        if state["sample_query_shape"] is None:
            state["sample_query_shape"] = event_shape(event)
        for field, value in (("operation_names", get("operation_name") or get("op_type")), ("plan_summaries", get("plan_summary")), ("app_names", get("app_name"))):
            if value is not None and len(state[field]) < 10: state[field].add(str(value))
        target = get("write_target")
        if not target:
            state["records_without_target"] += 1
        elif target["id"] in state["targets"] or len(state["targets"]) < self.MAX_CONFLICT_QUERY_TARGETS:
            state["targets"][target["id"]] += conflicts
        else:
            state["targets_overflow"] = True
        ts = get("timestamp")
        if ts and (state["first_seen"] is None or ts < state["first_seen"]): state["first_seen"] = ts
        if ts and (state["last_seen"] is None or ts > state["last_seen"]): state["last_seen"] = ts
        return qkey

    def _compact_target_minutes(self) -> None:
        """Keep per-minute detail only for the heaviest targets once the global cell budget is reached."""
        top = {id(item) for item in sorted(self.targets.values(), key=lambda item: -item["count"])[: self.KEEP_MINUTES_FOR_TOP]}
        for item in self.targets.values():
            if id(item) not in top and item["minutes"]:
                item["minutes"] = {}
                item["minutes_partial"] = True
        self.target_cells = sum(len(item["minutes"]) for item in self.targets.values())

    def _concurrency(self, event: dict[str, Any], error: bool, slow: bool) -> None:
        """Fold one record into write-conflict, transaction, lock-wait and per-minute state."""
        get = event.get
        conflicts = get("write_conflicts")
        unavailable = get("temporarily_unavailable_errors")
        termination = get("termination_cause")
        conflict_error = _conflict_error_name(event) if (error or get("severity") == "W" or get("error_code") is not None or _message_info(str(get("message") or ""))[3] == "concurrency_conflict") else None
        if not (slow or conflict_error or termination or conflicts or unavailable):
            return
        lock_micros = get("lock_wait_micros")
        flow_micros = get("flow_control_micros")
        minute_key = _minute_key(event)
        minute = self._minute(minute_key)
        c = self.concurrency
        conflict_query = None
        if slow and minute is not None:
            minute["slow"] += 1
            if get("cpu_nanos") is not None: self._accumulate(minute, "slowCpuMs", float(get("cpu_nanos")) / 1e6)
            if get("duration_ms") is not None: self._accumulate(minute, "slowDurationMs", float(get("duration_ms")))
            if get("wait_for_write_concern_duration_millis") is not None: self._accumulate(minute, "writeConcernWaitMs", float(get("wait_for_write_concern_duration_millis")))
        if conflicts:
            n = float(conflicts)
            c["records_with_write_conflicts"] += 1
            c["write_conflicts_total"] += n
            _add_stat(c["write_conflicts_stat"], "writeConflicts", n)
            c["write_conflicts_by_namespace"][str(get("namespace"))] += n
            c["write_conflicts_by_operation"][str(get("operation_name") or get("op_type"))] += n
            if get("app_name"): c["write_conflicts_by_app"][str(get("app_name"))] += n
            ts = get("timestamp")
            if ts and (c["first_conflict"] is None or ts < c["first_conflict"]): c["first_conflict"] = ts
            if ts and (c["last_conflict"] is None or ts > c["last_conflict"]): c["last_conflict"] = ts
            if minute is not None:
                minute["writeConflicts"] += n
                minute["conflictRecords"] += 1
            conflict_query = self._track_conflict_query(event, n)
        if unavailable:
            self._accumulate(c, "temporarily_unavailable_total", float(unavailable))
            if minute is not None: self._accumulate(minute, "temporarilyUnavailable", float(unavailable))
        if get("prepare_read_conflicts"):
            self._accumulate(c, "prepare_read_conflicts_total", float(get("prepare_read_conflicts")))
        if lock_micros:
            self._accumulate(c, "lock_wait_micros_total", float(lock_micros)); c["lock_wait_records"] += 1
            if minute is not None: self._accumulate(minute, "lockWaitMs", float(lock_micros) / 1000)
        if flow_micros:
            self._accumulate(c, "flow_control_micros_total", float(flow_micros)); c["flow_control_records"] += 1
            if minute is not None: self._accumulate(minute, "flowControlMs", float(flow_micros) / 1000)
        if get("queue_time_us"):
            self._accumulate(c, "queue_time_micros_total", float(get("queue_time_us")))
            if minute is not None: self._accumulate(minute, "queueMs", float(get("queue_time_us")) / 1000)
        if conflict_error:
            c["conflict_errors"][conflict_error] += 1
            if minute is not None: minute["conflictErrors"] += 1
        if termination:
            t = self.transactions
            t["records"] += 1
            t["termination_causes"][str(termination)] += 1
            if get("abort_cause"): t["abort_causes"][redact_message(str(get("abort_cause")))[:120]] += 1
            if get("was_prepared"): t["prepared"] += 1
            for name, value in (("duration_ms", get("duration_ms")), ("timeActiveMicros", get("time_active_micros")), ("timeInactiveMicros", get("time_inactive_micros"))):
                _add_stat(t["stats"], name, value)
            ts = get("timestamp")
            if ts and (t["first_seen"] is None or ts < t["first_seen"]): t["first_seen"] = ts
            if ts and (t["last_seen"] is None or ts > t["last_seen"]): t["last_seen"] = ts
            if minute is not None:
                minute["txnCommitted" if str(termination).lower() == "committed" else "txnAborted"] += 1
        if get("write_kind"):
            self.namespace_writes[str(get("namespace"))] += 1
            self._track_target(event, minute_key, conflict_query)

    @staticmethod
    def _limited_set(state: set[str], value: Any, limit: int = 100) -> None:
        if value is not None and len(state) < limit:
            state.add(str(value))

    def _error_state(self, event: dict[str, Any]) -> dict[str, Any] | None:
        key = str(event.get("fingerprint") or "unknown")
        state = self.error_groups.get(key)
        if state is None:
            if len(self.error_groups) >= self.MAX_GROUPS:
                return None
            state = self.error_groups[key] = {
                "fingerprint": key, "count": 0, "severities": self._set(), "components": self._set(), "event_ids": self._set(),
                "message_samples": [], "sample_message": redact_message(str(event.get("message") or "")),
                "sample_log": sample_log(event), "first_seen": None, "last_seen": None,
                "occurrences": collections.defaultdict(collections.Counter), "operation": {},
            }
        state["count"] += 1
        self._limited_set(state["severities"], event.get("severity"))
        self._limited_set(state["components"], event.get("component"))
        self._limited_set(state["event_ids"], event.get("event_id"), 20)
        message = redact_message(str(event.get("message") or ""))
        if message not in state["message_samples"] and len(state["message_samples"]) < 5:
            state["message_samples"].append(message)
        timestamp = event.get("timestamp")
        if timestamp and (state["first_seen"] is None or timestamp < state["first_seen"]): state["first_seen"] = timestamp
        if timestamp and (state["last_seen"] is None or timestamp > state["last_seen"]): state["last_seen"] = timestamp
        compact = _compact_event(event)
        if compact: state["occurrences"][compact[0]][compact[1][:2] + "H" + compact[1][3:5]] += 1
        operation = state["operation"]
        for key, value in (("namespaces", event.get("namespace")), ("operations", event.get("operation_name")), ("query_hashes", event.get("query_hash")), ("error_codes", event.get("error_code")), ("error_code_names", event.get("error_code_name")), ("index_names", event.get("index_name")), ("plan_summaries", event.get("plan_summary")), ("app_names", event.get("app_name"))):
            if value is not None:
                operation.setdefault(key, self._set())
                self._limited_set(operation[key], value)
        full = len(operation.get("query_shapes", ())) >= 5  # no further shape would be kept
        for key, value in (("query_shapes", None if full else event_shape(event)), ("duplicate_key_fields", event.get("duplicate_key_fields"))):
            if value is not None:
                operation.setdefault(key, [])
                if isinstance(value, list):
                    for item in value[:5]:
                        if item not in operation[key] and len(operation[key]) < 5: operation[key].append(item)
                elif value not in operation[key] and len(operation[key]) < 5: operation[key].append(value)
        for key, value in (("duration_ms", event.get("duration_ms")), ("workingMillis", event.get("working_millis")), ("durationMillis", event.get("duration_millis")), ("cpuNanos", event.get("cpu_nanos")), ("keys_examined", event.get("keys_examined")), ("docs_examined", event.get("docs_examined")), ("n_returned", event.get("n_returned"))):
            _add_stat(operation, key, value)
        return state

    def add(self, event: dict[str, Any], error: bool | None = None, slow: bool | None = None) -> None:
        self.parsed_records += 1
        get = event.get
        timestamp = get("timestamp")
        if timestamp:
            if self.first_timestamp is None or timestamp < self.first_timestamp: self.first_timestamp = timestamp
            if self.last_timestamp is None or timestamp > self.last_timestamp: self.last_timestamp = timestamp
        severity = get("severity")
        component = get("component")
        if severity: self.severity[str(severity)] += 1
        if component: self.components[str(component)] += 1
        fp = get("fingerprint")
        if fp:
            self._count_message(str(fp))
        if error is None: error = is_error_event(event)
        if error:
            self.error_events += 1
            self._error_state(event)
        category = category_for(event)
        if category:
            self.categories[category] += 1
            detail = self.category_details.get(category)
            if detail is None:
                detail = self.category_details[category] = {"count": 0, "first_seen": None, "last_seen": None, "components": self._set(), "namespaces": self._set(), "fingerprints": collections.Counter()}
            detail["count"] += 1
            if timestamp:
                if detail["first_seen"] is None or timestamp < detail["first_seen"]: detail["first_seen"] = timestamp
                if detail["last_seen"] is None or timestamp > detail["last_seen"]: detail["last_seen"] = timestamp
            if component is not None and len(detail["components"]) < 100: detail["components"].add(str(component))
            namespace = get("namespace")
            if namespace is not None and len(detail["namespaces"]) < 20: detail["namespaces"].add(str(namespace))
            if fp: detail["fingerprints"][str(fp)] += 1
        duration = get("duration_ms")
        if slow is None: slow = is_slow_operation(event, self.slow_ms)
        if error or slow or category or severity == "W":
            b = _bucket_event(event, self.bucket_minutes)
            if b:
                counts = self.buckets[b]
                if error: counts["errors"] += 1
                if severity == "W": counts["warnings"] += 1
                if slow: counts["slow_operations"] += 1
                if category: counts[category] += 1
                conflicts = get("write_conflicts")
                if conflicts: counts["write_conflicts"] += int(conflicts)
        transition = get("repl_transition")  # 1.12
        if transition:
            self.repl_segment += 1
            if len(self.repl_transitions) < self.MAX_REPL_TRANSITIONS:
                self.repl_transitions.append({"timestamp": timestamp, "old_state": transition[0], "new_state": transition[1]})
            else:
                self.repl_transitions_dropped += 1
        change = connection_change(get("event_id"), get("message") or "")  # 1.11
        if change:
            self._bucket_connection(event, change)
        operation = get("operation_name")
        if operation and len(self.find_events) < 200 and "find" in str(operation).lower():
            self.find_events.append({"timestamp": timestamp, "message": get("message"), "severity": severity, "component": component})
        self._concurrency(event, bool(error), bool(slow))
        if not slow: return
        slow_global = self.slow_global
        slow_global["count"] += 1
        plan = get("plan_summary")
        collscan = "COLLSCAN" in str(plan or "").upper()
        if collscan: slow_global["collscan_count"] += 1
        if get("is_change_stream"): slow_global["change_stream_count"] += 1
        keys, docs, returned, conflicts = get("keys_examined"), get("docs_examined"), get("n_returned"), get("write_conflicts")
        # The statistics of the whole log and of the group take the same values in the same order.
        metrics = [("duration_ms", duration), ("cpuNanos", get("cpu_nanos")), ("keys_examined", keys), ("docs_examined", docs), ("n_returned", returned)]
        storage = _storage_stats(get("storage"))  # 1.9: non-zero storage read/write bytes and time
        if storage: metrics += storage
        if conflicts: metrics.append(("writeConflicts", conflicts))  # non-zero only
        _add_stats(slow_global["stats"], metrics)
        self._bucket_slow_cost(event, storage)  # 1.10
        namespace = get("namespace")
        query_hash = get("query_hash")
        key = (namespace, plan, query_hash)
        state = self.slow_groups.get(key)
        if state is None:
            if len(self.slow_groups) >= self.MAX_GROUPS: return
            state = self.slow_groups[key] = {"key": key, "namespace": namespace, "plan_summary": plan, "query_hash": query_hash, "count": 0, "app_names": self._set(), "stats": {}, "first_seen": None, "last_seen": None,
                                             "sample_query_shape": event_shape(event), "sample_message": _slow_message_after_plan_summary(get("message")), "collscan_count": 0, "sort_stage_count": 0, "ratio_max": 0.0,
                                             "occurrences": collections.defaultdict(list), "write_conflict_records": 0, "targets": collections.Counter(),
                                             "occ_kept": collections.Counter(), "occ_total": 0, "occ_cap": self.MAX_OCCURRENCES_PER_GROUP, "occ_minute_thinning": 0,
                                             "segments": collections.Counter(), "read_preferences": collections.Counter(), "segment_modes": collections.Counter()}
        state["count"] += 1
        segment = self.repl_segment  # 1.12: node state at execution time, resolved in finish()
        tracking = state.get("literal_tracking")  # 1.13: same-value placeholders (?(S))
        if tracking is None or tracking[1]:  # nothing to compare once no position is constant any more
            # A document has at most one leaf more than the line has commas.
            track_literals(state, _event_source(event), OPTION_VALUE_KEYS, SENSITIVE_QUERY_KEYS, event["raw_line"].count(",") >= 256 if "raw_line" in event else True)
        state["segments"][segment] += 1
        mode = get("read_preference")
        if mode:
            state["read_preferences"][mode] += 1
            state["segment_modes"][segment, mode] += 1
        self._limited_set(state["app_names"], get("app_name"))
        lock_wait = get("lock_wait_micros")
        if lock_wait: metrics.append(("lockWaitMicros", lock_wait))  # non-zero only
        _add_stats(state["stats"], metrics)
        if conflicts and conflicts > 0: state["write_conflict_records"] += 1
        target = get("write_target")
        if target: self._count_group_target(state, target["id"])
        if collscan: state["collscan_count"] += 1
        if get("has_sort_stage"): state["sort_stage_count"] += 1
        examined = max(float(keys or 0), float(docs or 0))
        returned = float(returned or 0)
        if returned or examined:
            ratio = examined / max(returned, 1)
            if ratio > state["ratio_max"]: state["ratio_max"] = ratio
        if timestamp:
            if state["first_seen"] is None or timestamp < state["first_seen"]: state["first_seen"] = timestamp
            if state["last_seen"] is None or timestamp > state["last_seen"]: state["last_seen"] = timestamp
        compact = _compact_event(event)
        if compact:
            self._keep_occurrence(state, compact[0], compact[1], event)

    def _keep_occurrence(self, state: dict[str, Any], day: str, clock: str, event: dict[str, Any]) -> None:
        """1.7 time-stratified occurrence sample (replaces "first 2,000 records").

        Every UTC minute may keep at most ``occ_cap`` occurrences. When the group exceeds
        MAX_OCCURRENCES_PER_GROUP the per-minute cap is halved and every minute is trimmed to it, so
        a burst late in the day keeps samples instead of being invisible after an early-day cap.
        When the cap is already 1 and the group spans more minutes than the budget, every other
        retained minute is dropped (uniform thinning)."""
        minute = day + clock[:5]
        kept = state["occ_kept"]
        if kept[minute] >= state["occ_cap"]:
            return
        state["occurrences"][day].append({clock: _occurrence_detail(event)})
        kept[minute] += 1
        state["occ_total"] += 1
        if state["occ_total"] > self.MAX_OCCURRENCES_PER_GROUP:
            self._thin_occurrences(state)

    def _thin_occurrences(self, state: dict[str, Any]) -> None:
        while state["occ_total"] > self.MAX_OCCURRENCES_PER_GROUP:
            kept = state["occ_kept"]
            if state["occ_cap"] > 1:
                state["occ_cap"] = max(1, min(state["occ_cap"] // 2, max(kept.values()) // 2))
                keep_minute = None
            else:
                state["occ_minute_thinning"] += 1
                keep_minute = set(sorted(kept)[::2])
            new_kept, total = collections.Counter(), 0
            for day in list(state["occurrences"]):
                retained = []
                for entry in state["occurrences"][day]:
                    minute = day + next(iter(entry))[:5]
                    if (keep_minute is None or minute in keep_minute) and new_kept[minute] < state["occ_cap"]:
                        new_kept[minute] += 1
                        retained.append(entry)
                if retained:
                    state["occurrences"][day] = retained
                else:
                    del state["occurrences"][day]
                total += len(retained)
            state["occ_kept"], state["occ_total"] = new_kept, total

    def _timeline_output(self) -> dict[str, Any]:
        def clean(counter: collections.Counter) -> dict[str, float]:
            return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in sorted(counter.items()) if v}
        occurrences = {day: [{minute: clean(counter)} for minute, counter in sorted(minutes.items())] for day, minutes in sorted(self.timeline.items())}
        flat = [(day + " " + minute, counter) for day, minutes in self.timeline.items() for minute, counter in minutes.items()]
        def top(metric: str) -> list[dict[str, Any]]:
            ranked = sorted((item for item in flat if item[1].get(metric)), key=lambda item: (-item[1][metric], item[0]))[:10]
            return [{"minute": label, metric: round(counter[metric], 2), "slow": counter.get("slow", 0)} for label, counter in ranked]
        return {"bucket": "minute", "minutes": len(flat), "dropped_records": self.timeline_dropped,
                "peak_minutes": {"slow": top("slow"), "slowCpuMs": top("slowCpuMs"), "writeConflicts": top("writeConflicts"), "lockWaitMs": top("lockWaitMs"), "txnAborted": top("txnAborted")},
                "occurrence_timestamps": occurrences}

    def _concurrency_output(self) -> dict[str, Any]:
        c, t = self.concurrency, self.transactions
        targets = sorted(self.targets.values(), key=lambda item: (-item["count"], -item["write_conflicts"], str(item["namespace"]), item["target_id"]))[:20]
        hot = []
        for state in targets:
            minutes = state["minutes"]
            peak = min(minutes.items(), key=lambda item: (-item[1][0], item[0]), default=(None, [0, 0.0]))  # earliest peak on ties
            occurrences: dict[str, list] = collections.defaultdict(list)
            for label, (count, conflicts) in sorted(minutes.items()):
                day, minute = label.split(" ")
                entry = {"occur": count}
                if conflicts: entry["writeConflicts"] = conflicts
                occurrences[day].append({minute: entry})
            hot.append({"namespace": state["namespace"], "target_id": state["target_id"], "filter_fields": state["filter_fields"], "count": state["count"],
                        "share_of_namespace_writes": round(state["count"] / max(self.namespace_writes[str(state["namespace"])], 1), 4),
                        "write_conflicts": state["write_conflicts"], "records_with_write_conflicts": state["records_with_write_conflicts"],
                        "write_kinds": dict(state["write_kinds"]), "app_names": sorted(state["app_names"]), "query_hashes": sorted(state["query_hashes"]),
                        "plan_summaries": sorted(state["plan_summaries"]), "operation_names": sorted(state["operation_names"]),
                        "max_write_conflicts_per_record": state["max_write_conflicts_per_record"],
                        "duration_ms": {"avg": round(state["duration_total"] / state["count"], 2), "max": state["duration_max"], "total": state["duration_total"]} if state["duration_total"] else None,
                        "cpuNanos": {"avg": round(state["cpu_total"] / state["count"], 2), "max": state["cpu_max"], "total": state["cpu_total"]} if state["cpu_total"] else None,
                        "first_seen": state["first_seen"], "last_seen": state["last_seen"], "peak_minute": peak[0], "max_per_minute": peak[1][0],
                        "count_is_lower_bound": state["seen_after_pruning"], "minutes_partial": state["minutes_partial"],
                        "occurrence_timestamps": dict(occurrences)})
        tx_stats = {name: _render_stat(value) for name, value in t["stats"].items()}
        output = {
            "write_conflicts": {"total": c["write_conflicts_total"], "records_with_write_conflicts": c["records_with_write_conflicts"],
                                "per_record": _render_stat(c["write_conflicts_stat"].get("writeConflicts")),
                                "first_seen": c["first_conflict"], "last_seen": c["last_conflict"],
                                "by_namespace": c["write_conflicts_by_namespace"].most_common(20), "by_operation": c["write_conflicts_by_operation"].most_common(20),
                                "by_app": c["write_conflicts_by_app"].most_common(20)},
            "temporarily_unavailable_errors_total": c["temporarily_unavailable_total"],
            "prepare_read_conflicts_total": c["prepare_read_conflicts_total"],
            "lock_wait": {"micros_total": c["lock_wait_micros_total"], "records": c["lock_wait_records"]},
            "flow_control": {"micros_total": c["flow_control_micros_total"], "records": c["flow_control_records"]},
            "queue_time_micros_total": c["queue_time_micros_total"],
            "conflict_errors": dict(c["conflict_errors"].most_common(20)),
            "transactions": {"records": t["records"], "termination_causes": dict(t["termination_causes"]), "abort_causes": t["abort_causes"].most_common(10),
                             "prepared": t["prepared"], "duration_ms": tx_stats.get("duration_ms"), "timeActiveMicros": tx_stats.get("timeActiveMicros"),
                             "timeInactiveMicros": tx_stats.get("timeInactiveMicros"), "first_seen": t["first_seen"], "last_seen": t["last_seen"]},
            "write_target_tracking": {"logged_write_records": sum(self.namespace_writes.values()), "tracked_targets": len(self.targets),
                                      "pruned_targets": self.target_pruned, "max_tracked_targets": self.MAX_TARGETS,
                                      "scope": "update/delete/findAndModify records present in the log (slow or conflict-bearing); unlogged fast writes are not counted"},
            "hot_write_targets": hot,
        }
        # 1.8: conflict-only blocks. Emitted only when at least one record has writeConflicts > 0; a document
        # or query that is merely written often (high count / parallel writers without conflicts) is not listed.
        conflict_queries, conflict_documents = self._conflict_outputs()
        if conflict_queries:
            output["write_conflict_queries"] = conflict_queries
        if conflict_documents:
            output["write_conflict_documents"] = conflict_documents
        return output

    def _conflict_outputs(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        queries = [q for q in self.conflict_queries.values() if q["records_with_write_conflicts"] > 0 and q["write_conflicts"] > 0]
        queries.sort(key=lambda q: (-q["write_conflicts"], -q["records_with_write_conflicts"], str(q["namespace"]), q["query_key"]))
        shapes = {(str(q["namespace"]), q["query_key"]): q for q in queries}
        query_out = []
        for q in queries[:20]:
            query_out.append({"namespace": q["namespace"], "query_key": q["query_key"], "query_hash": q["query_hash"],
                              "operation_names": sorted(q["operation_names"]), "plan_summaries": sorted(q["plan_summaries"]),
                              "app_names": sorted(q["app_names"]), "write_conflicts": q["write_conflicts"],
                              "records_with_write_conflicts": q["records_with_write_conflicts"],
                              "max_write_conflicts_per_record": q["max_write_conflicts_per_record"],
                              "distinct_conflicting_documents": len(q["targets"]),
                              "distinct_documents_is_lower_bound": q["targets_overflow"],
                              "records_without_document_target": q["records_without_target"],
                              "top_conflicting_documents": [{"target_id": tid, "write_conflicts": n} for tid, n in q["targets"].most_common(5)],
                              "first_seen": q["first_seen"], "last_seen": q["last_seen"], "sample_query_shape": q["sample_query_shape"]})
        if query_out and self.conflict_queries_dropped:
            query_out[-1]["note"] = f"{self.conflict_queries_dropped} conflict records belong to queries beyond the {self.MAX_CONFLICT_QUERIES}-query budget"
        docs = [d for d in self.targets.values() if d["records_with_write_conflicts"] > 0 and d["write_conflicts"] > 0]
        docs.sort(key=lambda d: (-d["write_conflicts"], -d["records_with_write_conflicts"], str(d["namespace"]), d["target_id"]))
        doc_out = []
        for d in docs[:20]:
            per_query = []
            for qkey, (records, conflicts) in sorted(d["conflict_queries"].items(), key=lambda kv: (-kv[1][1], kv[0])):
                ref = shapes.get((str(d["namespace"]), qkey)) or {}
                per_query.append({"query_key": qkey, "query_hash": ref.get("query_hash"), "operation_names": sorted(ref.get("operation_names") or []),
                                  "records_with_write_conflicts": records, "write_conflicts": conflicts,
                                  "sample_query_shape": ref.get("sample_query_shape")})
            doc_out.append({"namespace": d["namespace"], "target_id": d["target_id"], "filter_fields": d["filter_fields"],
                            "write_conflicts": d["write_conflicts"], "records_with_write_conflicts": d["records_with_write_conflicts"],
                            "max_write_conflicts_per_record": d["max_write_conflicts_per_record"],
                            "logged_writes": d["count"], "conflict_record_ratio": round(d["records_with_write_conflicts"] / max(d["count"], 1), 4),
                            "operation_names": sorted(d["operation_names"]), "app_names": sorted(d["app_names"]),
                            "first_conflict": d["first_conflict"], "last_conflict": d["last_conflict"],
                            "count_is_lower_bound": d["seen_after_pruning"], "queries": per_query})
        return query_out, doc_out

    def _operation_details(self, operation: dict[str, Any]) -> dict[str, Any] | None:
        if not operation: return None
        result = {}
        for key, value in operation.items():
            if key in {"namespaces", "operations", "query_hashes", "error_codes", "error_code_names", "index_names", "app_names"}:
                result[key] = sorted(value)
            elif isinstance(value, dict) and "count" in value:
                result[key] = _render_stat(value)
            else:
                result[key] = value
        return result or None

    def _error_output(self, state: dict[str, Any]) -> dict[str, Any]:
        occurrences = {date: [{minute: {"occur": count}} for minute, count in sorted(values.items())] for date, values in sorted(state["occurrences"].items())}
        return {"fingerprint": state["fingerprint"], "count": state["count"], "severities": sorted(state["severities"]), "first_seen": state["first_seen"], "last_seen": state["last_seen"], "components": sorted(state["components"]), "event_ids": sorted(state["event_ids"])[:20], "message_samples": state["message_samples"], "sample_message": state["sample_message"], "sample_log": state["sample_log"], "operation_details": self._operation_details(state["operation"]), "occurrence_timestamps": occurrences}

    def _bucket_slow_cost(self, event: dict[str, Any], storage: list[tuple[str, float]]) -> None:
        """1.10: add one slow operation's CPU and storage cost to its trend bucket and to its query hash there."""
        b = _bucket_event(event, self.bucket_minutes)
        if not b:
            return
        state = self.bucket_slow.get(b)
        if state is None:
            state = self.bucket_slow[b] = {"cpu": 0.0, "read": 0.0, "write": 0.0, "read_us": 0.0, "write_us": 0.0,
                                           "hashes": {}, "capped": 0}
        cost = dict(storage)
        cpu = _number(event.get("cpu_nanos"))
        read, write = cost.get("storageBytesRead", 0.0), cost.get("storageBytesWritten", 0.0)
        state["cpu"] += cpu
        state["read"] += read
        state["write"] += write
        state["read_us"] += cost.get("storageTimeReadingMicros", 0.0)
        state["write_us"] += cost.get("storageTimeWritingMicros", 0.0)
        if not (cpu or read or write):
            return
        key = (event.get("query_hash"), event.get("namespace"))
        item = state["hashes"].get(key)
        if item is None:
            if len(state["hashes"]) >= self.MAX_BUCKET_HASHES:
                state["capped"] += 1
                return
            item = state["hashes"][key] = [0.0, 0.0, 0.0, 0]
        item[0] += cpu
        item[1] += read
        item[2] += write
        item[3] += 1

    def _bucket_connection(self, event: dict[str, Any], change: str) -> None:
        """1.11: count one created/closed connection in its trend bucket and keep the bucket's peak open count."""
        b = _bucket_event(event, self.bucket_minutes)
        if not b:
            return
        self.buckets[b]["connections_created" if change == "created" else "connections_closed"] += 1
        open_now = _open_connections(event)
        if open_now is not None and open_now > self.bucket_open_connections.get(b, -1):
            self.bucket_open_connections[b] = open_now

    def _bucket_slow_output(self, bucket_key: str) -> dict[str, Any]:
        """1.10 trend-bucket fields: slow-operation totals and the top query hashes per metric (non-zero only)."""
        state = self.bucket_slow.get(bucket_key)
        if not state:
            return {}
        out: dict[str, Any] = {}
        for field, name in (("cpu", "slow_cpu_nanos_total"), ("read", "slow_storage_bytes_read_total"),
                            ("write", "slow_storage_bytes_written_total"),
                            ("read_us", "slow_storage_time_reading_micros_total"),
                            ("write_us", "slow_storage_time_writing_micros_total")):
            if state[field]:
                out[name] = round(state[field])
        for name, index, value_name in TREND_HASH_METRICS:
            ranked = sorted(((key, item) for key, item in state["hashes"].items() if item[index] > 0),
                            key=lambda kv: (-kv[1][index], str(kv[0][0]), str(kv[0][1])))[:TREND_TOP_QUERY_HASHES]
            if ranked:
                out[name] = [{"query_hash": key[0], "namespace": key[1], value_name: round(item[index]),
                              "count": item[3]} for key, item in ranked]
        if state["capped"]:
            out["top_query_hashes_capped_ops"] = state["capped"]
        return out

    def _segment_states(self) -> list[tuple[str, str]]:
        """1.12: (state, source) of every segment between replica-set state transitions."""
        states: list[tuple[str, str]] = []
        transitions = self.repl_transitions
        for segment in range(self.repl_segment + 1):
            if segment == 0 and transitions:
                old = transitions[0]["old_state"]
                states.append((old, "log_transition") if old and old != "UNKNOWN" else ("UNKNOWN", "unknown"))
            elif segment and segment - 1 < len(transitions):
                states.append((transitions[segment - 1]["new_state"], "log_transition"))
            elif self.segment_writes[segment]:
                states.append(("PRIMARY", "inferred_client_writes"))
            elif self.segment_secondary_reads[segment]:
                states.append(("SECONDARY", "inferred_secondary_reads"))
            else:
                states.append(("UNKNOWN", "unknown"))
        return states

    def _replication_output(self, states: list[tuple[str, str]]) -> dict[str, Any]:
        return {"transitions": self.repl_transitions, "transitions_dropped": self.repl_transitions_dropped,
                "state_at_start": states[0][0], "state_at_end": states[-1][0],
                "state_sources": sorted({source for _, source in states})}

    def _count_segment_modes(self) -> None:
        for state in self.slow_groups.values():
            client = not str(state["namespace"] or "").startswith(("admin.", "config.", "local."))
            for (segment, mode), count in state["segment_modes"].items():
                if mode == "write":
                    if client: self.segment_writes[segment] += count
                elif mode in {"secondary", "secondaryPreferred", "nearest"}:
                    self.segment_secondary_reads[segment] += count

    def finish(self) -> dict[str, Any]:
        self._count_segment_modes()
        segment_states = self._segment_states()
        mark_group_literals(self.slow_groups.values())  # 1.13: "?" -> "?(S)" where the literal never changed
        errors = [self._error_output(state) for state in self.error_groups.values()]
        errors.sort(key=lambda item: (-item["count"], item["fingerprint"]))
        repeated = [item for item in errors if item["count"] >= 2]
        slow_output = []
        for state in sorted(self.slow_groups.values(), key=lambda item: (-item["count"], str(item["namespace"]), str(item["plan_summary"])))[:50]:
            stats = {name: _render_stat(value) for name, value in state["stats"].items()}
            hoisted, occurrences = _slow_group_occurrences(state)
            item = {"namespace": state["namespace"], "plan_summary": state["plan_summary"], "query_hash": state["query_hash"], "app_names": sorted(state["app_names"]), "count": state["count"], "duration_ms": stats.get("duration_ms"), "cpuNanos": stats.get("cpuNanos"), "keys_examined": stats.get("keys_examined"), "docs_examined": stats.get("docs_examined"), "n_returned": stats.get("n_returned"), "collscan_count": state["collscan_count"], "sort_stage_count": state["sort_stage_count"], "examined_returned_ratio_max": round(state["ratio_max"], 2), "first_seen": state["first_seen"], "last_seen": state["last_seen"], "sample_query_shape": state["sample_query_shape"], "sample_message": state["sample_message"], **hoisted, "occurrence_timestamps": occurrences}
            recorded = sum(len(items) for items in state["occurrences"].values())
            if recorded < state["count"]:
                # 1.6: make the per-group occurrence cap explicit; use the top-level `timeline` for the full time series.
                item["occurrences_recorded"] = recorded
                item["occurrences_truncated"] = True
                # 1.7: the retained occurrences are a time-stratified sample, not the first N records.
                item["occurrence_sampling"] = {"method": "time_stratified", "per_minute_cap": state["occ_cap"],
                                               "minute_thinning_rounds": state["occ_minute_thinning"]}
            if stats.get("writeConflicts"):
                item["writeConflicts"] = stats["writeConflicts"]
                item["write_conflict_records"] = state["write_conflict_records"]
            if stats.get("lockWaitMicros"):
                item["lockWaitMicros"] = stats["lockWaitMicros"]
            for _, name in STORAGE_STAT_FIELDS:  # 1.9: present only when a record of the group read/wrote
                if stats.get(name):
                    item[name] = stats[name]
            # 1.12: read preference mode counts and the node state each operation ran in.
            item["read_preferences"] = dict(state["read_preferences"].most_common())
            node_states, sources = collections.Counter(), set()
            for segment, count in state["segments"].items():
                node_state, source = segment_states[segment] if segment < len(segment_states) else ("UNKNOWN", "unknown")
                node_states[node_state] += count
                sources.add(source)
            item["node_states"] = dict(node_states.most_common())
            item["node_state_sources"] = sorted(sources)
            if state["targets"]:
                item["distinct_write_targets"] = len(state["targets"])
                item["top_write_targets"] = [{"target_id": tid, "count": count} for tid, count in state["targets"].most_common(3)]
            slow_output.append(item)
        by_category = {}
        for category, detail in self.category_details.items():
            by_category[category] = {"count": detail["count"], "first_seen": detail["first_seen"], "last_seen": detail["last_seen"], "components": sorted(detail["components"]), "namespaces": sorted(detail["namespaces"])[:20], "fingerprints": detail["fingerprints"].most_common(10)}
        concurrency = self._concurrency_output()
        candidates = [{"category": category, **data} for category, data in by_category.items()] + [{"category": "repeated_error", **item} for item in repeated]
        hot_candidates = []
        for target in concurrency["hot_write_targets"]:
            if target["count"] >= 50 and (target["share_of_namespace_writes"] >= 0.2 or target["write_conflicts"] > 0 or target["max_per_minute"] >= 100):
                hot_candidates.append({"category": "hot_write_target", "count": target["count"], "first_seen": target["first_seen"], "last_seen": target["last_seen"],
                                   "namespaces": [target["namespace"]], "target_id": target["target_id"], "filter_fields": target["filter_fields"],
                                   "write_conflicts": target["write_conflicts"], "max_per_minute": target["max_per_minute"], "peak_minute": target["peak_minute"],
                                   "share_of_namespace_writes": target["share_of_namespace_writes"]})
        # 1.7: contention candidates first (hot documents, then conflicts): downstream consumers cap this list.
        conflict = [c for c in candidates if c["category"] == "concurrency_conflict"]
        candidates = hot_candidates + conflict + [c for c in candidates if c["category"] != "concurrency_conflict"]
        global_stats = {"count": self.slow_global["count"], "collscan_count": self.slow_global["collscan_count"], "change_stream_count": self.slow_global["change_stream_count"]}
        for name, value in self.slow_global["stats"].items():
            global_stats[name] = _render_stat(value)  # 1.9: total and count are part of every statistic
        return {"summary": {"severity_counts": dict(self.severity), "component_counts": dict(self.components), "category_counts": dict(self.categories), "top_message_fingerprints": [{"fingerprint": key, "count": count} for key, count in self.messages.most_common(20)], "repeated_error_groups": len(repeated), "repeated_error_events": sum(item["count"] for item in repeated)}, "error_scan": {"total_error_events": self.error_events, "unique_error_groups": len(errors), "repeated_error_groups": len(repeated), "groups": errors}, "repeated_errors": repeated, "slow": {"operations": slow_output, "global_stats": global_stats}, "slow_operations": slow_output, "concurrency": concurrency, "replication": self._replication_output(segment_states), "timeline": self._timeline_output(), "issue_candidates": candidates, "trends": [{"bucket_start": key, **dict(sorted(value.items())), **self._bucket_slow_output(key), **({"connections_open_max": self.bucket_open_connections[key]} if key in self.bucket_open_connections else {})} for key, value in sorted(self.buckets.items())]}


def summarize(stream: Iterable[dict[str, Any]], slow_ms: float, bucket_minutes: int) -> dict[str, Any]:
    """Compatibility wrapper for callers that already provide an iterable."""
    analyzer = StreamingSummary(slow_ms, bucket_minutes)
    for event in stream: analyzer.add(event)
    return analyzer.finish()


def _without_occurrence_details(value: Any) -> Any:
    if isinstance(value, dict): return {key: _without_occurrence_details(child) for key, child in value.items() if key != "occurrence_timestamps"}
    if isinstance(value, list): return [_without_occurrence_details(child) for child in value]
    return value


# 1.8: top-level sections are written in this order (server version, drivers, then contention); the remaining
# sections follow alphabetically and every nested object keeps sorted keys.
TOP_LEVEL_ORDER = ("schema_version", "metadata", "mongodbServer", "driverCompatibility", "concurrency")


def _ordered_keys(value: dict[str, Any], top_level: bool) -> list[Any]:
    try:
        keys = sorted(value)
    except TypeError:
        keys = sorted(value, key=str)
    if not top_level:
        return keys
    first = [key for key in TOP_LEVEL_ORDER if key in value]
    return first + [key for key in keys if key not in TOP_LEVEL_ORDER]


def _formatted_extraction_json(payload: dict[str, Any]) -> str:
    def _json_default(value: Any) -> Any:
        if isinstance(value, set): return sorted(value)
        raise TypeError(f"unsupported JSON value: {type(value).__name__}")
    compact: list[str] = []
    nonce = hashlib.sha1(str(time.perf_counter_ns()).encode()).hexdigest()[:12]
    seen: dict[int, str] = {}  # slow.operations and slow_operations (and repeated errors) are the same objects
    def replace(value: Any, top_level: bool = False) -> Any:
        if isinstance(value, dict):
            result = {}
            for key in _ordered_keys(value, top_level):
                child = value[key]
                if key in {"occurrence_timestamps", "sample_query_shape"}:
                    if id(child) not in seen:
                        seen[id(child)] = f"__COMPACT_JSON_{nonce}_{len(compact)}__"
                        compact.append(json.dumps(child, separators=(",", ":"), sort_keys=True, default=_json_default))
                    result[key] = seen[id(child)]
                else: result[key] = replace(child)
            return result
        if isinstance(value, list): return [replace(child) for child in value]
        return value
    rendered = json.dumps(replace(payload, top_level=True), indent=2, default=_json_default)
    # One pass over the document (was one full-document str.replace per compact block: ~4 s on 40 MB).
    return re.sub(f'"__COMPACT_JSON_{nonce}_([0-9]+)__"', lambda match: compact[int(match.group(1))], rendered)


_READ_LINES = read_lines  # extract_mongodb_logs.py replaces read_lines; parallel_extract must notice


def main() -> int:
    # Records are acyclic, so reference counting frees them; the cyclic collector would only re-scan the
    # retained summary state over and over.
    collecting = gc.isenabled()
    gc.disable()
    try:
        return _main()
    finally:
        if collecting: gc.enable()


def _main() -> int:
    total_started = time.perf_counter()
    args = parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    input_names = {p: (args.input_name or "stdin") if str(p) == "-" else p.name for p in args.inputs}
    missing = [str(p) for p in args.inputs if str(p) != "-" and not p.exists()]
    if missing:
        print("Missing input: " + ", ".join(missing), file=sys.stderr); return 2
    print(f"JSON reader: {JSON_BACKEND} (parser {VERSION})", file=sys.stderr)
    analyzer = StreamingSummary(args.slow_ms, args.bucket_minutes)
    from driver_compatibility import DriverCompatibilityAccumulator, server_info
    from parallel_extract import consume_input
    driver = DriverCompatibilityAccumulator()
    quality = {"input_files": len(args.inputs), "lines_seen": 0, "parsed_records": 0, "skipped_records": 0, "skip_reasons": collections.Counter(), "notes": []}
    for path in args.inputs:
        step_started = time.perf_counter()
        source_name = input_names[path]
        consume_input(path, source_name, args.slow_ms, analyzer, driver, quality,
                      None if read_lines is _READ_LINES else read_lines)
        print(f"Loading log {source_name}: {time.perf_counter() - step_started:.3f}s", file=sys.stderr)
    parsed_quality = dict(quality); parsed_quality["skip_reasons"] = dict(quality["skip_reasons"]); parsed_quality["skipped_ratio"] = round(quality["skipped_records"] / max(quality["lines_seen"], 1), 4)
    if not quality["parsed_records"]: parsed_quality["notes"].append("No supported records were parsed")
    if parsed_quality["skipped_ratio"] > 0.2: parsed_quality["notes"].append("More than 20% of lines were skipped; conclusions have limited confidence")
    step_started = time.perf_counter(); driver_compatibility = driver.finish(); print(f"Analyzing driver compatibility: {time.perf_counter() - step_started:.3f}s", file=sys.stderr)
    step_started = time.perf_counter()
    ftdc_events = [{"timestamp": analyzer.first_timestamp}] if analyzer.first_timestamp else []
    if analyzer.last_timestamp and analyzer.last_timestamp != analyzer.first_timestamp: ftdc_events.append({"timestamp": analyzer.last_timestamp})
    ftdc_events.extend(analyzer.find_events)
    ftdc = analyze_ftdc(args.ftdc, ftdc_events, args.ftdc_window_minutes, args.debug_ftdc_json)
    print(f"Loading FTDC: {time.perf_counter() - step_started:.3f}s", file=sys.stderr)
    step_started = time.perf_counter(); extracted = analyzer.finish(); print(f"Summarizing records: {time.perf_counter() - step_started:.3f}s", file=sys.stderr)
    extracted["ftdc"] = ftdc
    payload = {"schema_version": VERSION, "metadata": {"parser_version": VERSION, "slow_threshold_ms": args.slow_ms, "bucket_minutes": args.bucket_minutes, "time_range": {"first": analyzer.first_timestamp, "last": analyzer.last_timestamp}, "input_files": [input_names[p] for p in args.inputs]}, "mongodbServer": server_info(driver), "driverCompatibility": driver_compatibility, "quality": parsed_quality, **extracted}
    # 1.13: gzip by default (extractionOccurence.json.gz / extractionshort.json.gz); --no-compress keeps plain JSON.
    from extraction_output import compression_enabled, output_paths, write_text as write_extraction
    occurrence_path, short_path = output_paths(args.output, compression_enabled(getattr(args, "no_compress", False)))
    write_extraction(occurrence_path, _formatted_extraction_json(payload)); write_extraction(short_path, _formatted_extraction_json(_without_occurrence_details(payload)))
    handoff = ["# MongoDB Log Extraction Handoff", "", f"Records parsed: {quality['parsed_records']}", f"Records skipped: {quality['skipped_records']}", f"MongoDB server version: {driver.mongodb_full_version or driver.mongodb_version or 'unknown'}", f"Driver log records: {driver_compatibility['count']}", f"Incompatible driver groups: {driver_compatibility['incompatible_count']}", f"Time range: {analyzer.first_timestamp} to {analyzer.last_timestamp}", "", "Use extractionOccurence.json for full diagnostics with occurrence details. Use extractionshort.json for the compact handoff without occurrence arrays. Do not inspect the raw log directly."]
    (args.output / "handoff.md").write_text("\n".join(handoff) + "\n", encoding="utf-8")
    print(f"Writing output: {time.perf_counter() - step_started:.3f}s", file=sys.stderr); print(f"Total extraction: {time.perf_counter() - total_started:.3f}s", file=sys.stderr)
    print(str(occurrence_path)); print(str(short_path)); return 0


def consume(lines: Iterable[str], source_name: str, slow_ms: float, analyzer: StreamingSummary, driver: Any, quality: dict[str, Any]) -> None:
    """Fold ``lines`` into the run state, one record at a time (raw events are never kept)."""
    for line in lines:
        quality["lines_seen"] += 1
        event, reason, error, slow = parse_record(line, slow_ms)
        if event:
            event["source_file"] = source_name
            quality["parsed_records"] += 1
            analyzer.add(event, error, slow)
            if needs_driver_scan(event, bool(driver.mongodb_version)):
                driver.add(event)
        else:
            quality["skipped_records"] += 1; quality["skip_reasons"][reason or "unknown"] += 1


if __name__ == "__main__": raise SystemExit(main())
