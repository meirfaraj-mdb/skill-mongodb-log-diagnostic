#!/usr/bin/env python3
"""Read a log on several CPU cores with the same result as reading it line by line.

The input is cut at newlines into chunks. Worker processes run the normal ``parse_record`` and
``StreamingSummary.add`` on each chunk; the main process merges the chunk summaries **in log order**. What
depends on the order of single records (float sums, bounded tables that prune, the occurrence sample) is not
computed by the workers but logged, and replayed by the main process with the original methods.

A chunk that cannot be merged with an identical result (non-integer metrics, a worker error, a killed worker)
is simply read again by the main process with the serial code, so the output never depends on the number of
workers. Settings:

``MONGODB_LOG_DIAG_EXTRACT_WORKERS``      auto (default: usable CPUs, at most 8) or a number; 1 = serial
``MONGODB_LOG_DIAG_EXTRACT_CHUNK_BYTES``  chunk size, default 16 MiB; inputs of one chunk stay serial
"""
from __future__ import annotations

import collections
import gc
import gzip
import io
import math
import multiprocessing
import os
import sys
import threading
import time
from array import array
from concurrent.futures import ProcessPoolExecutor
from functools import reduce
from operator import add as _plus
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import extract_mongodb_log as xm
import query_shape_constants as qsc
from driver_compatibility import DriverCompatibilityAccumulator

CHUNK_BYTES = 16 * 1024 * 1024
MAX_AUTO_WORKERS = 8  # bounds memory (about 2 chunks per worker are in flight)
READ_BYTES = 1024 * 1024
EXACT = 2.0 ** 53  # sums of integers below this are exact, so they do not depend on the order


# --------------------------------------------------------------------------- worker side

class OrderedSet(dict):
    """Set that remembers insertion order, so "first N distinct values" can be continued by the merge."""

    __slots__ = ()

    def add(self, value: Any) -> None:
        self[value] = None


TARGET_FIELDS = ("write_target", "namespace", "write_conflicts", "timestamp", "write_kind", "app_name", "query_hash",
                 "plan_summary", "operation_name", "op_type", "duration_ms", "cpu_nanos")
SUMMED_FIELDS = ("duration_ms", "working_millis", "cpu_nanos", "keys_examined", "docs_examined", "n_returned",
                 "write_conflicts", "lock_wait_micros", "time_active_micros", "time_inactive_micros")


class ChunkSummary(xm.StreamingSummary):
    """Summary of one chunk: no global limits, order-dependent steps logged instead of applied."""

    MAX_GROUPS = MAX_MESSAGES = MAX_BUCKET_HASHES = math.inf
    MAX_REPL_TRANSITIONS = MAX_CONFLICT_QUERIES = MAX_CONFLICT_QUERY_TARGETS = math.inf
    _set = OrderedSet

    def __init__(self, slow_ms: float, bucket_minutes: int, occurrence_caps: dict[tuple, int] | None = None) -> None:
        super().__init__(slow_ms, bucket_minutes)
        self.exact = True
        self.occurrence_caps = occurrence_caps or {}
        self.message_log: list[str] = []
        self.minutes: dict[tuple[str, str], list] = {}  # key -> [records, Counter]
        self.target_log: list[tuple] = []
        self.detail_names: dict[tuple, tuple] = {}

    def add(self, event: dict[str, Any], error: bool | None = None, slow: bool | None = None) -> None:
        if error or slow or "write_conflicts" in event:  # everything that reaches a statistic
            for name in SUMMED_FIELDS:
                value = event.get(name)
                if value is None or (value.__class__ is int and value >= 0): continue
                try:
                    value = float(value)
                except ValueError:
                    continue  # not a number: no statistic
                if value < 0 or not value.is_integer(): self.exact = False
            if event.get("storage"):
                for _, number in xm._storage_stats(event["storage"]):
                    if number < 0 or not number.is_integer(): self.exact = False
        super().add(event, error, slow)

    @staticmethod
    def _accumulate(store: dict[str, Any], name: str, value: float) -> None:
        log = store.get(name)
        if log.__class__ is array: log.append(value)
        else: store[name] = array("d", (value,))

    def _count_message(self, fp: str) -> None:
        self.messages[fp] += 1
        self.message_log.append(fp)

    @staticmethod
    def _count_group_target(state: dict[str, Any], target_id: str) -> None:
        state.setdefault("target_log", []).append(target_id)

    def _minute(self, key: tuple[str, str] | None, records: int = 1) -> collections.Counter | None:
        if key is None:
            return None
        slot = self.minutes.get(key)
        if slot is None: slot = self.minutes[key] = [0, collections.Counter()]
        slot[0] += records
        return slot[1]

    def _track_target(self, event: dict[str, Any], minute: tuple[str, str] | None, conflict_query: str | None = None) -> None:
        if event.get("write_target"):
            self.target_log.append((tuple(map(event.get, TARGET_FIELDS)), minute, conflict_query))

    def _keep_occurrence(self, state: dict[str, Any], day: str, clock: str, event: dict[str, Any]) -> None:
        # The run-wide cap per minute only ever shrinks, so this group never needs more than the first
        # MAX_OCCURRENCES_PER_GROUP of a minute, nor more than the cap already reached before this chunk started.
        minutes = state["occ_kept"]
        minute = day + clock[:5]
        if minutes[minute] >= self.occurrence_caps.get(state["key"], self.MAX_OCCURRENCES_PER_GROUP):
            return
        minutes[minute] += 1
        # Packed: most occurrences of a busy group are thinned out again, only the reported ones are unpacked.
        detail = xm._occurrence_detail(event)
        names = tuple(detail)
        names = self.detail_names.setdefault(names, names)  # one shared tuple: pickled once per chunk
        log = state.get("occurrence_log")
        if log is None: log = state["occurrence_log"] = ([], [], [], [])
        log[0].append(day); log[1].append(clock); log[2].append(names); log[3].append(tuple(detail.values()))


def largest_total(summary: Any) -> float:
    """Largest statistic total of a summary; infinity when one of them is not a whole number."""
    tables = [summary.slow_global["stats"], summary.transactions["stats"], summary.concurrency["write_conflicts_stat"]]
    tables += [state["operation"] for state in summary.error_groups.values()]
    tables += [state["stats"] for state in summary.slow_groups.values()]
    totals = [item["total"] for table in tables for item in table.values() if item.__class__ is dict]
    return max(totals, default=0.0) if all(total.is_integer() for total in totals) else math.inf


def new_quality() -> dict[str, Any]:
    return {"lines_seen": 0, "parsed_records": 0, "skipped_records": 0, "skip_reasons": collections.Counter()}


def chunk_lines(chunk: bytes | list[str]) -> Iterable[str]:
    """Lines of a chunk, decoded exactly like ``read_lines`` does (replacement characters, universal newlines)."""
    if isinstance(chunk, list):
        return chunk
    return io.TextIOWrapper(io.BytesIO(chunk), encoding="utf-8", errors="replace")


def summarize_chunk(chunk: bytes | list[str], source_name: str, slow_ms: float, bucket_minutes: int,
                    occurrence_caps: dict[tuple, int] | None = None) -> dict[str, Any] | None:
    """Plain-data summary of one chunk, or None when it has to be read serially."""
    summary, driver, quality = ChunkSummary(slow_ms, bucket_minutes, occurrence_caps), DriverCompatibilityAccumulator(), new_quality()
    try:
        xm.consume(chunk_lines(chunk), source_name, slow_ms, summary, driver, quality)
    except Exception:  # the serial pass raises it again, at the right record
        return None
    magnitude = largest_total(summary)
    if not summary.exact or not magnitude < EXACT:
        return None
    result = dict(vars(summary))
    result["driver"], result["quality"], result["magnitude"] = vars(driver), quality, magnitude
    return result


START_METHOD = "fork" if sys.platform.startswith("linux") else "spawn"
# Literal hashes of one run must be comparable across workers. Forked workers share the interpreter's hash seed.
HASH_KEY = None if START_METHOD == "fork" else os.urandom(16)
if HASH_KEY: qsc.use_keyed_hash(HASH_KEY)


def _init_worker(hash_key: bytes | None, parent: int) -> None:
    if hash_key: qsc.use_keyed_hash(hash_key)
    gc.disable()

    def watch() -> None:  # a killed extractor (stage timeout) must not leave workers behind
        while os.getppid() == parent:
            time.sleep(1)
        os._exit(1)
    threading.Thread(target=watch, daemon=True).start()


# --------------------------------------------------------------------------- merge (main process)

def _merge_time(state: dict[str, Any], later: dict[str, Any], first: str = "first_seen", last: str = "last_seen") -> None:
    if later[first] and (state[first] is None or later[first] < state[first]): state[first] = later[first]
    if later[last] and (state[last] is None or later[last] > state[last]): state[last] = later[last]


def _merge_counter(counter: collections.Counter, later: dict[Any, Any]) -> None:
    for key, count in later.items():
        counter[key] += count


def _merge_set(values: set, later: Iterable[Any], limit: int) -> None:
    for value in later:
        if len(values) >= limit: return
        values.add(value)


def _merge_list(values: list, later: list, limit: int) -> None:
    for value in later:
        if len(values) >= limit: return
        if value not in values: values.append(value)


def _merge_stats(stats: dict[str, Any], later: dict[str, Any]) -> None:
    for name, new in later.items():
        item = stats.get(name)
        if item is None:
            stats[name] = new
            continue
        item["count"] += new["count"]
        item["total"] += new["total"]
        if new["min"] < item["min"]: item["min"] = new["min"]
        if new["max"] > item["max"]: item["max"] = new["max"]
        if len(item["values"]) < 2048: item["values"].extend(new["values"][:2048 - len(item["values"])])


def _replay_sums(store: dict[str, Any], later: dict[str, Any]) -> None:
    """Continue ``store``'s sums: logged floats one by one, as the serial pass adds them; counts at once."""
    for name, value in later.items():
        store[name] = reduce(_plus, value, store[name]) if value.__class__ is array else store[name] + value


def _merge_errors(summary: Any, groups: dict[str, dict[str, Any]]) -> None:
    for key, new in groups.items():
        state = summary.error_groups.get(key)
        if state is None:
            if len(summary.error_groups) >= summary.MAX_GROUPS: continue
            for name in ("severities", "components", "event_ids"): new[name] = set(new[name])
            new["operation"] = {name: set(value) if value.__class__ is OrderedSet else value for name, value in new["operation"].items()}
            summary.error_groups[key] = new
            continue
        state["count"] += new["count"]
        _merge_time(state, new)
        for name, limit in (("severities", 100), ("components", 100), ("event_ids", 20)):
            _merge_set(state[name], new[name], limit)
        _merge_list(state["message_samples"], new["message_samples"], 5)
        for day, minutes in new["occurrences"].items(): _merge_counter(state["occurrences"][day], minutes)
        operation = state["operation"]
        for name, value in new["operation"].items():
            if value.__class__ is OrderedSet: _merge_set(operation.setdefault(name, set()), value, 100)
            elif value.__class__ is list: _merge_list(operation.setdefault(name, []), value, 5)
            else: _merge_stats(operation, {name: value})


def _merge_categories(summary: Any, details: dict[str, dict[str, Any]]) -> None:
    for category, new in details.items():
        state = summary.category_details.get(category)
        if state is None:
            summary.category_details[category] = {**new, "components": set(new["components"]), "namespaces": set(new["namespaces"])}
            continue
        state["count"] += new["count"]
        _merge_time(state, new)
        _merge_set(state["components"], new["components"], 100)
        _merge_set(state["namespaces"], new["namespaces"], 20)
        _merge_counter(state["fingerprints"], new["fingerprints"])


def _merge_conflict_queries(summary: Any, queries: dict[tuple[str, str], dict[str, Any]]) -> None:
    names = ("operation_names", "plan_summaries", "app_names")
    for key, new in queries.items():
        state = summary.conflict_queries.get(key)
        if state is None:
            if len(summary.conflict_queries) >= summary.MAX_CONFLICT_QUERIES:
                summary.conflict_queries_dropped += new["records_with_write_conflicts"]
                continue
            state = summary.conflict_queries[key] = {**new, **{name: set() for name in names}, "targets": collections.Counter()}
        else:
            state["write_conflicts"] += new["write_conflicts"]
            state["records_with_write_conflicts"] += new["records_with_write_conflicts"]
            state["max_write_conflicts_per_record"] = max(state["max_write_conflicts_per_record"], new["max_write_conflicts_per_record"])
            state["records_without_target"] += new["records_without_target"]
            if state["sample_query_shape"] is None: state["sample_query_shape"] = new["sample_query_shape"]
            _merge_time(state, new)
        for name in names: _merge_set(state[name], new[name], 10)
        targets = state["targets"]
        for target, conflicts in new["targets"].items():
            if target in targets or len(targets) < summary.MAX_CONFLICT_QUERY_TARGETS: targets[target] += conflicts
            else: state["targets_overflow"] = True


def _replay_occurrences(summary: Any, state: dict[str, Any], log: tuple) -> None:
    """``StreamingSummary._keep_occurrence`` for occurrences parsed by a worker."""
    kept, cap, by_day, limit = state["occ_kept"], state["occ_cap"], state["occurrences"], summary.MAX_OCCURRENCES_PER_GROUP
    for day, clock, names, values in zip(*log):
        minute = day + clock[:5]
        if kept[minute] >= cap: continue
        by_day[day].append({clock: (names, values)})
        kept[minute] += 1
        state["occ_total"] += 1
        if state["occ_total"] > limit:
            summary._thin_occurrences(state)
            kept, cap = state["occ_kept"], state["occ_cap"]


def _merge_slow_groups(summary: Any, groups: dict[tuple, dict[str, Any]], first_segment: int) -> None:
    for key, new in groups.items():
        state = summary.slow_groups.get(key)
        occurrences, targets = new.pop("occurrence_log", ()), new.pop("target_log", ())
        segments, modes = new["segments"], new["segment_modes"]
        if state is None:
            if len(summary.slow_groups) >= summary.MAX_GROUPS: continue
            literals = None  # part of ``new``
            state = summary.slow_groups[key] = {**new, "app_names": set(new["app_names"]), "occ_cap": summary.MAX_OCCURRENCES_PER_GROUP, "occ_kept": collections.Counter(),
                                                "segments": collections.Counter(), "segment_modes": collections.Counter()}
        else:
            literals = new.get("literal_tracking")
            for name in ("count", "collscan_count", "sort_stage_count", "write_conflict_records"): state[name] += new[name]
            state["ratio_max"] = max(state["ratio_max"], new["ratio_max"])
            _merge_time(state, new)
            _merge_set(state["app_names"], new["app_names"], 100)
            _merge_stats(state["stats"], new["stats"])
            _merge_counter(state["read_preferences"], new["read_preferences"])
        if literals is not None: qsc.merge_literals(state, literals)
        for segment, count in segments.items(): state["segments"][first_segment + segment] += count
        for (segment, mode), count in modes.items(): state["segment_modes"][first_segment + segment, mode] += count
        for target in targets: summary._count_group_target(state, target)
        if occurrences: _replay_occurrences(summary, state, occurrences)


def _merge_bucket_cost(summary: Any, buckets: dict[str, dict[str, Any]]) -> None:
    for key, new in buckets.items():
        state = summary.bucket_slow.setdefault(key, {"cpu": 0.0, "read": 0.0, "write": 0.0, "read_us": 0.0, "write_us": 0.0,
                                                     "hashes": {}, "capped": 0})
        for name in ("cpu", "read", "write", "read_us", "write_us"): state[name] += new[name]
        hashes = state["hashes"]
        for query, cost in new["hashes"].items():
            item = hashes.get(query)
            if item is not None:
                for index, value in enumerate(cost): item[index] += value
            elif len(hashes) < summary.MAX_BUCKET_HASHES: hashes[query] = cost
            else: state["capped"] += cost[3]


def _merge_concurrency(summary: Any, new: dict[str, Any]) -> None:
    state = summary.concurrency
    _merge_time(state, new, "first_conflict", "last_conflict")
    _merge_stats(state["write_conflicts_stat"], new["write_conflicts_stat"])
    for name in ("conflict_errors", "write_conflicts_by_namespace", "write_conflicts_by_operation", "write_conflicts_by_app"):
        _merge_counter(state[name], new[name])
    _replay_sums(state, {name: value for name, value in new.items() if value.__class__ in (int, float, array)})


def _merge_transactions(summary: Any, new: dict[str, Any]) -> None:
    state = summary.transactions
    for name in ("records", "prepared"): state[name] += new[name]
    for name in ("termination_causes", "abort_causes"): _merge_counter(state[name], new[name])
    _merge_stats(state["stats"], new["stats"])
    _merge_time(state, new)


def _merge_driver(driver: Any, new: dict[str, Any]) -> None:
    if not driver.mongodb_version and new["mongodb_version"]:
        for name in ("mongodb_version", "mongodb_full_version", "mongodb_version_source"): setattr(driver, name, new[name])
    for name in ("excluded_internal", "observed_application", "driver_log_count"): setattr(driver, name, getattr(driver, name) + new[name])
    for key, item in new["observations"].items():
        state = driver.observations.get(key)
        if state is None:
            driver.observations[key] = item
            continue
        state["occurrences"] += item["occurrences"]
        for name in ("ips", "application_names", "platforms", "source_files", "raw_names"): state[name] |= item[name]
        _merge_time(state, item)


def merge_chunk(summary: Any, driver: Any, quality: dict[str, Any], new: dict[str, Any]) -> None:
    """Fold a chunk summary into the run state exactly as if ``add`` had seen its records one by one."""
    for name in ("lines_seen", "parsed_records", "skipped_records"): quality[name] += new["quality"][name]
    _merge_counter(quality["skip_reasons"], new["quality"]["skip_reasons"])
    _merge_driver(driver, new["driver"])

    summary.parsed_records += new["parsed_records"]
    summary.error_events += new["error_events"]
    if new["first_timestamp"]:
        if summary.first_timestamp is None or new["first_timestamp"] < summary.first_timestamp: summary.first_timestamp = new["first_timestamp"]
        if summary.last_timestamp is None or new["last_timestamp"] > summary.last_timestamp: summary.last_timestamp = new["last_timestamp"]
    _merge_counter(summary.severity, new["severity"])
    _merge_counter(summary.components, new["components"])
    _merge_counter(summary.categories, new["categories"])
    if len(summary.messages) + len(new["messages"]) <= summary.MAX_MESSAGES:
        _merge_counter(summary.messages, new["messages"])  # no pruning possible inside this chunk
    else:
        for fp in new["message_log"]: summary._count_message(fp)
    _merge_categories(summary, new["category_details"])
    for key, counts in new["buckets"].items(): _merge_counter(summary.buckets[key], counts)
    for key, count in new["bucket_open_connections"].items():
        if count > summary.bucket_open_connections.get(key, -1): summary.bucket_open_connections[key] = count
    summary.find_events.extend(new["find_events"][:200 - len(summary.find_events)])
    _merge_errors(summary, new["error_groups"])

    for key, (records, sums) in new["minutes"].items():
        minute = summary._minute(key, records)
        if minute is not None: _replay_sums(minute, sums)
    _merge_concurrency(summary, new["concurrency"])
    _merge_transactions(summary, new["transactions"])
    _merge_conflict_queries(summary, new["conflict_queries"])
    _merge_counter(summary.namespace_writes, new["namespace_writes"])
    for values, minute, conflict_query in new["target_log"]:
        summary._track_target(dict(zip(TARGET_FIELDS, values)), minute, conflict_query)

    slow, new_slow = summary.slow_global, new["slow_global"]
    for name in ("count", "collscan_count", "change_stream_count"): slow[name] += new_slow[name]
    _merge_stats(slow["stats"], new_slow["stats"])
    _merge_bucket_cost(summary, new["bucket_slow"])
    _merge_slow_groups(summary, new["slow_groups"], summary.repl_segment)
    summary.repl_segment += new["repl_segment"]
    room = summary.MAX_REPL_TRANSITIONS - len(summary.repl_transitions)
    summary.repl_transitions.extend(new["repl_transitions"][:room])
    summary.repl_transitions_dropped += max(0, len(new["repl_transitions"]) - room)


# --------------------------------------------------------------------------- driver loop

def worker_count() -> int:
    setting = os.environ.get("MONGODB_LOG_DIAG_EXTRACT_WORKERS", "auto").strip().lower() or "auto"
    if setting != "auto":
        return max(1, int(setting))
    try:
        cpus = len(os.sched_getaffinity(0))
    except AttributeError:  # macOS, Windows
        cpus = os.cpu_count() or 1
    try:  # container CPU quota (cgroup v2)
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max": cpus = min(cpus, math.ceil(int(quota) / int(period)))
    except (OSError, ValueError):
        pass
    return max(1, min(cpus, MAX_AUTO_WORKERS))


def _byte_chunks(path: Path, size: int) -> Iterator[bytes]:
    """The decompressed input in pieces of about ``size`` bytes, each ending at a line feed (except the last)."""
    if str(path) == "-": handle = sys.stdin.buffer
    else: handle = (gzip.open if path.name.lower().endswith(".gz") else open)(path, "rb")
    try:
        pending: list[bytes] = []
        held = 0
        while block := handle.read(READ_BYTES):
            cut = block.rfind(b"\n") + 1 if held + len(block) >= size else 0
            if cut:
                pending.append(block[:cut])
                yield b"".join(pending)
                pending, held = [block[cut:]], len(block) - cut
            else:
                pending.append(block); held += len(block)
        if held: yield b"".join(pending)
    finally:
        if handle is not sys.stdin.buffer: handle.close()


def _line_chunks(lines: Iterable[str], size: int) -> Iterator[list[str]]:
    chunk, held = [], 0
    for line in lines:
        chunk.append(line); held += len(line)
        if held >= size:
            yield chunk
            chunk, held = [], 0
    if chunk: yield chunk


def consume_input(path: Path, source_name: str, slow_ms: float, summary: Any, driver: Any, quality: dict[str, Any],
                  read_lines: Callable[[Path], Iterable[str]] | None = None) -> None:
    """Fold one input file (or stdin, ``-``) into the run state, in parallel when it is worth it.

    ``read_lines`` is a caller-supplied line source (extract_mongodb_logs.py); None reads ``path`` directly."""
    workers = worker_count()
    size = int(os.environ.get("MONGODB_LOG_DIAG_EXTRACT_CHUNK_BYTES") or CHUNK_BYTES)
    if workers == 1:
        xm.consume((read_lines or xm.read_lines)(path), source_name, slow_ms, summary, driver, quality)
        return
    chunks = iter(_byte_chunks(path, size) if read_lines is None else _line_chunks(read_lines(path), size))

    def serial(chunk: bytes | list[str]) -> None:
        xm.consume(chunk_lines(chunk), source_name, slow_ms, summary, driver, quality)

    first, second = next(chunks, None), next(chunks, None)
    if second is None:
        if first is not None: serial(first)
        return
    try:
        # fork keeps start-up cheap; the extractor has no other thread at this point.
        context = multiprocessing.get_context(START_METHOD)
        pool = ProcessPoolExecutor(workers, mp_context=context, initializer=_init_worker, initargs=(HASH_KEY, os.getpid()))
    except (ImportError, NotImplementedError, OSError) as exc:  # e.g. AWS Lambda: no shared-memory semaphores
        print(f"Parallel extraction unavailable ({exc}); reading serially", file=sys.stderr)
        for chunk in (first, second): serial(chunk)
        for chunk in chunks: serial(chunk)
        return

    replayed = total = 0
    magnitude = largest_total(summary)  # earlier input files
    waiting: collections.deque = collections.deque()

    def submit(chunk: bytes | list[str]) -> None:
        try:
            caps = {key: state["occ_cap"] for key, state in summary.slow_groups.items()
                    if state["occ_cap"] < summary.MAX_OCCURRENCES_PER_GROUP}
            future = pool.submit(summarize_chunk, chunk, source_name, slow_ms, summary.bucket_minutes, caps)
        except RuntimeError:  # pool broken by a killed worker
            future = None
        waiting.append((chunk, future))

    def merge_oldest() -> None:
        nonlocal replayed, total, magnitude
        chunk, future = waiting.popleft()
        total += 1
        try:
            result = future.result() if future is not None else None
        except Exception:  # killed worker (memory) or unpicklable result: the chunk itself is still here
            result = None
        if result is None or magnitude + result["magnitude"] >= EXACT:
            replayed += 1
            serial(chunk)
            magnitude = largest_total(summary)  # infinite after a fractional metric: the rest stays serial
        else:
            magnitude += result["magnitude"]
            merge_chunk(summary, driver, quality, result)

    try:
        submit(first); submit(second)
        del first, second
        for chunk in chunks:
            submit(chunk)
            while len(waiting) > 2 * workers: merge_oldest()
        while waiting: merge_oldest()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    print(f"Parallel extraction: {workers} workers, {total} chunks, {replayed} read serially", file=sys.stderr)
