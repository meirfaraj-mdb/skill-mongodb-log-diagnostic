"""Process/worker diagnostics for long pipeline stages (memory, CPU starvation, worker death).

Why: on Vertex AI Agent Engine the ADK app runs in uvicorn worker processes. uvicorn's supervisor
pings each worker every 0.5 s and waits 5 s for the answer. A worker that exited (OOM kill, native
crash) or could not answer in time (CPU throttled, GIL held by a long C call) is SIGKILLed and
replaced, and only ``Child process [<pid>] died`` is logged -- the stage running in that worker is
lost without any Python traceback. This module records enough to tell those causes apart:

* ``log_worker_start()`` -- once per process: pid/ppid, CPUs, cgroup memory/CPU limits, the
  cgroup OOM-kill counter, and what the PREVIOUS worker was doing when it disappeared
  (read from a small state file in /tmp, which all workers of one container share).
* ``Steps`` -- named step markers (``mark``/``done``): every marker logs the previous step's
  wall time, CPU time and RSS, and writes the current step to the state file.
* a heartbeat thread (``MONGODB_LOG_DIAG_DIAG_HEARTBEAT_SECONDS``, default 30, 0 = off) that
  logs RSS, cgroup memory, CPU %% of the process and how late the heartbeat itself was
  (``late_s``: a large value means the whole process was starved or the GIL was held).
* ``faulthandler`` for native crashes, plus optional periodic all-thread stack dumps while a
  stage runs (``MONGODB_LOG_DIAG_STACK_DUMP_SECONDS``, default 0 = off). faulthandler's watchdog
  is a C thread, so the dump is written even while another thread holds the GIL.
* SIGTERM, "request ended" and "finished after its request ended" stay in
  google_adk_agent/shutdown_diagnostics.py, which adds ``current()`` (the running step) to its SIGTERM line.

Only process metrics, step names, node names and sizes are logged; never file contents.
"""
from __future__ import annotations

import faulthandler
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger("mongodb_log_agent.diag")
if not logger.level:
    logger.setLevel(logging.INFO)

_FALSE = {"0", "false", "no", "off"}
_STATE_FILE = Path(os.environ.get("MONGODB_LOG_DIAG_DIAG_STATE_FILE",
                                  os.path.join(os.environ.get("WORK_DIR", "/tmp"), "mongodb-log-diag-worker-state.json")))
_lock = threading.RLock()
_current: dict = {}          # {"stage":..., "step":..., "node":..., "since": epoch}
_started = False
_heartbeat_thread: threading.Thread | None = None
_heartbeat_stop = threading.Event()
_stack_dump_armed = 0


def _enabled() -> bool:
    return os.environ.get("MONGODB_LOG_DIAG_DIAG_ENABLED", "true").strip().lower() not in _FALSE


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- process snapshot
def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except (OSError, ValueError):
        return None


def _mb(value) -> float | None:
    try:
        return round(int(value) / 1048576, 1)
    except (TypeError, ValueError):
        return None


def _proc_status() -> dict:
    out = {}
    text = _read("/proc/self/status") or ""
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        if key in ("VmRSS", "VmHWM", "Threads"):
            parts = rest.split()
            if parts:
                out[key] = int(parts[0]) * (1024 if key != "Threads" else 1)
    return out


def _kv(text: str | None) -> dict:
    out = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return out


def cgroup_snapshot() -> dict:
    """Container memory/CPU accounting (cgroup v2, else v1); missing files are simply omitted."""
    out: dict = {}
    current = _read("/sys/fs/cgroup/memory.current")
    if current is not None:  # cgroup v2
        out["cg"] = "v2"
        out["mem_mb"] = _mb(current)
        limit = _read("/sys/fs/cgroup/memory.max")
        out["mem_limit_mb"] = None if limit in (None, "max") else _mb(limit)
        peak = _read("/sys/fs/cgroup/memory.peak")
        if peak is not None:
            out["mem_peak_mb"] = _mb(peak)
        events = _kv(_read("/sys/fs/cgroup/memory.events"))
        out["oom"] = events.get("oom")
        out["oom_kill"] = events.get("oom_kill")
        cpu_max = (_read("/sys/fs/cgroup/cpu.max") or "").split()
        if len(cpu_max) == 2 and cpu_max[0] != "max":
            out["cpu_limit"] = round(int(cpu_max[0]) / int(cpu_max[1]), 2)
        stat = _kv(_read("/sys/fs/cgroup/cpu.stat"))
        if "nr_throttled" in stat:
            out["nr_throttled"] = stat["nr_throttled"]
            out["throttled_s"] = round(stat.get("throttled_usec", 0) / 1e6, 1)
        return out
    usage = _read("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if usage is not None:  # cgroup v1
        out["cg"] = "v1"
        out["mem_mb"] = _mb(usage)
        limit = _read("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        out["mem_limit_mb"] = _mb(limit) if limit and int(limit) < (1 << 60) else None
        peak = _read("/sys/fs/cgroup/memory/memory.max_usage_in_bytes")
        if peak is not None:
            out["mem_peak_mb"] = _mb(peak)
        out["oom_kill"] = _kv(_read("/sys/fs/cgroup/memory/memory.oom_control")).get("oom_kill")
        quota = _read("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
        period = _read("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if quota and period and int(quota) > 0:
            out["cpu_limit"] = round(int(quota) / int(period), 2)
        stat = _kv(_read("/sys/fs/cgroup/cpu/cpu.stat"))
        if "nr_throttled" in stat:
            out["nr_throttled"] = stat["nr_throttled"]
            out["throttled_s"] = round(stat.get("throttled_time", 0) / 1e9, 1)
    return out


def snapshot() -> dict:
    status = _proc_status()
    snap = {"pid": os.getpid(), "rss_mb": _mb(status.get("VmRSS")), "peak_rss_mb": _mb(status.get("VmHWM")),
            "threads": status.get("Threads") or threading.active_count()}
    if snap["rss_mb"] is None:  # non-Linux fallback (tests on macOS)
        try:
            import resource
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            snap["peak_rss_mb"] = round(peak / (1048576 if sys.platform == "darwin" else 1024), 1)
        except (ImportError, OSError):
            pass
    snap.update(cgroup_snapshot())
    return snap


def fmt(fields: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)


# --------------------------------------------------------------------------- shared state file
def _write_state(extra: dict | None = None) -> None:
    """Record what this worker is doing (atomic replace); read by the next worker after a death."""
    if not _enabled():
        return
    with _lock:
        state = {"pid": os.getpid(), "ppid": os.getppid(), "ts": round(time.time(), 1), **_current}
    state.update(extra or {})
    try:
        snap = snapshot()
        state.update({k: snap.get(k) for k in ("rss_mb", "mem_mb", "mem_limit_mb", "oom_kill")})
        tmp = _STATE_FILE.with_name(f"{_STATE_FILE.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state, default=str), encoding="utf-8")
        os.replace(tmp, _STATE_FILE)
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def previous_worker_report() -> dict | None:
    """The state left by another worker that is gone, i.e. what it was doing when it died."""
    try:
        state = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pid = state.get("pid")
    if not isinstance(pid, int) or pid == os.getpid() or _pid_alive(pid):
        return None
    if not state.get("step") or state.get("step") == "idle":
        return None
    state["age_s"] = round(time.time() - float(state.get("ts") or time.time()), 1)
    return state


# --------------------------------------------------------------------------- worker start
def log_worker_start(component: str = "adk") -> None:
    """Call once per process (module import). Safe to call more than once."""
    global _started
    if _started or not _enabled():
        return
    _started = True
    try:
        faulthandler.enable(file=sys.stderr, all_threads=True)
    except (RuntimeError, ValueError, OSError, AttributeError):
        pass
    try:
        cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cpus = os.cpu_count()
    snap = snapshot()
    env = {k: os.environ.get(k) for k in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "K_REVISION", "K_SERVICE",
                                         "GOOGLE_CLOUD_AGENT_ENGINE_ID", "CLOUD_RUN_EXECUTION")}
    logger.info("Diag worker start component=%s ppid=%s cpus=%s %s %s", component, os.getppid(), cpus,
                fmt(snap), fmt(env))
    previous = previous_worker_report()
    if previous:
        oom_now, oom_then = snap.get("oom_kill"), previous.get("oom_kill")
        verdict = "unknown (no cgroup oom_kill counter)"
        if isinstance(oom_now, int) and isinstance(oom_then, int):
            verdict = ("OOM-killed (cgroup oom_kill %d -> %d)" % (oom_then, oom_now) if oom_now > oom_then
                       else "NOT an OOM kill (oom_kill unchanged): health-check timeout, crash or kill")
        logger.warning("Diag previous worker pid=%s disappeared during stage=%s step=%s node=%s "
                       "step_running_s=%s last_state_age_s=%s rss_mb=%s mem_mb=%s mem_limit_mb=%s -> %s",
                       previous.get("pid"), previous.get("stage"), previous.get("step"), previous.get("node"),
                       round(float(previous.get("ts") or 0) - float(previous.get("since") or previous.get("ts") or 0), 1),
                       previous.get("age_s"), previous.get("rss_mb"), previous.get("mem_mb"),
                       previous.get("mem_limit_mb"), verdict)
    _write_state({"stage": None, "step": "idle"})


# --------------------------------------------------------------------------- current step + heartbeat
def set_step(step: str, stage: str | None = None, node: str | None = None, extra: dict | None = None) -> None:
    with _lock:
        if stage is not None:
            _current["stage"] = stage
        if extra:
            _current.update(extra)  # sticky (e.g. sigterm_at): kept by later state writes
        elif _current.get("step") != step:
            _current["since"] = round(time.time(), 1)
        _current.update({"step": step, "node": node})
        _current.setdefault("since", round(time.time(), 1))
    _write_state()


def current() -> dict:
    with _lock:
        return dict(_current)


def _heartbeat_loop(interval: float) -> None:
    last_wall, last_cpu = time.monotonic(), time.process_time()
    while not _heartbeat_stop.wait(interval):
        now_wall, now_cpu = time.monotonic(), time.process_time()
        elapsed = now_wall - last_wall
        cur = current()
        if cur.get("step") and cur.get("step") != "idle":
            snap = snapshot()
            logger.info("Diag heartbeat stage=%s step=%s node=%s step_running_s=%s late_s=%.1f cpu_pct=%.0f %s",
                        cur.get("stage"), cur.get("step"), cur.get("node"),
                        round(time.time() - float(cur.get("since") or time.time()), 1),
                        max(0.0, elapsed - interval), 100.0 * (now_cpu - last_cpu) / max(elapsed, 1e-6), fmt(snap))
            if elapsed - interval > 4:
                logger.warning("Diag heartbeat was %.1fs late: the process was starved (CPU throttling after the "
                               "request ended?) or a C call held the GIL; uvicorn kills a worker that cannot answer "
                               "its 5 s health ping", elapsed - interval)
            _write_state()
        last_wall, last_cpu = now_wall, now_cpu


def start_heartbeat() -> None:
    global _heartbeat_thread
    interval = _float_env("MONGODB_LOG_DIAG_DIAG_HEARTBEAT_SECONDS", 30)
    if not _enabled() or interval <= 0:
        return
    with _lock:
        if _heartbeat_thread is not None and _heartbeat_thread.is_alive():
            return
        _heartbeat_stop.clear()
        _heartbeat_thread = threading.Thread(target=_heartbeat_loop, args=(interval,), name="diag-heartbeat",
                                             daemon=True)
        _heartbeat_thread.start()


def stop_heartbeat(timeout: float = 2.0) -> None:
    """Stop the heartbeat thread (tests; a worker normally keeps it until exit)."""
    global _heartbeat_thread
    _heartbeat_stop.set()
    thread = _heartbeat_thread
    if thread is not None:
        thread.join(timeout)
    _heartbeat_thread = None


# --------------------------------------------------------------------------- stage lifecycle
def stage_started(stage: str, **fields) -> None:
    """Stage entry: heartbeat on, state file updated, optional stack dumps armed."""
    global _stack_dump_armed
    if not _enabled():
        return
    log_worker_start()
    start_heartbeat()
    set_step("start", stage=stage)
    logger.info("Diag stage start stage=%s %s %s", stage, fmt(fields), fmt(snapshot()))
    dump = _float_env("MONGODB_LOG_DIAG_STACK_DUMP_SECONDS", 0)
    if dump > 0:
        with _lock:
            _stack_dump_armed += 1
            if _stack_dump_armed == 1:
                faulthandler.dump_traceback_later(dump, repeat=True, file=sys.stderr)


def stage_finished(stage: str, outcome: str, **fields) -> None:
    global _stack_dump_armed
    if not _enabled():
        return
    with _lock:
        if _stack_dump_armed:
            _stack_dump_armed -= 1
            if _stack_dump_armed == 0:
                faulthandler.cancel_dump_traceback_later()
    logger.info("Diag stage end stage=%s outcome=%s %s %s", stage, outcome, fmt(fields), fmt(snapshot()))
    set_step("idle", stage=None)


class Steps:
    """Sequential step markers: ``s = Steps("node_report", node=h); s.mark("x"); ...; s.done()``."""

    def __init__(self, scope: str, node: str | None = None):
        self.scope, self.node = scope, node
        self.name: str | None = None
        self.t_wall = self.t_cpu = 0.0
        self.rss: float | None = None

    def _close(self) -> None:
        if self.name is None:
            return
        snap = snapshot()
        rss = snap.get("rss_mb")
        delta = round(rss - self.rss, 1) if rss is not None and self.rss is not None else None
        logger.info("Diag step done scope=%s node=%s step=%s wall_s=%.2f cpu_s=%.2f rss_mb=%s rss_delta_mb=%s "
                    "mem_mb=%s", self.scope, self.node, self.name, time.monotonic() - self.t_wall,
                    time.process_time() - self.t_cpu, rss, delta, snap.get("mem_mb"))

    def mark(self, name: str, **fields) -> None:
        if not _enabled():
            return
        self._close()
        self.name = f"{self.scope}.{name}"
        self.t_wall, self.t_cpu = time.monotonic(), time.process_time()
        self.rss = snapshot().get("rss_mb")
        set_step(self.name, node=self.node)
        logger.info("Diag step start scope=%s node=%s step=%s rss_mb=%s %s", self.scope, self.node, self.name,
                    self.rss, fmt(fields))

    def done(self) -> None:
        if not _enabled():
            return
        self._close()
        self.name = None
        set_step(f"{self.scope}.done", node=self.node)
