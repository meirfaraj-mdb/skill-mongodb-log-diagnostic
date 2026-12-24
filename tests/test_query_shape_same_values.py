"""Parser 1.13: query-shape placeholders whose literal never changed in a slow group are shown as ``?(S)``."""

import gzip
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/mongodb-log-diagnostic/scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT))

import query_shape_constants as qsc  # noqa: E402

OPTIONS = frozenset({"$db", "limit", "batchSize"})
SENSITIVE = {"lsid"}

SLOW = ('{"t":{"$date":"2026-10-30T00:0%d:20.000Z"},"s":"I","c":"COMMAND","id":51803,"ctx":"conn1",'
        '"msg":"Slow query","attr":{"type":"command","ns":"shop.orders","appName":"api","command":{"find":"orders",'
        '"filter":{"status":"A","customerId":%d,"tags":{"$in":["x","y"]}},"limit":5,"$db":"shop","lsid":{"id":"s%d"}},'
        '"planSummary":"COLLSCAN","queryHash":"1234ABCD","keysExamined":0,"docsExamined":900,"nreturned":5,'
        '"durationMillis":300,"cpuNanos":1000}}')


def shape(command):
    """query_shape(keep_options=True) for the test commands (same rules as the extractor)."""
    def walk(value, depth):
        if isinstance(value, dict):
            return {k: (v if depth == 0 and k in OPTIONS else walk(v, depth + 1))
                    for k, v in value.items() if k not in SENSITIVE}
        if isinstance(value, list):
            return [walk(v, depth + 1) for v in value[:10]]
        return "?"
    return qsc.with_literals(walk(command, 0), command, OPTIONS, SENSITIVE)


def cmd(status, customer, tags=("x", "y")):
    return {"find": "orders", "filter": {"status": status, "customerId": customer, "tags": {"$in": list(tags)}},
            "limit": 5, "$db": "shop", "lsid": {"id": str(customer)}}


def group(*commands):
    state = {"sample_query_shape": None}
    for c in commands:
        s = shape(c)
        state["sample_query_shape"] = state["sample_query_shape"] or s
        qsc.track_group_literals(state, s)
    qsc.mark_group_literals([state])
    return state


class SameValueTrackingTest(unittest.TestCase):
    def test_constant_positions_are_marked(self):
        state = group(cmd("A", 1), cmd("A", 2), cmd("A", 3))
        s = state["sample_query_shape"]
        self.assertEqual(s["find"], "?(S)")
        self.assertEqual(s["filter"]["status"], "?(S)")
        self.assertEqual(s["filter"]["customerId"], "?")
        self.assertEqual(s["filter"]["tags"]["$in"], ["?(S)", "?(S)"])
        self.assertEqual((s["limit"], s["$db"]), (5, "shop"))  # options keep their values, never marked
        self.assertNotIn("lsid", s)
        self.assertNotIn("literal_tracking", state)  # no tracking data reaches the output
        self.assertIs(type(s), dict)

    def test_value_change_and_type_change_are_not_same(self):
        s = group(cmd("A", 1), cmd("B", 1))["sample_query_shape"]
        self.assertEqual(s["filter"]["status"], "?")
        self.assertEqual(s["filter"]["customerId"], "?(S)")
        s = group(cmd("1", 1), cmd(1, 1))["sample_query_shape"]  # "1" vs 1
        self.assertEqual(s["filter"]["status"], "?")

    def test_single_occurrence_is_never_marked(self):
        s = group(cmd("A", 1))["sample_query_shape"]
        self.assertEqual(s["filter"]["status"], "?")

    def test_position_missing_in_one_occurrence_is_not_same(self):
        s = group(cmd("A", 1, ("x", "y")), cmd("A", 2, ("x",)))["sample_query_shape"]
        self.assertEqual(s["filter"]["tags"]["$in"], ["?(S)", "?"])  # 2nd item absent from one occurrence

    def test_untracked_occurrence_disables_marking(self):
        state = {"sample_query_shape": shape(cmd("A", 1))}
        qsc.track_group_literals(state, state["sample_query_shape"])
        qsc.track_group_literals(state, None)  # e.g. legacy line without a command
        qsc.mark_group_literals([state])
        self.assertEqual(state["sample_query_shape"]["filter"]["status"], "?")

    def test_no_literal_or_digest_in_serialized_shape(self):
        s = group(cmd("SECRET-VALUE", 1), cmd("SECRET-VALUE", 2))["sample_query_shape"]
        text = json.dumps(s)
        self.assertNotIn("SECRET", text)
        self.assertIn('"?(S)"', text)


class AppendixRenderingTest(unittest.TestCase):
    def test_appendix_keeps_same_marker_and_explains_it(self):
        from agent.report_shape_mapping import append_reported_shapes
        s = group(cmd("A", 1), cmd("A", 2))["sample_query_shape"]
        ext = {"slow": {"operations": [{"query_hash": "1234ABCD", "namespace": "shop.orders",
                                        "sample_query_shape": s}]}}
        md = append_reported_shapes("# R\n\nhash 1234ABCD\n", ext)
        body = md.split("```json", 1)[1].split("```", 1)[0]
        self.assertIn('"status": "?(S)"', body)
        self.assertIn('"customerId": "?"', body)
        self.assertIn('"?(S) (2 values)"', body)  # constant $in list
        self.assertIn("`?(S)`: the literal had the same value in every logged occurrence", md)

    def test_appendix_without_marker_has_no_legend(self):
        from agent.report_shape_mapping import append_reported_shapes
        ext = {"slow": {"operations": [{"query_hash": "1234ABCD", "namespace": "shop.orders",
                                        "sample_query_shape": {"find": "?", "filter": {"a": "?"}}}]}}
        self.assertNotIn("`?(S)`", append_reported_shapes("# R\n\nhash 1234ABCD\n", ext))


class ExtractorEndToEndTest(unittest.TestCase):
    def test_extractor_marks_constant_literals(self):
        lines = "\n".join(SLOW % (i, 100 + i, i) for i in range(3)) + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "node-input.gz"
            log.write_bytes(gzip.compress(lines.encode()))
            out = Path(tmp) / "out"
            subprocess.run([sys.executable, str(SCRIPTS / "extract_mongodb_log.py"), "--output", str(out),
                            "--slow-ms", "100", str(log)], check=True, capture_output=True)
            data = json.loads(gzip.decompress((out / "extractionOccurence.json.gz").read_bytes()))
        op = data["slow"]["operations"][0]
        s = op["sample_query_shape"]
        self.assertEqual(op["count"], 3)
        self.assertEqual(s["find"], "?(S)")
        self.assertEqual(s["filter"]["status"], "?(S)")
        self.assertEqual(s["filter"]["customerId"], "?")
        self.assertEqual(s["$db"], "shop")
        self.assertEqual(data["schema_version"], "1.13")


if __name__ == "__main__":
    unittest.main()
