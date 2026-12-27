"""The extraction must not depend on the number of worker processes, nor on the JSON decoder guard."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/mongodb-log-diagnostic/scripts"
sys.path.insert(0, str(SCRIPTS))

import extract_mongodb_log as xm  # noqa: E402
import query_shape_constants as qsc  # noqa: E402


def record(i, **attr):
    command = {"find": "orders", "filter": {"status": "A", "customerId": i, "n": {"$in": [1, i % 2]}}, "limit": 5, "$db": "shop",
               "$clusterTime": {"signature": {"keyId": 7654512125343170566}}}
    body = {"type": "command", "ns": f"shop.c{i % 3}", "appName": f"app{i % 4}", "command": command, "planSummary": "COLLSCAN",
            "queryHash": f"{i % 7:08X}", "keysExamined": i, "docsExamined": 2 * i, "nreturned": 1, "durationMillis": 100 + i % 900,
            "cpuNanos": 1000 + i, "storage": {"data": {"bytesRead": i}},
            "locks": {"Global": {"timeAcquiringMicros": {"r": i % 50}, "acquireWaitCount": {"r": 1}}}, **attr}
    return {"t": {"$date": f"2026-10-30T{i // 3600 % 24:02d}:{i // 60 % 60:02d}:{i % 60:02d}.{i % 1000:03d}Z"}, "s": "I", "c": "COMMAND",
            "id": 51803, "ctx": "c", "msg": "Slow query", "attr": body}


def sample_log(count=6000, **attr):
    lines = []
    for i in range(count):
        lines.append(json.dumps(record(i, **attr)))
        if i % 5 == 0:
            lines.append(json.dumps(record(i, type="update", command={"q": {"_id": "HOT" if i % 2 else i}, "u": {"$inc": {"n": 1}}}, writeConflicts=i % 9)))
        if i % 11 == 0:
            lines.append(json.dumps({"t": {"$date": f"2026-10-30T01:{i % 60:02d}:00.000Z"}, "s": "E", "c": "STORAGE", "id": 1, "msg": f"Operation failed {i}",
                                     "attr": {"error": {"code": 112, "codeName": "WriteConflict"}}}))
        if i % 1500 == 0:
            lines.append(json.dumps({"t": {"$date": "2026-10-30T02:00:00.000Z"}, "s": "I", "c": "REPL", "id": 21358, "msg": "Replica set state transition",
                                     "attr": {"newState": "PRIMARY", "oldState": "SECONDARY"}}))
            lines.extend(["not a log line", "", '{"t":'])
    return "\n".join(lines) + "\n"


def extract(text, workers):
    env = {**os.environ, "MONGODB_LOG_DIAG_EXTRACT_WORKERS": str(workers), "MONGODB_LOG_DIAG_EXTRACT_CHUNK_BYTES": "200000"}
    with tempfile.TemporaryDirectory() as tmp:
        log, out = Path(tmp) / "mongod.log", Path(tmp) / "out"
        log.write_text(text)
        run = subprocess.run([sys.executable, str(SCRIPTS / "extract_mongodb_log.py"), "--output", str(out), "--slow-ms", "100", "--no-compress", str(log)],
                             check=True, capture_output=True, text=True, env=env)
        return {p.name: p.read_bytes() for p in out.iterdir()}, run.stderr


class ParallelTests(unittest.TestCase):
    def test_same_output_for_any_worker_count(self):
        text = sample_log()
        serial, log = extract(text, 1)
        self.assertNotIn("Parallel extraction", log)
        for workers in (2, 3):
            parallel, log = extract(text, workers)
            self.assertIn(", 0 read serially", log)
            self.assertEqual(serial, parallel)

    def test_fractional_metrics_fall_back_to_the_serial_reader(self):
        text = sample_log(2000, cpuNanos=0.1)
        serial, _ = extract(text, 1)
        parallel, log = extract(text, 2)
        self.assertNotIn(", 0 read serially", log)
        self.assertEqual(serial, parallel)


class DecoderGuardTests(unittest.TestCase):
    def test_cluster_time_key_id_may_use_the_fast_decoder(self):
        self.assertTrue(xm._decodes_uint64(json.loads))
        old = xm._FAST_UINT64
        xm._FAST_UINT64 = True
        try:
            self.assertTrue(xm._fast_safe('{"keyId":7654512125343170566}'))
            for text in ('{"a":12345678901234567890}', '{"a":-9999999999999999999}', '{"a":1e999}', '{"a":NaN}', '{"a":"\\ud800"}', '{"a":"x\ty"}'):
                self.assertFalse(xm._fast_safe(text), text)
        finally:
            xm._FAST_UINT64 = old


class ConstantLiteralTests(unittest.TestCase):
    def test_group_without_constant_position_keeps_no_tracking_data(self):
        state = {}
        for i in range(3):
            qsc.track_literals(state, {"find": f"c{i}", "filter": {"a": i}}, (), ())
        self.assertFalse(state["literal_tracking"][1])


if __name__ == "__main__":
    unittest.main()
