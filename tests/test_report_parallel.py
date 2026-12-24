"""Overlapping model calls of the report stage: same reports as one call at a time, and one piece of code at a time."""
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent import handler, llm, notification_previews, report_parallel, report_stage  # noqa: E402
from agent.common import Layout  # noqa: E402
from agent.providers import LocalStore  # noqa: E402

DAY = "2026-12-23"
CLUSTERS = ["c0", "c1", "c2"]
NODES = ["n0", "n1", "n2"]


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 24, 10, 0, tzinfo=tz)


class Llm:
    """Answer depends only on the prompt; the first node is the slowest, so completion order != node order."""

    def __init__(self, delay=0.15, fail_for=None):
        self.delay, self.fail_for = delay, fail_for
        self.lock, self.active, self.peak, self.prompts = threading.Lock(), 0, 0, []

    def generate(self, system, user):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.prompts.append((system, user))
        try:
            time.sleep(self.delay * (2 if "node `n0`" in user else 1))
            if self.fail_for and f"node `{self.fail_for}`" in user and "Cluster `" not in user:
                raise TimeoutError("model timeout")
        finally:
            with self.lock:
                self.active -= 1
        if "Cluster `" in user:
            return "## Executive summary\n\nok\n"
        node = re.search(r"node `(\w+)`", user).group(1)
        return (f"# Report {node}\n\n## Executive summary\n\nrisk on {node}\n\n## Prioritized findings\n\n"
                "| Priority | Finding | Evidence |\n|---|---|---|\n| P1 | COLLSCAN `1234ABCD` | 900 docs |\n")


class Overlap(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(report_parallel, "slots", report_parallel.Slots(free_mb=lambda: None))
        patcher.start()
        self.addCleanup(patcher.stop)
        clock = mock.patch.object(notification_previews, "datetime", Clock)  # the preview image shows the time
        clock.start()
        self.addCleanup(clock.stop)

    def project(self, calls, model, clusters=CLUSTERS):
        root = Path(self.tmp.name) / "data"  # the same path every time: the Slack preview image shows it
        shutil.rmtree(root, ignore_errors=True)
        cfg = {"prefix": "p", "cluster_name": "", "group_id": "g", "expected_node_count": 3, "bucket": str(root),
               "storage_provider": "local", "llm_provider": "vertex", "timezone": "UTC"}
        for i, cluster in enumerate(clusters):
            layout, store = Layout.from_config(handler.cluster_config(cfg, cluster)), LocalStore(root)
            for j, node in enumerate(NODES):
                store.put_text(layout.extract(DAY, node, "mongodb", "extractionOccurence.json"), json.dumps(
                    {"slow": {"operations": [{"query_hash": "1234ABCD", "namespace": "shop.orders", "count": 3 + i + j,
                                              "sample_query_shape": {"find": "orders", "filter": {"a": "?"}}}]}}),
                    "application/json")
        with mock.patch.dict(os.environ, {"MONGODB_LOG_DIAG_REPORT_CONCURRENCY": str(calls)}), \
                mock.patch("agent.providers.get_llm", return_value=model):
            started = time.monotonic()
            out = handler.run_all_clusters({"stage": "report", "log_date": DAY, "clusters": list(clusters)}, cfg)
        files = {str(p.relative_to(root)): p.read_text(encoding="utf-8") for p in sorted(root.rglob("*"))
                 if p.is_file() and p.suffix in (".md", ".json") and "/pdf/" not in str(p)}
        clean = {k: re.sub(r'"(generated|updated)_at": "[^"]*"', "", v) for k, v in files.items()}
        return out, clean, time.monotonic() - started

    def test_same_prompts_and_files_as_one_call_at_a_time(self):
        a, b = Llm(), Llm()
        out_a, files_a, serial = self.project(1, a)
        out_b, files_b, overlap = self.project(4, b)
        self.assertEqual((a.peak, b.peak), (1, 4))
        self.assertEqual(sorted(a.prompts), sorted(b.prompts))
        self.assertEqual(len(a.prompts), 12)
        self.assertEqual([k for k in {**files_a, **files_b} if files_a.get(k) != files_b.get(k)], [])
        self.assertEqual(list(out_a["clusters"]), list(out_b["clusters"]))
        self.assertEqual([r["node"] for r in out_b["report"]["clusters"]["c1"]["reports"]], NODES)
        self.assertLess(overlap, serial)

    def test_failed_node_gets_its_fallback_only(self):
        out_a, files_a, _ = self.project(1, Llm(0.01, fail_for="n1"))
        out_b, files_b, _ = self.project(4, Llm(0.01, fail_for="n1"))
        self.assertEqual([k for k in {**files_a, **files_b} if files_a.get(k) != files_b.get(k)], [])
        self.assertEqual([f["node"] for f in out_b["report"]["clusters"]["c0"]["failed"]], ["n1"])

    def test_only_model_calls_overlap(self):
        busy, seen = [], []
        real = {n: getattr(report_stage, n) for n in ("prepare_node_report", "finish_node_report", "_export_pdf",
                                                      "_run_notifications")}

        def exclusive(fn):
            def call(*a, **k):
                busy.append(1)
                seen.append(len(busy))
                time.sleep(0.005)
                try:
                    return fn(*a, **k)
                finally:
                    busy.pop()
            return call
        with mock.patch.multiple(report_stage, **{n: exclusive(f) for n, f in real.items()}):
            self.project(4, Llm(0.02))
        self.assertEqual(set(seen), {1})

    def test_one_failing_cluster_does_not_stop_the_others(self):
        real = report_stage.run

        def run(cfg, *a, **k):
            if cfg["cluster_name"] == "c1":
                raise RuntimeError("boom")
            return real(cfg, *a, **k)
        with mock.patch.object(report_stage, "run", run):
            out, _, _ = self.project(4, Llm(0.01))
        self.assertEqual(out["failed_clusters"], ["c1"])
        self.assertEqual(list(out["clusters"]), CLUSTERS)
        with report_parallel.turn.hold():  # the lock is free again
            pass


class SlotsAndSettings(unittest.TestCase):
    def test_low_memory_runs_one_node_at_a_time(self):
        slots, peak = report_parallel.Slots(free_mb=lambda: 100), []

        def work():
            with slots.take(4, memory=True):
                peak.append(slots.active)
                time.sleep(0.02)
        threads = [threading.Thread(target=work) for _ in range(4)]
        [t.start() for t in threads]
        [t.join(10) for t in threads]
        self.assertEqual(peak, [1] * 4)

    def test_auto(self):
        with mock.patch.dict(os.environ, {"MONGODB_LOG_DIAG_REPORT_CONCURRENCY": "auto"}):
            self.assertEqual([report_parallel.calls({"llm_provider": p}) for p in
                              ("vertex", "bedrock", "anthropic", "local", "claude_cli", None)], [4, 4, 4, 1, 1, 1])


class VertexRetry(unittest.TestCase):
    def session(self, statuses):
        class Response:
            headers = {"Content-Type": "application/json"}

            def __init__(self, status):
                self.status_code, self.content = status, b""

            def json(self):
                return {"error": {"status": "RESOURCE_EXHAUSTED"}} if self.status_code != 200 else {
                    "candidates": [{"content": {"parts": [{"text": "report"}]}, "finishReason": "STOP"}]}

        class Session:
            calls = 0

            def post(self, url, json=None, timeout=None):
                Session.calls += 1
                return Response(statuses[min(Session.calls, len(statuses)) - 1])
        return Session()

    def generate(self, statuses):
        session = self.session(statuses)
        model = llm.VertexLLM({"vertex_model": "gemini-2.5-flash", "vertex_project": "p"}, session=session)
        with mock.patch.object(llm.time, "sleep") as sleep:
            try:
                return model.generate("s", "u"), session.calls, sleep.call_count
            except RuntimeError as error:
                return str(error), session.calls, sleep.call_count

    def test_quota_and_overload_are_retried(self):
        self.assertEqual(self.generate([429, 503, 200]), ("report", 3, 2))

    def test_gives_up_and_does_not_retry_other_errors(self):
        self.assertEqual(self.generate([429])[1:], (6, 5))
        self.assertEqual(self.generate([400])[1:], (1, 0))


if __name__ == "__main__":
    unittest.main()
