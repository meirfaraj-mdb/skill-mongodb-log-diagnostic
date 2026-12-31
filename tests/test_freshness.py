"""Cut downloads, and what a later run recognises as damaged or out of date."""
import gzip
import http.client
import http.server
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import download_stage, extract_stage, freshness, report_stage, skills
from agent.common import EXTRACT_FILES, Layout
from agent.providers import LocalStore

ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-12-29"
CFG = {"bucket": "b", "prefix": "p", "group_id": "g", "cluster_name": "c", "timezone": "UTC", "api_version": "2025-03-12",
       "atlas_public_key": "p", "atlas_private_key": "s", "input_mode": "atlas_api"}
LINE = b'{"t":{"$date":"2026-12-29T10:00:00.000+00:00"},"s":"I","c":"NETWORK","id":22943,"ctx":"listener","msg":"Connection accepted","attr":{"remote":"10.0.0.1:1","connectionId":1,"connectionCount":1}}\n'
BODY = gzip.compress(LINE * 50 + os.urandom(4000).hex().encode() + b"\n")
END = skills.atlas_logs().day_window(DAY, "UTC")[1]


class Server(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    plan, body = [], BODY  # plan: how the next answers end

    def log_message(self, *args):
        pass

    def do_GET(self):
        how = type(self).plan.pop(0) if self.plan else "ok"
        self.close_connection = True
        if how == "no-answer":
            return
        self.send_response(200)
        if how == "html":
            page = b"<html>proxy login</html>"
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        elif how.startswith("chunked"):
            part = self.body[:len(self.body) // 2] if how == "chunked-cut" else self.body
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part) + (b"" if how == "chunked-cut" else b"0\r\n\r\n"))
        else:
            self.send_header("Content-Length", str(len(self.body)))
            self.end_headers()
            self.wfile.write(self.body[:len(self.body) // 2] if how == "cut" else self.body)


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.store, self.layout = Path(tmp.name), LocalStore(tmp.name), Layout.from_config(CFG)
        self.key = self.layout.raw_log(DAY, "n0", "mongodb")
        self.atlas = skills.atlas_logs()
        for p in (patch.object(self.atlas, "target_hosts", return_value=[{"hostname": "n0", "typeName": "REPLICA_PRIMARY"}]),
                  patch.object(self.atlas.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)


class DownloadTest(Case):
    def setUp(self):
        super().setUp()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        Server.plan, Server.body = [], BODY

    def download(self, *plan, **config):
        Server.plan = list(plan)
        client = self.atlas.AtlasClient({**CFG, "atlas_base_url": f"http://127.0.0.1:{self.server.server_port}", **config})
        return download_stage.run(CFG, DAY, store=self.store, client=client)

    def test_every_kind_of_cut_is_retried_without_a_traceback(self):
        with self.assertLogs(level="WARNING") as logs:
            out = self.download("chunked-cut", "cut", "no-answer", "html", "chunked")
        self.assertEqual(out["logs"][0]["status"], "downloaded")
        self.assertEqual((self.root / self.key).read_bytes(), BODY)
        self.assertFalse([r for r in logs.records if r.exc_info or r.levelname == "ERROR"], logs.output)
        self.assertEqual(sum("starting again" in line for line in logs.output), 3)
        receipt = json.loads(self.store.get_text(freshness.receipt_key(self.key)))
        self.assertEqual((receipt["size"], receipt["complete_day"]), (len(BODY), True))

    def test_nothing_is_stored_when_every_attempt_is_cut(self):
        with self.assertLogs(level="WARNING") as logs, self.assertRaises(RuntimeError):
            self.download(*["cut"] * 9, max_retries=3)
        self.assertEqual([p for p in self.root.rglob("*") if p.is_file()], [])
        self.assertFalse([r for r in logs.records if r.exc_info], logs.output)

    def test_a_missing_log_is_not_retried_as_a_cut(self):
        from urllib.error import HTTPError
        self.assertFalse(self.atlas.is_interrupted(HTTPError("u", 404, "x", {}, None)))
        self.assertTrue(self.atlas.is_interrupted(http.client.IncompleteRead(b"")))

    def test_rerun_keeps_a_good_log_and_replaces_a_damaged_one(self):
        self.download()
        self.assertEqual(self.download()["logs"][0]["status"], "skipped_existing")
        (self.root / self.key).write_bytes(BODY[:100])  # e.g. a full disk
        self.assertEqual(self.download()["logs"][0]["status"], "downloaded")
        freshness.record_damaged(self.store, self.key, "x")
        self.assertEqual(self.download()["logs"][0]["status"], "downloaded")
        self.assertEqual(self.download()["logs"][0]["status"], "skipped_existing")

    def test_truncated_log_of_an_older_version_heals(self):
        """Found by the extraction, replaced by the next download, extracted, then nothing to do."""
        (self.root / self.key).parent.mkdir(parents=True)
        (self.root / self.key).write_bytes(BODY[:-200])
        os.utime(self.root / self.key, (END + 86400,) * 2)
        self.assertEqual(self.download()["logs"][0]["status"], "skipped_existing")
        with self.assertLogs(level="ERROR") as logs, self.assertRaisesRegex(RuntimeError, "damaged log n0"):
            extract_stage.run(CFG, DAY, store=self.store)
        self.assertFalse([r for r in logs.records if r.exc_info])
        with self.assertRaisesRegex(RuntimeError, "not downloaded again yet"), self.assertLogs(level="ERROR"):
            extract_stage.run(CFG, DAY, store=self.store)
        self.assertEqual(self.download()["logs"][0]["status"], "downloaded")
        self.assertEqual([extract_stage.run(CFG, DAY, store=self.store)["extracts"][0]["status"] for _ in range(2)],
                         ["extracted", "skipped_existing"])
        Server.body = gzip.compress(LINE * 9)  # a different log is downloaded: the extract follows
        freshness.record_damaged(self.store, self.key, "x")
        self.download()
        self.assertEqual(extract_stage.run(CFG, DAY, store=self.store)["extracts"][0]["status"], "extracted")

    def test_existing_bucket_is_never_written_to(self):
        (self.root / self.key).parent.mkdir(parents=True)
        (self.root / self.key).write_bytes(BODY[:-200])
        with self.assertRaises(RuntimeError), self.assertLogs(level="ERROR"):
            extract_stage.run({**CFG, "input_mode": "existing_bucket"}, DAY, store=self.store)
        self.assertFalse(self.store.exists(freshness.receipt_key(self.key)))


class LogStateTest(Case):
    def state(self, now, taken=None, receipt=True):
        (self.root / self.key).parent.mkdir(parents=True, exist_ok=True)
        (self.root / self.key).write_bytes(BODY)
        Path(self.root, freshness.receipt_key(self.key)).unlink(missing_ok=True)
        if receipt:
            freshness.record_download(self.store, self.key, size=len(BODY), sha256="x", started=taken, window_end=END)
        elif taken:
            os.utime(self.root / self.key, (taken, taken))
        return freshness.log_state(self.store, self.key, END, now)

    def test_day_in_progress(self):
        for receipt in (True, False):
            taken = END - 7200
            self.assertEqual(self.state(taken + 600, taken, receipt), "current")  # a rerun a few minutes later
            self.assertEqual(self.state(taken + 4000, taken, receipt), "incomplete_day")
            self.assertEqual(self.state(END + 86400, taken, receipt), "incomplete_day")
            self.assertEqual(self.state(END + 40 * 86400, taken, receipt), "current")  # Atlas has no longer all of it
            self.assertEqual(self.state(END + 86400, END + 3600, receipt), "current")

    def test_empty_file(self):
        self.state(END, END + 3600)
        (self.root / self.key).write_bytes(b"")
        self.assertEqual(freshness.log_state(self.store, self.key, END), "empty")


class ReportTest(Case):
    def put(self, key, data):
        self.store.put_text(key, data if isinstance(data, str) else json.dumps(data), "x")

    def logs(self, sha):
        self.put(self.layout.extract(DAY, "n0", "mongodb", extract_stage.MANIFEST), {"source_ids": {"k": sha} if sha else {}})

    def metrics(self, errors=()):
        self.put(self.layout.observability(DAY, "n0", "metrics"), {"data": [{}], "window": {"complete_day": True}, "errors": list(errors)})

    def written(self, record=True):
        self.put(self.layout.report(DAY, "n0", "mongodb", "report.md"), "# Report\n")
        if record:
            self.put(self.layout.report(DAY, "n0", "mongodb", freshness.REPORT_INPUTS),
                     freshness.report_inputs(self.store, self.layout, DAY, "n0", "mongodb"))

    def state(self):
        return report_stage.node_report_state(self.store, self.layout, DAY, "n0", "mongodb")[1]

    def test_log_downloaded_again(self):
        self.logs("a")
        self.written()
        self.assertEqual(self.state(), "complete")
        self.logs("b")
        self.assertEqual(self.state(), "logs_changed")

    def test_metrics_and_query_statistics_that_arrive_later(self):
        self.logs("a")
        self.metrics([{"status": 429}])
        self.written()
        self.assertEqual(self.state(), "complete")  # still partial: writing again would not help
        self.metrics()
        self.assertEqual(self.state(), "metrics_completed")
        self.written()
        self.assertEqual(self.state(), "complete")
        self.put(self.layout.observability(DAY, "n0", "query_stats"), {"summaries": [{"queryShapeHash": "h"}]})
        self.assertEqual(self.state(), "query_stats_completed")

    def test_report_of_an_older_version_is_kept_until_its_log_changes(self):
        self.logs(None)
        self.metrics()
        self.written(record=False)
        self.assertEqual(self.state(), "complete")
        self.logs("a")
        self.assertEqual(self.state(), "logs_changed")


class ScriptTest(unittest.TestCase):
    def test_typed_home_folder(self):
        script = (ROOT / "samples/local-atlas-storage.sh").read_text()
        block = script[script.index('      if [[ "$LOCAL_BUCKET" == "~/"* ]]'):script.index('      mkdir -p "$LOCAL_BUCKET"; LOCAL')]
        with tempfile.TemporaryDirectory() as tmp:
            def run():
                return subprocess.run(["bash", "-c", "set -eu\nnote() { :; }\nLOCAL_BUCKET='~/Download/b'\n" + block + 'echo "$LOCAL_BUCKET"'],
                                      cwd=tmp, env={**os.environ, "HOME": "/home/x"}, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(run(), "/home/x/Download/b")
            Path(tmp, "~/Download/b").mkdir(parents=True)
            self.assertEqual(run(), "./~/Download/b")


if __name__ == "__main__":
    unittest.main()
