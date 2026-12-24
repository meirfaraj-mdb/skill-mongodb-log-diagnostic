"""Many nodes per project: every node is extracted exactly once, whatever the task count and concurrency."""
import gzip
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import extract_stage, handler  # noqa: E402
from agent.common import Layout  # noqa: E402

DAY = "2026-10-30"


def line(node, i):
    return json.dumps({"t": {"$date": f"{DAY}T01:{i % 60:02d}:00.000Z"}, "s": "I", "c": "COMMAND", "id": 51803, "ctx": "c", "msg": "Slow query",
                       "attr": {"ns": f"db.{node}", "durationMillis": 100 + i, "queryHash": "AB", "planSummary": "COLLSCAN",
                                "command": {"find": "c", "filter": {"a": i, "b": 1}}}})


class FanoutTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = {"storage_provider": "local", "bucket": str(self.root), "prefix": "logs", "slow_ms": 100, "group_id": "g",
                       "cluster_name": "", "timezone": "UTC", "cloud": "local"}

    def add_nodes(self, prefix, names):
        for name in names:
            path = self.root / Layout.from_config({**self.config, "prefix": prefix}).raw_log(DAY, name, "mongodb")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(gzip.compress("\n".join(line(name, i) for i in range(50)).encode()))

    def test_project_nodes_are_spread_over_tasks_exactly_once(self):
        clusters = {"c1": 3, "c2": 3, "c3": 5, "c4": 1}
        for name, count in clusters.items():
            cfg = handler.cluster_config(self.config, name)
            self.add_nodes(cfg["prefix"], [f"{name}-n{i}" for i in range(count)])
        everything = sorted(f"{name}-n{i}" for name, count in clusters.items() for i in range(count))
        for tasks in (1, 3, 5, 12, 20):
            done, per_task = [], []
            for index in range(tasks):
                # Atlas may list the clusters in another order for another task.
                order = sorted(clusters, reverse=bool(index % 2))
                with mock.patch.object(extract_stage, "extract_one", side_effect=lambda store, layout, day, entry, *a, **k: {"node": entry["host_dir"]}), \
                        mock.patch.dict(os.environ, {"CLOUD_RUN_TASK_INDEX": str(index), "CLOUD_RUN_TASK_COUNT": str(tasks)}):
                    out = handler.run_pipeline({"stage": "extract", "log_date": DAY, "clusters": order}, config=self.config)
                mine = [e["node"] for c in out["clusters"].values() for e in (c.get("extract") or {}).get("extracts", [])]
                done += mine
                per_task.append(len(mine))
            self.assertEqual(sorted(done), everything)
            self.assertLessEqual(max(per_task) - min(per_task), 1, (tasks, per_task))

    def run_nodes(self, concurrency):
        layout = Layout.from_config(self.config)
        env = {"MONGODB_LOG_DIAG_EXTRACT_NODE_CONCURRENCY": concurrency, "MONGODB_LOG_DIAG_EXTRACT_WORKERS": "4"}
        with mock.patch.dict(os.environ, env):
            result = extract_stage.run(self.config, DAY, skip_existing=False)
        files = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*")
                 if "/extracts/" in str(p) and p.is_file()}
        self.assertTrue(layout)
        return [e["host_dir"] for e in result["extracts"]], files, result["failed"]

    def test_concurrent_nodes_store_the_same_files(self):
        self.add_nodes("logs", ["n1", "n2", "n3", "n10"])
        order, files, _ = self.run_nodes("1")
        self.assertEqual(order, ["n1", "n2", "n3", "n10"])
        self.assertEqual(self.run_nodes("4")[:2], (order, files))

    def test_one_failing_node_does_not_stop_the_others(self):
        self.add_nodes("logs", ["n1", "n2", "n3"])
        next(self.root.rglob("n2/mongodb/*")).write_bytes(b"\x1f\x8bbroken")
        order, _, failed = self.run_nodes("3")
        self.assertEqual((order, [f["host_dir"] for f in failed]), (["n1", "n3"], ["n2"]))

    def test_worker_budget_is_shared(self):
        for budget, nodes, plan in (("1", 9, (1, 1)), ("2", 9, (2, 1)), ("8", 1, (1, 8)), ("8", 3, (3, 3)), ("8", 9, (4, 2))):
            with mock.patch.dict(os.environ, {"MONGODB_LOG_DIAG_EXTRACT_WORKERS": budget}):
                self.assertEqual(extract_stage._node_plan(nodes), plan)


class ReadAheadTest(unittest.TestCase):
    def test_blocks_errors_and_early_stop(self):
        self.assertEqual(list(extract_stage.read_ahead(iter([b"a", b"b"]))), [b"a", b"b"])

        def broken():
            yield b"a"
            raise OSError("storage")
        with self.assertRaisesRegex(OSError, "storage"):
            list(extract_stage.read_ahead(broken()))

        closed = threading.Event()

        def endless():
            try:
                while True:
                    yield b"x"
            finally:
                closed.set()
        reader = extract_stage.read_ahead(endless(), size=2)
        next(reader)
        reader.close()
        self.assertTrue(closed.wait(5))


if __name__ == "__main__":
    unittest.main()
