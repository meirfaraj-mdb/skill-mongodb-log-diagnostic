"""Parser 1.13: extracts are gzip-compressed by default; every reader accepts compressed and plain files."""

import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/mongodb-log-diagnostic/scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT))

import extraction_output as xo  # noqa: E402
from agent import common, extract_stage, report_stage  # noqa: E402
from agent.common import Layout  # noqa: E402
from agent.providers import LocalStore  # noqa: E402

SLOW = ('{"t":{"$date":"2026-10-30T00:01:20.000Z"},"s":"I","c":"COMMAND","id":51803,"ctx":"conn1",'
        '"msg":"Slow query","attr":{"type":"command","ns":"shop.orders","appName":"api","command":{"find":"orders",'
        '"filter":{"status":"A"},"limit":5,"$db":"shop"},"planSummary":"COLLSCAN","queryHash":"1234ABCD",'
        '"keysExamined":0,"docsExamined":900,"nreturned":5,"durationMillis":300,"cpuNanos":1000}}')
DATE = "2026-10-30"


def run(*extra, env=None):
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "node-input.gz"
        log.write_bytes(gzip.compress((SLOW + "\n" + SLOW + "\n").encode()))
        out = Path(tmp) / "out"
        subprocess.run([sys.executable, str(SCRIPTS / "extract_mongodb_log.py"), "--output", str(out),
                        "--slow-ms", "100", *extra, str(log)], check=True, capture_output=True,
                       env={**os.environ, **(env or {})})
        return {p.name: p.read_bytes() for p in out.iterdir()}


class ExtractorOutputTest(unittest.TestCase):
    def test_default_is_gzip_and_deterministic(self):
        files = run()
        self.assertEqual(sorted(files), ["extractionOccurence.json.gz", "extractionshort.json.gz", "handoff.md"])
        self.assertEqual(files["extractionOccurence.json.gz"][:2], b"\x1f\x8b")
        self.assertEqual(run()["extractionOccurence.json.gz"], files["extractionOccurence.json.gz"])  # mtime 0

    def test_no_compress_and_env_write_plain_json_with_same_content(self):
        compressed = run()
        for plain in (run("--no-compress"), run(env={"MONGODB_LOG_DIAG_EXTRACT_COMPRESS": "false"})):
            self.assertEqual(sorted(plain), ["extractionOccurence.json", "extractionshort.json", "handoff.md"])
            for name in xo.JSON_FILES:
                self.assertEqual(gzip.decompress(compressed[name + ".gz"]), plain[name])

    def test_write_removes_stale_variant_and_read_accepts_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            plain, gz = xo.output_paths(out, compress=False)[0], xo.output_paths(out, compress=True)[0]
            xo.write_text(plain, '{"a": 1}')
            xo.write_text(gz, '{"a": 2}')
            self.assertFalse(plain.exists())
            self.assertEqual(xo.find(out, "extractionOccurence.json"), gz)
            self.assertEqual(json.loads(xo.read_text(gz)), {"a": 2})
            xo.write_text(plain, '{"a": 3}')
            self.assertFalse(gz.exists())
            self.assertEqual(json.loads(xo.read_text(plain)), {"a": 3})


class AgentReadersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LocalStore(Path(self.tmp.name))
        self.layout = Layout("p")

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, payload, compressed):
        key = self.layout.extract(DATE, "node-1", "mongodb", name + (".gz" if compressed else ""))
        path = self.store._p(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(payload).encode()
        path.write_bytes(gzip.compress(data) if compressed else data)

    def test_load_extract_reads_compressed_then_plain(self):
        self.put("extractionshort.json", {"v": "plain"}, compressed=False)
        doc, key = report_stage._load_extract(self.store, self.layout, DATE, "node-1", "mongodb", "extractionshort.json")
        self.assertEqual((doc, key.endswith(".json")), ({"v": "plain"}, True))
        self.put("extractionshort.json", {"v": "gz"}, compressed=True)
        doc, key = report_stage._load_extract(self.store, self.layout, DATE, "node-1", "mongodb", "extractionshort.json")
        self.assertEqual((doc, key.endswith(".json.gz")), ({"v": "gz"}, True))
        missing = report_stage._load_extract(self.store, self.layout, DATE, "node-1", "mongodb", "nope.json")
        self.assertIsNone(missing[0])

    def test_discover_nodes_finds_compressed_extracts(self):
        self.put("extractionOccurence.json", {}, compressed=True)
        self.assertEqual(report_stage.discover_nodes(self.store, self.layout, DATE), [("node-1", "mongodb")])

    def test_read_extract_text_without_open_read(self):
        self.put("extractionshort.json", {"v": 1}, compressed=True)
        key = common.extract_key(self.store, self.layout.extract(DATE, "node-1", "mongodb", "extractionshort.json"))

        class DownloadOnly:
            def download(inner, k, path):  # noqa: N805
                self.store.download(k, path)
        self.assertEqual(json.loads(common.read_extract_text(DownloadOnly(), key)), {"v": 1})

    def test_compression_switch(self):
        with mock.patch.dict(os.environ, {"MONGODB_LOG_DIAG_EXTRACT_COMPRESS": "off"}):
            self.assertFalse(common.extract_compression_enabled())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MONGODB_LOG_DIAG_EXTRACT_COMPRESS", None)
            self.assertTrue(common.extract_compression_enabled())


class ExtractStageTest(unittest.TestCase):
    def test_uploads_compressed_extracts_and_skips_them_next_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, layout = LocalStore(Path(tmp) / "s"), Layout("p")
            raw = layout.raw_log(DATE, "node-1", "mongodb")
            (store.root / raw).parent.mkdir(parents=True)
            (store.root / raw).write_bytes(gzip.compress((SLOW + "\n").encode()))
            entry = extract_stage.group_logs(extract_stage.discover_logs(store, layout, DATE))[0]
            result = extract_stage.extract_one(store, layout, DATE, entry, 100, SCRIPTS.parent, True)
            self.assertEqual(result["status"], "extracted")
            self.assertTrue(result["extract"]["extractionOccurence.json"].endswith(".json.gz"))
            self.assertTrue(result["extract"]["handoff.md"].endswith("handoff.md"))
            self.assertTrue(store.exists(layout.extract(DATE, "node-1", "mongodb", "extractionshort.json.gz")))
            self.assertFalse(store.exists(layout.extract(DATE, "node-1", "mongodb", "extractionshort.json")))
            again = extract_stage.extract_one(store, layout, DATE, entry, 100, SCRIPTS.parent, True)
            self.assertEqual(again["status"], "skipped_existing")
            doc, _ = report_stage._load_extract(store, layout, DATE, "node-1", "mongodb", "extractionOccurence.json")
            self.assertEqual(doc["slow"]["operations"][0]["query_hash"], "1234ABCD")


if __name__ == "__main__":
    unittest.main()
