"""Query targeting, storage and CPU metrics of slow-query findings (human readable).

Every slow-query finding shows the same three metrics, built from the extraction's slow-operation
group(s) of its query hash:

- Query targeting: documents (and index keys) examined per returned document, from the group averages,
  plus the group's maximum examined/returned ratio.
- Storage: since parser 1.9 the group carries exact ``storageBytesRead`` / ``storageTimeReadingMicros`` /
  ``storageBytesWritten`` / ``storageTimeWritingMicros`` statistics over every record (``total`` and ``count``),
  used as is. Older extracts only have ``storage.data.bytesRead`` / ``timeReadingMicros`` of the retained
  occurrences: a time-stratified sample, so storage figures are per sampled operation and the day total is an
  estimate (average per sampled operation x count).
- CPU: ``cpuNanos`` total / average / max, pretty-printed (``1h 02m 03s``, ``850 ms``).
- Read preference: the ``$readPreference`` modes of the group's operations and the replica-set state of the
  node when they ran (PRIMARY / SECONDARY ...), since parser 1.12 (``read_preferences``, ``node_states``).
  Older extracts only have the mode of the sample query shape.

Metrics of several groups (one hash with several plans, or one hash on several nodes) can be combined.
"""
from __future__ import annotations

LABELS = ("Query targeting", "Storage", "CPU", "Read preference")
_MODE_TEXT = {"not_sent": "not sent (primary default)", "write": "write (primary only)", "other": "other mode"}
_SOURCE_TEXT = {"log_transition": "replica-set state transitions in the log",
                "inferred_client_writes": "inferred: client writes executed on this node",
                "inferred_secondary_reads": "inferred: only secondary-mode reads, no client write",
                "unknown": "no state transition in the log"}


def _counts(value) -> dict:
    return {str(k): int(v) for k, v in value.items() if _num(v)} if isinstance(value, dict) else {}


def _sample_mode(op: dict):
    shape = op.get("sample_query_shape")
    pref = shape.get("$readPreference") if isinstance(shape, dict) else None
    mode = pref.get("mode") if isinstance(pref, dict) else None
    return mode if isinstance(mode, str) and mode != "?" else None


def _num(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _stat(op: dict, name: str, field: str):
    value = op.get(name)
    return _num(value.get(field)) if isinstance(value, dict) else None


# --------------------------------------------------------------------------- pretty printing
def human_duration_ns(ns) -> str:
    """Nanoseconds -> '850 ns', '12 µs', '4.2 ms', '850 ms', '4.2 s', '3m 05s', '1h 02m 03s', '2d 04h 10m'."""
    ns = _num(ns)
    if ns is None:
        return "n/a"
    ns = max(ns, 0.0)
    if ns < 1e3:
        return f"{ns:.0f} ns"
    if ns < 1e6:
        v = ns / 1e3
        return f"{v:.1f} µs" if v < 10 else f"{v:.0f} µs"
    if ns < 1e9:
        v = ns / 1e6
        return f"{v:.1f} ms" if v < 10 else f"{v:.0f} ms"
    seconds = ns / 1e9
    if seconds < 59.95:
        return f"{seconds:.1f} s"
    total = int(round(seconds))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours:02d}h {minutes:02d}m"
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s"


def human_bytes(value) -> str:
    value = _num(value)
    if value is None:
        return "n/a"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            if unit == "B":
                return f"{value:.0f} B"
            return f"{value:.1f} {unit}" if value < 10 else f"{value:.0f} {unit}"
        value /= 1024
    return "n/a"  # pragma: no cover


def _ratio(value) -> str:
    if not value:
        return "0"
    return f"{value:,.1f}" if value < 10 else f"{value:,.0f}"


# --------------------------------------------------------------------------- extraction
# Exact group-level storage statistics written by parser >= 1.9 (metric key -> extraction field).
EXACT_STORAGE = {"bytes_read_total": "storageBytesRead", "time_reading_us_total": "storageTimeReadingMicros",
                 "bytes_written_total": "storageBytesWritten", "time_writing_us_total": "storageTimeWritingMicros"}


def _storage_samples(op: dict):
    """(bytesRead, timeReadingMicros) per retained occurrence; a group-level storage applies to all."""
    hoisted = op.get("storage") if isinstance(op.get("storage"), dict) else None
    occurrences = op.get("occurrence_timestamps")
    if not isinstance(occurrences, dict):
        return
    for entries in occurrences.values():
        for entry in entries if isinstance(entries, list) else []:
            for detail in (entry.values() if isinstance(entry, dict) else []):
                if not isinstance(detail, dict):
                    continue
                storage = detail.get("storage") if isinstance(detail.get("storage"), dict) else hoisted
                data = (storage or {}).get("data") if isinstance((storage or {}).get("data"), dict) else (storage or {})
                yield _num(data.get("bytesRead")) or 0.0, _num(data.get("timeReadingMicros")) or 0.0


def from_group(op: dict) -> dict:
    """Raw metrics of one slow-operation group of the extraction."""
    count = op.get("count") if isinstance(op.get("count"), int) and not isinstance(op.get("count"), bool) \
        else (_num(op.get("count")) or 0)
    samples = list(_storage_samples(op))
    reads = [b for b, _ in samples if b > 0]
    metrics = {
        "count": count,
        "docs_examined_avg": _stat(op, "docs_examined", "avg"),
        "keys_examined_avg": _stat(op, "keys_examined", "avg"),
        "n_returned_avg": _stat(op, "n_returned", "avg"),
        "examined_returned_ratio_max": _num(op.get("examined_returned_ratio_max")),
        "cpu_ns_total": _stat(op, "cpuNanos", "total"),
        "cpu_ns_avg": _stat(op, "cpuNanos", "avg"),
        "cpu_ns_max": _stat(op, "cpuNanos", "max"),
        "storage_sampled_ops": len(samples),
        "storage_ops_with_reads": len(reads),
        "bytes_read_sampled": sum(reads),
        "bytes_read_max": max(reads) if reads else None,
        "time_reading_us_sampled": sum(t for _, t in samples),
    }
    if metrics["cpu_ns_total"] is None and metrics["cpu_ns_avg"] is not None:
        metrics["cpu_ns_total"] = metrics["cpu_ns_avg"] * count
    if "read_preferences" in op or "node_states" in op:  # parser >= 1.12
        metrics["read_preferences"] = _counts(op.get("read_preferences"))
        metrics["node_states"] = _counts(op.get("node_states"))
        metrics["node_state_sources"] = sorted(str(s) for s in op.get("node_state_sources") or [])
    elif _sample_mode(op):
        metrics["read_preference_sample"] = _sample_mode(op)
    exact = {key: _stat(op, name, "total") for key, name in EXACT_STORAGE.items()}
    if any(value is not None for value in exact.values()):  # parser >= 1.9: every record, not a sample
        metrics.update({"storage_exact": True, **{key: value or 0.0 for key, value in exact.items()},
                        "storage_read_ops": int(_stat(op, "storageBytesRead", "count") or 0),
                        "storage_write_ops": int(_stat(op, "storageBytesWritten", "count") or 0)})
        if _stat(op, "storageBytesRead", "max") is not None:
            metrics["bytes_read_max"] = _stat(op, "storageBytesRead", "max")
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in metrics.items()}


def combine(items: list[dict]) -> dict:
    """Metrics of several groups of one query: sums, maxima and count-weighted averages."""
    items = [m for m in items if isinstance(m, dict)]
    if len(items) == 1:
        return dict(items[0])
    out: dict = {"count": sum(_num(m.get("count")) or 0 for m in items)}
    for key in ("docs_examined_avg", "keys_examined_avg", "n_returned_avg", "cpu_ns_avg"):
        pairs = [(_num(m.get(key)), _num(m.get("count")) or 0) for m in items if _num(m.get(key)) is not None]
        weight = sum(w for _, w in pairs)
        out[key] = round(sum(v * w for v, w in pairs) / weight, 2) if pairs and weight else (
            pairs[0][0] if pairs else None)
    for key in ("examined_returned_ratio_max", "cpu_ns_max", "bytes_read_max"):
        values = [_num(m.get(key)) for m in items if _num(m.get(key)) is not None]
        out[key] = max(values) if values else None
    totals = [_num(m.get("cpu_ns_total")) for m in items if _num(m.get("cpu_ns_total")) is not None]
    out["cpu_ns_total"] = sum(totals) if totals else None
    for key in ("storage_sampled_ops", "storage_ops_with_reads", "bytes_read_sampled", "time_reading_us_sampled"):
        out[key] = sum(_num(m.get(key)) or 0 for m in items)
    for key in ("read_preferences", "node_states"):
        if any(key in m for m in items):
            merged: dict = {}
            for m in items:
                for k, v in (m.get(key) or {}).items():
                    merged[k] = merged.get(k, 0) + int(v)
            out[key] = merged
    if any("node_state_sources" in m for m in items):
        out["node_state_sources"] = sorted({s for m in items for s in m.get("node_state_sources") or []})
    samples = sorted({m["read_preference_sample"] for m in items if m.get("read_preference_sample")})
    if samples:
        out["read_preference_sample"] = ", ".join(samples)
    if all(m.get("storage_exact") for m in items):  # mixed parser versions fall back to the sampled figures
        out["storage_exact"] = True
        for key in (*EXACT_STORAGE, "storage_read_ops", "storage_write_ops"):
            out[key] = sum(_num(m.get(key)) or 0 for m in items)
    return out


# --------------------------------------------------------------------------- display
def query_targeting_text(m: dict) -> str:
    docs, keys, ret = m.get("docs_examined_avg"), m.get("keys_examined_avg"), m.get("n_returned_avg")
    ratio_max = m.get("examined_returned_ratio_max")
    tail = f", max ratio {_ratio(ratio_max)}" if ratio_max else ""
    if docs is None and keys is None:
        return "Query targeting: not reported"
    if ret:
        head = (f"{_ratio(docs / ret)} docs examined per returned doc" if docs is not None
                else f"{_ratio(keys / ret)} keys examined per returned doc")
        extra = [f"keys {_ratio(keys / ret)}/returned"] if docs is not None and keys is not None else []
        if ratio_max:
            extra.append(f"max ratio {_ratio(ratio_max)}")
        return f"Query targeting: {head}" + (f" ({', '.join(extra)})" if extra else "")
    examined = " / ".join(x for x in (f"{docs:,.0f} docs" if docs is not None else "",
                                       f"{keys:,.0f} keys" if keys is not None else "") if x)
    returned = "0 returned" if ret == 0 else "no nReturned (write or command)"
    return f"Query targeting: avg {examined} examined per op, {returned}{tail}"


def _exact_storage_text(m: dict) -> str:
    count = _num(m.get("count")) or 0
    read_ops, write_ops = int(m.get("storage_read_ops") or 0), int(m.get("storage_write_ops") or 0)
    read, written = _num(m.get("bytes_read_total")) or 0.0, _num(m.get("bytes_written_total")) or 0.0
    if not read and not written:
        return f"Storage: no disk reads in {count:,.0f} ops (data served from cache)"
    parts = []
    if read:
        reading = (_num(m.get("time_reading_us_total")) or 0.0) / count if count else 0.0
        parts.append(f"avg {human_bytes(read / count if count else read)} read/op, max {human_bytes(m.get('bytes_read_max'))}, "
                     f"{human_bytes(read)} total ({read_ops / count if count else 0:.0%} of {count:,.0f} ops read from disk"
                     + (f", avg {human_duration_ns(reading * 1000)} reading" if reading else "") + ")")
    else:
        parts.append(f"no disk reads in {count:,.0f} ops")
    if written:
        writing = _num(m.get("time_writing_us_total")) or 0.0
        parts.append(f"{human_bytes(written)} written by {write_ops:,} op{'' if write_ops == 1 else 's'}"
                     + (f" ({human_duration_ns(writing * 1000)} writing)" if writing else ""))
    return "Storage: " + ", ".join(parts)


def storage_text(m: dict) -> str:
    if m.get("storage_exact"):
        return _exact_storage_text(m)
    sampled = int(m.get("storage_sampled_ops") or 0)
    with_reads = int(m.get("storage_ops_with_reads") or 0)
    if not sampled:
        return "Storage: not available (no sampled occurrences)"
    if not with_reads:
        return f"Storage: no disk reads in {sampled:,} sampled ops (data served from cache)"
    per_op = (m.get("bytes_read_sampled") or 0) / sampled
    estimate = per_op * (m.get("count") or 0)
    reading = (m.get("time_reading_us_sampled") or 0) / sampled
    text = (f"Storage: avg {human_bytes(per_op)} read/op, max {human_bytes(m.get('bytes_read_max'))}, "
            f"~{human_bytes(estimate)} est. total ({with_reads / sampled:.0%} of {sampled:,} sampled ops read from disk")
    if reading:
        text += f", avg {human_duration_ns(reading * 1000)} reading"
    return text + ")"


def cpu_text(m: dict) -> str:
    if m.get("cpu_ns_total") is None and m.get("cpu_ns_avg") is None:
        return "CPU: not reported (no cpuNanos in the log)"
    parts = [f"{human_duration_ns(m.get('cpu_ns_total'))} total"] if m.get("cpu_ns_total") is not None else []
    if m.get("cpu_ns_avg") is not None:
        parts.append(f"avg {human_duration_ns(m['cpu_ns_avg'])}")
    if m.get("cpu_ns_max") is not None:
        parts.append(f"max {human_duration_ns(m['cpu_ns_max'])}")
    return "CPU: " + ", ".join(parts)


def _ranked(counts: dict, names: dict | None = None) -> str:
    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return ", ".join(f"{(names or {}).get(k, k)} {v:,}" for k, v in items)


def read_preference_text(m: dict) -> str:
    """'Read preference: secondaryPreferred 1,200, not sent (primary default) 30 — ran on SECONDARY 1,100, PRIMARY 130
    (replica-set state transitions in the log)' (no ';' or '|': safe in a table cell and the metric parsers)."""
    if "read_preferences" not in m and "node_states" not in m:
        sample = m.get("read_preference_sample")
        head = (f"{sample} in the sample query shape" if sample
                else "no $readPreference in the sample query shape (primary default for reads)")
        return f"Read preference: {head} — node state not extracted (parser < 1.12: re-extract the day)"
    modes = m.get("read_preferences") or {}
    states = {k: v for k, v in (m.get("node_states") or {}).items() if k != "UNKNOWN"}
    unknown = (m.get("node_states") or {}).get("UNKNOWN", 0)
    head = _ranked(modes, _MODE_TEXT) if modes else "not reported for this operation type"
    if states:
        tail = "ran on " + _ranked(states) + (f", unknown {unknown:,}" if unknown else "")
        sources = [s for s in m.get("node_state_sources") or [] if s != "unknown"]
        if sources:
            tail += " (" + ", ".join(_SOURCE_TEXT.get(s, s) for s in sources) + ")"
    else:
        tail = ("node state unknown: no replica-set state transition or client write in the log of this day "
                "(check the node role in Atlas)")
    return f"Read preference: {head} — {tail}"


def texts(m: dict) -> dict:
    return {"Query targeting": query_targeting_text(m), "Storage": storage_text(m), "CPU": cpu_text(m),
            "Read preference": read_preference_text(m)}


def display(m: dict) -> str:
    """'Query targeting: ...; Storage: ...; CPU: ...' (no pipes or line breaks: safe in a table cell)."""
    return "; ".join(texts(m).values())
