"""Offline tests for agent/runtime_diagnostics.py and its ADK / node-report wiring."""
import asyncio
import importlib
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import runtime_diagnostics as diag  # noqa: E402


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class DiagBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.patches = [patch.object(diag, "_STATE_FILE", self.state), patch.object(diag, "_started", False)]
        for p in self.patches:
            p.start()
        diag._current.clear()

    def tearDown(self):
        diag.stop_heartbeat()
        for p in self.patches:
            p.stop()
        diag._current.clear()
        self.tmp.cleanup()


class SnapshotAndSteps(DiagBase):
    def test_snapshot_has_process_fields(self):
        snap = diag.snapshot()
        self.assertEqual(snap["pid"], os.getpid())
        self.assertTrue(snap.get("rss_mb") or snap.get("peak_rss_mb"))
        self.assertIn("pid=", diag.fmt(snap))

    def test_steps_log_and_record_current_step(self):
        with self.assertLogs("mongodb_log_agent.diag", level="INFO") as logs:
            steps = diag.Steps("node_report", node="n1")
            steps.mark("appendices", metrics=True)
            state = json.loads(self.state.read_text())
            self.assertEqual(state["step"], "node_report.appendices")
            self.assertEqual(state["node"], "n1")
            steps.mark("upload")
            steps.done()
        text = "\n".join(logs.output)
        self.assertIn("Diag step start scope=node_report node=n1 step=node_report.appendices", text)
        self.assertIn("Diag step done scope=node_report node=n1 step=node_report.appendices wall_s=", text)
        self.assertIn("step=node_report.upload", text)
        self.assertEqual(json.loads(self.state.read_text())["step"], "node_report.done")

    def test_disabled_is_silent(self):
        with patch.dict(os.environ, {"MONGODB_LOG_DIAG_DIAG_ENABLED": "false"}):
            diag.Steps("x").mark("y")
        self.assertFalse(self.state.exists())


class PreviousWorker(DiagBase):
    def _leave_state(self, **extra):
        state = {"pid": _dead_pid(), "ts": time.time() - 3, "since": time.time() - 40, "stage": "report",
                 "step": "node_report.appendices_metrics_graph_and_advisor", "node": "host-00", "rss_mb": 900,
                 "mem_mb": 3900, "mem_limit_mb": 4096, **extra}
        self.state.write_text(json.dumps(state))

    def test_dead_worker_step_is_reported_with_oom_verdict(self):
        self._leave_state(oom_kill=0)
        with patch.object(diag, "cgroup_snapshot", return_value={"oom_kill": 1, "mem_limit_mb": 4096}), \
                self.assertLogs("mongodb_log_agent.diag", level="INFO") as logs:
            diag.log_worker_start("test")
        text = "\n".join(logs.output)
        self.assertIn("disappeared during stage=report step=node_report.appendices_metrics_graph_and_advisor", text)
        self.assertIn("node=host-00", text)
        self.assertIn("OOM-killed (cgroup oom_kill 0 -> 1)", text)
        self.assertEqual(json.loads(self.state.read_text())["step"], "idle")

    def test_not_oom_when_counter_unchanged(self):
        self._leave_state(oom_kill=2)
        with patch.object(diag, "cgroup_snapshot", return_value={"oom_kill": 2}), \
                self.assertLogs("mongodb_log_agent.diag", level="INFO") as logs:
            diag.log_worker_start("test")
        self.assertIn("NOT an OOM kill", "\n".join(logs.output))

    def test_live_or_idle_worker_is_ignored(self):
        self.state.write_text(json.dumps({"pid": os.getpid(), "step": "x", "ts": time.time()}))
        self.assertIsNone(diag.previous_worker_report())
        self.state.write_text(json.dumps({"pid": _dead_pid(), "step": "idle", "ts": time.time()}))
        self.assertIsNone(diag.previous_worker_report())


class CgroupParsing(DiagBase):
    def test_v2_files(self):
        files = {"/sys/fs/cgroup/memory.current": str(3 << 30), "/sys/fs/cgroup/memory.max": str(4 << 30),
                 "/sys/fs/cgroup/memory.events": "low 0\nhigh 0\nmax 4\noom 1\noom_kill 1",
                 "/sys/fs/cgroup/cpu.max": "200000 100000",
                 "/sys/fs/cgroup/cpu.stat": "usage_usec 9\nnr_throttled 12\nthrottled_usec 4500000"}
        with patch.object(diag, "_read", side_effect=files.get):
            snap = diag.cgroup_snapshot()
        self.assertEqual((snap["mem_mb"], snap["mem_limit_mb"], snap["oom_kill"]), (3072.0, 4096.0, 1))
        self.assertEqual((snap["cpu_limit"], snap["nr_throttled"], snap["throttled_s"]), (2.0, 12, 4.5))

    def test_no_cgroup(self):
        with patch.object(diag, "_read", return_value=None):
            self.assertEqual(diag.cgroup_snapshot(), {})


class Heartbeat(DiagBase):
    def test_heartbeat_logs_while_a_step_runs(self):
        diag.set_step("node_report.model_call", stage="report", node="n1")
        with patch.dict(os.environ, {"MONGODB_LOG_DIAG_DIAG_HEARTBEAT_SECONDS": "0.1"}), \
                self.assertLogs("mongodb_log_agent.diag", level="INFO") as logs:
            diag.start_heartbeat()
            time.sleep(0.5)
            diag.set_step("idle")
        text = "\n".join(logs.output)
        self.assertIn("Diag heartbeat stage=report step=node_report.model_call node=n1", text)
        self.assertIn("late_s=", text)
        self.assertIn("cpu_pct=", text)


class SigtermStepDetail(DiagBase):
    def test_shutdown_sigterm_line_names_the_running_step(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(  # file only: the package imports google.auth
            "_shutdown_diag_under_test", ROOT / "google_adk_agent" / "shutdown_diagnostics.py")
        sd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sd)
        seen = []
        previous = signal.signal(signal.SIGTERM, lambda s, f: seen.append(s))
        try:
            diag.set_step("node_report.appendices_metrics_graph_and_advisor", stage="report", node="n2")
            sd.install_sigterm_logger()
            with self.assertLogs(sd.logger.name, level="WARNING") as logs:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.05)
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(seen, [signal.SIGTERM])
        self.assertIn("step=node_report.appendices_metrics_graph_and_advisor node=n2", logs.output[0])
        self.assertIn("rss_mb=", logs.output[0])
        state = json.loads(self.state.read_text())
        self.assertIn("sigterm_at", state)
        self.assertEqual(state["step"], "node_report.appendices_metrics_graph_and_advisor")


class AdkStageTracking(DiagBase):
    """The ADK tool records the stage in the diagnostics state while it runs, and idles it after."""

    def setUp(self):
        super().setUp()
        self.seen = []

        def run_pipeline(event):
            self.seen.append(json.loads(self.state.read_text()))
            return {"stage": event["stage"], "log_date": event["log_date"]}

        handler = types.ModuleType("agent.handler")
        handler.run_pipeline = run_pipeline
        runtime = types.ModuleType("google_adk_agent.runtime")
        runtime.configure_gcp_runtime = lambda: None
        tls = types.ModuleType("google_adk_agent.tls_diagnostics")
        tls.log_gateway_tls_trust = lambda: None
        agents = types.ModuleType("google.adk.agents")
        agents.LlmAgent = lambda **kwargs: kwargs
        self.modules = patch.dict(sys.modules, {
            "agent.handler": handler, "google_adk_agent.runtime": runtime,
            "google_adk_agent.tls_diagnostics": tls, "google": types.ModuleType("google"),
            "google.adk": types.ModuleType("google.adk"), "google.adk.agents": agents})
        self.modules.start()
        self.env = patch.dict(os.environ, {"MONGODB_LOG_DIAG_ADK_MODEL": "gemini-2.5-flash",
                                           "MONGODB_LOG_DIAG_VERTEX_PROJECT": "p",
                                           "MONGODB_LOG_DIAG_DIAG_HEARTBEAT_SECONDS": "0",
                                           "MONGODB_LOG_DIAG_ADK_HEARTBEAT_SECONDS": "0"})
        self.env.start()
        sys.modules.pop("google_adk_agent.agent", None)

    def tearDown(self):
        sys.modules.pop("google_adk_agent.agent", None)
        self.env.stop()
        self.modules.stop()
        super().tearDown()

    def test_stage_state_and_logs(self):
        module = importlib.import_module("google_adk_agent.agent")
        previous = signal.getsignal(signal.SIGTERM)
        try:
            with self.assertLogs("mongodb_log_agent.diag", level="INFO") as logs:
                receipt = asyncio.run(module.run_diagnostic_stage("report", "2026-12-01"))
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual((self.seen[0]["stage"], self.seen[0]["step"]), ("report", "start"))
        text = "\n".join(logs.output)
        self.assertIn("Diag stage start stage=report log_date=2026-12-01", text)
        self.assertIn("Diag stage end stage=report outcome=completed", text)
        self.assertEqual(json.loads(self.state.read_text())["step"], "idle")


class NodeReportSteps(unittest.TestCase):
    def test_every_post_processing_step_is_marked(self):
        sys.path.insert(0, str(ROOT / "tests"))
        every = importlib.import_module("test_report_every_node")
        layout, store = every.store_for()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(diag, "_STATE_FILE", Path(tmp) / "s.json"), \
                self.assertLogs("mongodb_log_agent.diag", level="INFO") as logs:
            every.report_stage.run(every.EveryNodeGetsReport.cfg, every.DAY, store=store, llm=every.Llm())
        text = "\n".join(logs.output)
        for step in ("prepare", "model_call", "priority_rules", "fallback_sections", "reported_shapes",
                     "internal_filter", "cve_status", "appendices_metrics_graph_and_advisor", "contention_graph",
                     "cve_redact", "upload"):
            self.assertIn(f"step=node_report.{step}", text)
        self.assertIn("node=" + every.NODES[2], text)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    unittest.main()
