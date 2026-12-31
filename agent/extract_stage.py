"""Extract all raw MongoDB logs for each node/day in one extractor invocation.

Node groups, not individual files, are assigned to Cloud Run task shards.
Outputs retain the canonical extracts/mongodb layout used by reporting.
"""
from __future__ import annotations

import gzip
import json
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import sys
import tempfile
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

from . import freshness
from .common import EXTRACT_FILES, WORK_DIR, Layout, logger
from .skills import diagnostic_skill_dir

CONTENT_TYPES = {".json": "application/json", ".md": "text/markdown; charset=utf-8"}
PART = re.compile(r"^(.*)\.part-(\d+)(?:\.gz)?$")
MANIFEST = "source-files.json"


def validate_skill_bundle(skill_dir: Path | None = None) -> Path:
    """Check that required skill files exist and have not been overwritten."""
    skill_dir = skill_dir or diagnostic_skill_dir()
    expected = {"scripts/extract_mongodb_log.py": "#!/usr/bin/env python3",
                "scripts/ftdc_decoder.py": "#!/usr/bin/env python3", "SKILL.md": "---"}
    for rel, first in expected.items():
        path = skill_dir / rel
        if not path.is_file():
            raise FileNotFoundError(f"Skill file missing: {path}")
        with path.open(encoding="utf-8") as fh:
            head = fh.readline().strip()
        if head != first:
            raise RuntimeError(f"Skill bundle corrupted: {rel} starts with {head!r}")
    for rel in ("scripts/driver_compatibility.py", "references/analysis-prompt.md",
                "references/extracted-signal-reference.md"):
        if not (skill_dir / rel).is_file():
            raise FileNotFoundError(f"Skill file missing: {skill_dir / rel}")
    return skill_dir


def _natural(value):
    return tuple((1, int(piece)) if piece.isdigit() else (0, piece.lower())
                 for piece in re.split(r"(\d+)", value))


def _allowed(name):
    lower = name.lower()
    return "audit" not in lower and (
        lower.endswith((".gz", ".log", ".txt")) or lower in ("mongodb", "mongod", "mongos")
        or PART.fullmatch(name) is not None)


def discover_logs(store, layout: Layout, log_date: str) -> list[dict]:
    day = layout.day(log_date) + "/"
    found = []
    for key in store.list_keys(day):
        if not key.startswith(day):
            continue
        parts = key[len(day):].split("/")
        if len(parts) == 3 and parts[1] == "mongodb" and _allowed(parts[2]):
            found.append({"host": parts[0], "host_dir": parts[0],
                          "log_name": "mongodb", "key": key})
    return sorted(found, key=lambda e: _natural(e["key"]))


def group_logs(logs):
    groups = {}
    for item in logs:
        keys = item.get("source_keys") or [item["key"]]
        for key in keys:
            if "audit" in Path(key).name.lower():
                continue
            host = item["host_dir"]
            group = groups.setdefault(host, {"host": item.get("host", host),
                                            "host_dir": host, "log_name": "mongodb",
                                            "source_keys": []})
            if key not in group["source_keys"]:
                group["source_keys"].append(key)
    for group in groups.values():
        group["source_keys"].sort(key=_natural)
        group["key"] = group["source_keys"][0]  # Legacy manifest consumers.
    return [groups[key] for key in sorted(groups, key=_natural)]


def _streams(keys):
    """Group byte-split pieces; do not insert newlines inside a split sequence."""
    sequences = {}
    names = {Path(key).name for key in keys}
    for key in keys:
        name = Path(key).name
        match = PART.fullmatch(name)
        base = match.group(1) if match else name
        token = (str(Path(key).parent), base, bool(match))
        sequences.setdefault(token, []).append((int(match.group(2)) if match else 0, key))
    result = []
    for (_, base, split), pieces in sequences.items():
        pieces.sort()
        if split:
            numbers = [n for n, _ in pieces]
            if numbers != list(range(1, len(pieces) + 1)):
                raise ValueError(f"Split sequence {base}: missing or duplicate numbered part")
            if base in names or base + ".gz" in names:
                raise ValueError(f"Split sequence {base}: original and parts both supplied; remove one copy")
        result.append((base, [key for _, key in pieces]))
    return [pieces for _, pieces in sorted(result, key=lambda pair: _natural(pair[0]))]


BLOCK = 1024 * 1024


class DamagedLog(RuntimeError):
    """A stored log that is truncated or not a valid gzip file."""

    def __init__(self, key: str, error):
        super().__init__(f"damaged log {key.rsplit('/', 3)[-3]}/{Path(key).name} ({error if isinstance(error, str) else f'{type(error).__name__}: {error}'})")
        self.key = key


def _open_source(store, key, work):
    """Yield a binary reader over one source object's *decompressed* bytes.

Uses ``store.open_read(key)`` when the store offers it (no local copy);
otherwise downloads to ``source.tmp`` (one source on disk at a time)."""
    opener = getattr(store, "open_read", None)
    gz = key.lower().endswith(".gz")
    raw = None
    if callable(opener):
        try:
            raw = opener(key)
        except (AttributeError, NotImplementedError):
            raw = None  # wrapped store without streaming support
    if raw is not None:
        try:
            yield gzip.GzipFile(fileobj=raw, mode="rb") if gz else raw
        finally:
            raw.close()
        return
    local = work / "source.tmp"
    store.download(key, local)
    try:
        with (gzip.open if gz else open)(local, "rb") as incoming:
            yield incoming
    finally:
        local.unlink(missing_ok=True)


def iter_input_blocks(store, keys, work):
    """Decompressed input as byte blocks; preserve records cut by byte splitting.

Independent files are separated by a newline if needed; pieces of one split
sequence are concatenated with nothing inserted. Memory stays bounded."""
    last = b""
    for sequence in _streams(keys):
        if last and last != b"\n":
            yield b"\n"
            last = b"\n"
        for key in sequence:
            for incoming in _open_source(store, key, work):
                while True:
                    try:
                        block = incoming.read(BLOCK)
                    except (EOFError, gzip.BadGzipFile, zlib.error) as error:
                        raise DamagedLog(key, error) from error
                    if not block:
                        break
                    last = block[-1:]
                    yield block


def assemble_input(store, keys, work):
    """File fallback: write all input to one gzip (level 1: it is read once, locally)."""
    target = work / "node-input.gz"
    with gzip.open(target, "wb", compresslevel=1) as combined:
        for block in iter_input_blocks(store, keys, work):
            combined.write(block)
    return target


def _stream_enabled() -> bool:
    return os.environ.get("MONGODB_LOG_DIAG_EXTRACT_STREAM", "1").strip().lower() not in {"0", "false", "no", "off"}


READ_AHEAD_BLOCKS = 32  # decompressed MiB buffered per node while the extractor is busy


def read_ahead(blocks, size: int = READ_AHEAD_BLOCKS):
    """Same blocks, produced by a thread: storage latency overlaps with parsing instead of adding to it."""
    buffer: queue.Queue = queue.Queue(maxsize=size)
    stop = threading.Event()
    end = object()

    def put(item) -> bool:
        while not stop.is_set():
            try:
                buffer.put(item, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def produce():
        try:
            for block in blocks:
                if not put((block, None)):
                    return
            put((end, None))
        except BaseException as error:  # raised again by the consumer
            put((end, error))
        finally:
            close = getattr(blocks, "close", None)
            if callable(close):
                close()  # releases the open source in the thread that uses it

    thread = threading.Thread(target=produce, name="extract-read-ahead", daemon=True)
    thread.start()
    try:
        while True:
            block, error = buffer.get()
            if error is not None:
                raise error
            if block is end:
                return
            yield block
    finally:
        stop.set()
        thread.join(timeout=30)


def _run_streaming(cmd, cwd, blocks, timeout_s, work, env=None):
    """Run the extractor reading stdin; feed it blocks; enforce the timeout. Returns (rc, stderr)."""
    err_path = work / "extractor.stderr"
    with open(err_path, "wb") as err, open(os.devnull, "wb") as out:
        proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=out, stderr=err, env=env)
        expired = threading.Event()

        def _expire():
            expired.set()
            proc.kill()
        timer = threading.Timer(timeout_s, _expire)
        timer.daemon = True
        timer.start()
        try:
            try:
                for block in blocks:
                    proc.stdin.write(block)
            except BrokenPipeError:
                pass  # extractor exited early; its return code and stderr explain why
            finally:
                try:
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
            rc = proc.wait()
        except BaseException:
            proc.kill(); proc.wait()
            raise
        finally:
            timer.cancel()
    if expired.is_set():
        raise subprocess.TimeoutExpired(cmd, timeout_s)
    return rc, err_path.read_text(encoding="utf-8", errors="replace")


def extract_one(store, layout: Layout, log_date: str, entry: dict, slow_ms: float,
                skill_dir: Path, skip_existing: bool = True,
                timeout_s: int = 3 * 3600, workers: int | None = None) -> dict:
    entry = group_logs([entry])[0]
    host_dir, log_name = entry["host_dir"], entry["log_name"]
    keys = entry["source_keys"]
    targets = {n: layout.extract(log_date, host_dir, log_name, n) for n in EXTRACT_FILES}
    manifest_key = layout.extract(log_date, host_dir, log_name, MANIFEST)
    # parser_version: an extract written by an older extractor (e.g. pre-1.4 "$db: ?" shapes) is redone.
    expected = {"version": 1, "parser_version": extractor_version(skill_dir), "source_keys": keys}
    ids = freshness.log_ids(store, keys)  # empty for logs without a receipt
    for key in keys:
        if freshness.is_damaged(store, key):  # known from an earlier attempt: not read again
            raise DamagedLog(key, "not downloaded again yet")
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="extract-", dir=WORK_DIR))
    try:
        # An extract is complete in either form: compressed (<name>.gz, default) or plain.
        if skip_existing and all(store.exists(key) or store.exists(key + ".gz") for key in targets.values()) \
                and store.exists(manifest_key):
            try:
                saved = work / MANIFEST
                store.download(manifest_key, saved)
                stored = json.loads(saved.read_text(encoding="utf-8"))
                stored_ids = stored.pop("source_ids", None)
                if stored == expected and freshness.logs_changed(stored_ids, ids):
                    logger.info("Extract of %s is out of date: its log was downloaded again", host_dir)
                elif stored == expected:
                    logger.info("Skipping completed node extraction for %s (%s files)", host_dir, len(keys))
                    return {**entry, "status": "skipped_existing", "extract": targets}
            except (OSError, ValueError, AttributeError):
                logger.warning("Unreadable source manifest for %s; re-extracting", host_dir)
        validate_skill_bundle(skill_dir)
        out_dir = work / "out"
        # Lower priority: the web worker of Agent Engine must still answer its health checks and keep-alives.
        nice = [shutil.which("nice"), "-n", "5"] if shutil.which("nice") else []
        cmd = [*nice, sys.executable, str(skill_dir / "scripts" / "extract_mongodb_log.py"),
               "--output", str(out_dir), "--slow-ms", str(slow_ms)]
        logger.info("Running one extractor for %s/%s (%s source files)", host_dir, log_name, len(keys))
        from .common import extract_compression_enabled
        if not extract_compression_enabled():
            cmd.append("--no-compress")  # plain .json extracts (MONGODB_LOG_DIAG_EXTRACT_COMPRESS=false)
        env = None if workers is None else {**os.environ, "MONGODB_LOG_DIAG_EXTRACT_WORKERS": str(workers)}
        if _stream_enabled():
            # Decompressed bytes go straight to the extractor: no node-input.gz re-compression.
            # --input-name keeps the recorded input file name identical to the file path below.
            with closing(read_ahead(iter_input_blocks(store, keys, work))) as blocks:
                rc, stderr = _run_streaming(cmd + ["--input-name", "node-input.gz", "-"], str(skill_dir),
                                            blocks, timeout_s, work, env)
        else:
            local_log = assemble_input(store, keys, work)
            proc = subprocess.run(cmd + [str(local_log)], cwd=str(skill_dir), capture_output=True,
                                  text=True, timeout=timeout_s, env=env)
            rc, stderr = proc.returncode, proc.stderr
        if rc != 0:
            raise RuntimeError(f"Extractor failed rc={rc}: {stderr[-2000:]}")
        timings = stderr
        # Make the speed-up visible: parser version, JSON reader, input mode and the extractor's own timings.
        logger.info("Extractor %s for %s/%s: parser=%s input=%s %s", "finished", host_dir, log_name,
                    extractor_version(skill_dir), "stream" if _stream_enabled() else "file(gzip-1)",
                    " | ".join(line.strip() for line in timings.splitlines()
                               if line.strip().startswith(("JSON reader", "Parallel extraction", "Loading log", "Writing output", "Total extraction"))))
        for name in targets:
            if (out_dir / (name + ".gz")).is_file():
                targets[name] += ".gz"  # compressed extract (default since parser 1.13)
            elif not (out_dir / name).is_file():
                raise RuntimeError(f"Extractor did not produce {name}")
        uploaded = {}
        metadata = {"host": entry.get("host", host_dir), "log-name": log_name,
                    "log-date": log_date, "source-file-count": str(len(keys)), "slow-ms": slow_ms}
        for name, key in targets.items():
            path = out_dir / key.rsplit("/", 1)[-1]
            uploaded[name] = store.upload(path, key, CONTENT_TYPES.get(path.suffix, "application/gzip"), metadata)
        saved = work / MANIFEST
        saved.write_text(json.dumps({**expected, **({"source_ids": ids} if ids else {})}, indent=2), encoding="utf-8")
        store.upload(saved, manifest_key, "application/json", metadata)
        return {**entry, "status": "extracted", "extract": targets, "uploaded": uploaded}
    finally:
        shutil.rmtree(work, ignore_errors=True)


_VERSION_RE = re.compile(r'^VERSION\s*=\s*["\']([^"\']+)["\']', re.M)


def extractor_version(skill_dir: Path) -> str | None:
    """The bundled extractor's VERSION constant (read from source; the script is not imported)."""
    try:
        match = _VERSION_RE.search((Path(skill_dir) / "scripts" / "extract_mongodb_log.py").read_text(encoding="utf-8"))
    except OSError:
        return None
    return match.group(1) if match else None


def _shard(items: list, index: int | None, count: int | None, offset: int = 0) -> list:
    """This task's share. ``offset``: number of nodes of the clusters before this one, so that the
    round robin goes on across clusters instead of starting at task 0 for each of them."""
    index = int(os.environ.get("CLOUD_RUN_TASK_INDEX", 0)) if index is None else index
    count = int(os.environ.get("CLOUD_RUN_TASK_COUNT", 1)) if count is None else count
    if count < 1 or not 0 <= index < count:
        raise ValueError("Invalid extraction shard index/count")
    return items[(index - offset) % count::count]


def _fargate_vcpus() -> float | None:
    """vCPUs of the ECS task. Fargate sets no CPU quota in the container, so only the metadata endpoint knows."""
    uri = os.environ.get("ECS_CONTAINER_METADATA_URI_V4")
    if not uri:
        return None
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # link-local: never through a proxy
        with opener.open(uri + "/task", timeout=2) as response:
            return float(json.load(response)["Limits"]["CPU"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _container() -> dict:
    """Container accounting of agent/runtime_diagnostics.py (cgroup v1 or v2); empty when unknown."""
    try:
        from .runtime_diagnostics import cgroup_snapshot
        return cgroup_snapshot()
    except Exception:  # noqa: BLE001 - sizing hints only
        return {}


def _cpu_budget() -> int:
    """Worker processes per extractor: MONGODB_LOG_DIAG_EXTRACT_WORKERS, or the CPUs of the container (at most 8)."""
    setting = os.environ.get("MONGODB_LOG_DIAG_EXTRACT_WORKERS", "auto").strip().lower() or "auto"
    if setting != "auto":
        return max(1, int(setting))
    try:
        cpus = len(os.sched_getaffinity(0))
    except AttributeError:  # macOS, Windows
        cpus = os.cpu_count() or 1
    for limit in (_container().get("cpu_limit"), _fargate_vcpus()):
        if limit:
            cpus = min(cpus, math.ceil(limit))
    return max(1, min(cpus, 8))


def _free_memory_mb() -> float | None:
    """Memory the container (or machine) can still give, or None when unknown (macOS)."""
    free = []
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                free.append(int(line.split()[1]) / 1024)
    except (OSError, ValueError, IndexError):
        pass
    container = _container()
    if container.get("mem_limit_mb") and container.get("mem_mb") is not None:
        free.append(container["mem_limit_mb"] - container["mem_mb"])
    return min(free) if free else None


AUTO_NODES = 2  # one node can use every CPU; the second one fills the gaps (storage, merge, small logs)
# Measured on 500 MB logs: 415 MB with 1 worker, 775 MB with 4, 1155 MB with 8. Rounded up.
NODE_MB, WORKER_MB = 600, 110


def _node_plan(nodes: int) -> tuple[int, int]:
    """(nodes extracted at the same time, worker processes of each) for one container.

    Every extractor may use all CPUs, so the last or largest node never runs on one core while others idle.
    Automatic values shrink to 80% of the free memory: fewer nodes first, then fewer workers."""
    workers = _cpu_budget()
    setting = os.environ.get("MONGODB_LOG_DIAG_EXTRACT_NODE_CONCURRENCY", "auto").strip().lower() or "auto"
    parallel = min(workers, AUTO_NODES) if setting == "auto" else max(1, int(setting))
    parallel = max(1, min(parallel, nodes))
    free = _free_memory_mb()
    if free is not None:
        usable = free * 0.8
        if setting == "auto":
            while parallel > 1 and parallel * (NODE_MB + workers * WORKER_MB) > usable:
                parallel -= 1
        if (os.environ.get("MONGODB_LOG_DIAG_EXTRACT_WORKERS", "auto").strip().lower() or "auto") == "auto":
            workers = max(1, min(workers, int((usable / parallel - NODE_MB) // WORKER_MB)))
    return parallel, workers


SMALL_LOG_BYTES = 2 * 1024 * 1024  # compressed: about one 16 MiB chunk, which a single process reads anyway


class _WorkerGate:
    """Worker processes of all extractors of this process, whatever the cluster or day. A small log uses one CPU,
    so several run at once; large logs keep the number of nodes and workers of :func:`_node_plan`."""

    def __init__(self):
        self._cond, self._used, self._plan = threading.Condition(), 0, (1, 1)

    def plan(self, nodes: int) -> tuple[int, int, int]:
        """(large logs of this cluster at once, workers of each, workers of the whole process). Read from the free
        memory only when nothing runs, so clusters extracted together do not count each other's memory."""
        with self._cond:
            if not self._used:
                self._plan = _node_plan(max(nodes, AUTO_NODES))
            parallel, workers = self._plan
        return max(1, min(parallel, nodes)), workers, parallel * workers

    @contextmanager
    def take(self, weight: int, capacity: int):
        with self._cond:
            while self._used and self._used + weight > capacity:
                self._cond.wait()
            self._used += weight
        try:
            yield
        finally:
            with self._cond:
                self._used -= weight
                self._cond.notify_all()


_gate = _WorkerGate()


def _is_small(store, entry) -> bool:
    try:
        return sum(store.size(key) for key in entry["source_keys"]) < SMALL_LOG_BYTES
    except Exception:  # noqa: BLE001 - unknown size: treated as a large log
        return False


def _select_nodes(store, layout: Layout, log_date: str, logs: list[dict] | None) -> list[dict]:
    """Node groups of one cluster for the day, in a stable order."""
    discovered = discover_logs(store, layout, log_date)
    if logs is None:
        logs = discovered
    else:
        logs = [{**e, "key": e.get("key") or layout.raw_log(log_date, e["host_dir"], e["log_name"])}
                for e in logs]
        # Explicit selections select nodes; include every staged file for those nodes.
        selected = {e["host_dir"] for e in logs}
        logs += [e for e in discovered if e["host_dir"] in selected]
    return group_logs(logs)


def node_count(config: dict, log_date: str, logs: list[dict] | None = None) -> int:
    """Number of nodes :func:`run` would distribute over the tasks for this cluster."""
    from .providers import get_store
    return len(_select_nodes(get_store(config), Layout.from_config(config), log_date, logs))


def run(config: dict, log_date: str, logs: list[dict] | None = None,
        skip_existing: bool = True, store=None, shard_index: int | None = None,
        shard_count: int | None = None, shard_offset: int = 0) -> dict:
    skill_dir = diagnostic_skill_dir()
    layout = Layout.from_config(config)
    own_store = store is None
    if own_store:
        from .providers import get_store
        store = get_store(config)
    nodes = _shard(_select_nodes(store, layout, log_date, logs), shard_index, shard_count, shard_offset)
    if not nodes:
        logger.warning("No raw logs to extract for %s in this shard", log_date)
        return {"log_date": log_date, "extracts": [], "failed": []}
    slow_ms = float(config.get("slow_ms", 1000))
    results, failed = [], []
    parallel, workers, capacity = _gate.plan(len(nodes))
    local, building = threading.local(), threading.Lock()
    automatic = (os.environ.get("MONGODB_LOG_DIAG_EXTRACT_NODE_CONCURRENCY", "auto").strip().lower() or "auto") == "auto"
    threads = min(len(nodes), max(parallel, workers)) if automatic else parallel

    from_atlas = config.get("input_mode", "atlas_api") == "atlas_api"  # an existing bucket is never written to

    def extract_node(entry):
        node_store = store
        if threads > 1 and own_store:  # one cloud client per thread
            if not hasattr(local, "store"):
                with building:  # creating a boto3 client is not thread-safe
                    local.store = get_store(config)
            node_store = local.store
        small = automatic and _is_small(node_store, entry)
        with _gate.take(capacity // workers if small else workers, capacity):
            return extract_one(node_store, layout, log_date, entry, slow_ms, skill_dir, skip_existing,
                               workers=1 if small else workers)

    logger.info("Extracting %d node(s): %d large log(s) at a time with up to %d worker process(es) each, or %d small "
                "ones", len(nodes), parallel, workers, workers)
    with ThreadPoolExecutor(threads, thread_name_prefix="extract-node") as pool:
        futures = [pool.submit(extract_node, entry) for entry in nodes]
        for entry, future in zip(nodes, futures):  # results keep the node order
            try:
                results.append(future.result())
            except DamagedLog as error:
                logger.error("Extraction failed for node %s: %s%s", entry["host_dir"], error,
                             "; the next download replaces it" if from_atlas else "")
                if from_atlas:
                    freshness.record_damaged(store, error.key, str(error))
                failed.append({**entry, "error": str(error)[:1000]})
            except Exception as error:
                logger.error("Extraction failed for node %s", entry["host_dir"], exc_info=error)
                failed.append({**entry, "error": str(error)[:1000]})
    if not results:
        raise RuntimeError(f"All extractions failed: {failed}")
    return {"log_date": log_date, "extracts": results, "failed": failed}
