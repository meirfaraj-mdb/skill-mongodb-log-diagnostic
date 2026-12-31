"""The cluster list is asked once, and an Atlas refusal neither repeats nor blocks the reports."""
import collections
import contextlib
import http.server
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from agent import clusters, collect, handler, project_summary, providers, resilient_run
from agent.providers import LocalStore

DAY = "2026-12-29"
REFUSED = {"error": 403, "reason": "Forbidden", "errorCode": "IP_ADDRESS_NOT_ON_ACCESS_LIST",
           "detail": "IP address 203.0.113.7 is not allowed to access this resource."}


def cluster(name):
    return {"name": name, "connectionStrings": {"standard": f"mongodb://{name}-shard-00-00.x.mongodb.net:27017/"},
            "replicationSpecs": [{"regionConfigs": [{"providerName": "AWS", "electableSpecs": {"instanceSize": "M30"}}]}]}


class Atlas(http.server.BaseHTTPRequestHandler):
    refusal, calls = None, collections.Counter()

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        type(self).calls[path.split("/groups/g/")[-1]] += 1
        status, body = self.refusal or (200, None)
        if body is None:
            names = ["alpha", "beta"]
            body = {"results": [{"hostname": f"{n}-shard-00-00.x.mongodb.net", "port": 27017, "typeName": "REPLICA_PRIMARY"}
                                for n in names]} if path.endswith("/processes") else \
                {"results": [*map(cluster, names), {"name": "old", "paused": True}]}
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ClusterListTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Atlas)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Atlas.refusal, Atlas.calls = None, collections.Counter()
        self.store = LocalStore(tmp.name)
        self.config = {"bucket": tmp.name, "storage_provider": "local", "cloud": "local", "prefix": "p", "group_id": "g",
                       "cluster_name": "", "timezone": "UTC", "api_version": "2025-03-12", "atlas_public_key": "p",
                       "atlas_private_key": "s", "input_mode": "atlas_api",
                       "atlas_base_url": f"http://127.0.0.1:{server.server_port}"}

    def data(self, *names, day=DAY):
        for name in names:
            self.store.put_text(f"p/{name}/{day}/n0/reports/mongodb/report.md", "# Report\n", "text/markdown")

    def stage(self, stage, retries=2):
        """(clusters processed, issues, waits) of one step of the samples script."""
        ran, waits = [], []
        real = handler.run_pipeline

        def pipeline(event, config=None):
            if config.get("cluster_name"):
                ran.append(config["cluster_name"])
                return {stage: {"status": "completed"}}
            return real(event, config)
        with mock.patch.object(handler, "run_pipeline", pipeline):
            _, issues = resilient_run.run_stage({"stage": stage, "log_date": DAY}, config=self.config, retries=retries,
                                                delay=1, sleep=waits.append)
        return sorted(ran), issues, waits

    def test_only_the_collection_asks_atlas(self):
        issues = collect._targets(self.config, 0, 0)[1]
        self.assertEqual(issues, [])
        self.assertEqual(Atlas.calls, {"clusters": 1, "processes": 1})  # not once more per cluster
        self.data("alpha", "beta")
        for stage in ("report", "notify", "extract"):
            self.assertEqual(self.stage(stage), (["alpha", "beta"], [], []))
        self.assertEqual([n for n, _ in handler.cluster_targets(self.config)], ["alpha", "beta"])
        self.assertEqual(sum(Atlas.calls.values()), 2)
        self.stage("download")
        self.assertEqual(Atlas.calls["clusters"], 2)

    def test_paused_clusters_are_kept_in_the_stored_list(self):
        first, second = [], []
        clusters.names(self.config, refresh=True, skipped=first)
        clusters.names(self.config, skipped=second)
        self.assertEqual([s["name"] for s in second], ["old"])
        self.assertEqual(first, second)

    def test_refused_without_a_stored_list_uses_the_folders_and_asks_once(self):
        Atlas.refusal = (403, REFUSED)
        self.data("alpha", "beta")
        self.store.put_text(f"p/{DAY}/project/reports/project-summary.md", "x", "text/markdown")
        for _ in range(3):
            self.assertEqual(self.stage("report"), (["alpha", "beta"], [], []))
        self.assertEqual(Atlas.calls, {"clusters": 1})
        Atlas.refusal = None  # access restored: the next collection has the real list again
        self.assertEqual(clusters.names(self.config, refresh=True), ["alpha", "beta"])
        self.assertEqual(json.loads(self.store.get_text("p/project-clusters.json"))["source"], "atlas")

    def test_refused_collection_stops_at_once_and_says_why(self):
        Atlas.refusal = (403, REFUSED)
        self.data("alpha")
        out, waits = io.StringIO(), []
        with contextlib.redirect_stdout(out), mock.patch("time.sleep", waits.append):
            targets, issues = collect._targets(self.config, 2, 1)
        self.assertEqual((targets, waits, Atlas.calls["clusters"]), ([], [], 1))
        for text in (issues[0]["issue"], out.getvalue()):
            self.assertIn("IP_ADDRESS_NOT_ON_ACCESS_LIST: IP address 203.0.113.7", text)
            self.assertIn("access list of the API key", text)
        self.assertFalse(self.store.exists("p/project-clusters.json"))

    def test_other_refusals(self):
        for refusal, expected in (((403, {"errorCode": "ACCESS_FORBIDDEN", "detail": "no"}), "ACCESS_FORBIDDEN: no - Check the access list of the API key and its role"),
                                  ((403, b"<html>proxy</html>"), "Forbidden - Check the access list"),
                                  ((401, {}), "public and private key")):
            Atlas.refusal = refusal
            with self.assertRaisesRegex(Exception, expected):
                clusters.names(self.config)

    def test_list_of_another_project_is_not_used(self):
        clusters.names(self.config, refresh=True)
        self.data("alpha")
        self.assertEqual(clusters.names({**self.config, "group_id": "g2"}), ["alpha", "beta"])  # asked again
        self.assertEqual(Atlas.calls.total(), 2)
        Atlas.refusal = (403, REFUSED)
        with self.assertRaises(Exception):
            clusters.names(self.config)

    def test_listings_of_the_script_have_no_traceback(self):
        Atlas.refusal = (403, REFUSED)
        with mock.patch.object(providers, "load_config", return_value=self.config):
            with self.assertRaises(SystemExit) as stop:
                project_summary.main(["--days", DAY])
            self.assertIn("Cluster list not available: HTTPError: HTTP Error 403", str(stop.exception))
            self.data("alpha")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(project_summary.main(["--days", DAY]), 0)
        self.assertIn("of 1 cluster(s) reported", out.getvalue())

    def test_scripts_use_it(self):
        samples = Path(__file__).resolve().parents[1] / "samples"
        for path in samples.glob("*.sh"):
            self.assertNotIn("import cluster_targets", path.read_text(), path.name)


if __name__ == "__main__":
    unittest.main()
