"""Parser 1.10 trend buckets (slow CPU / disk per bucket + top 3 query hashes) and the APPENDIX 4 graph."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import report_shape_mapping as rsm  # noqa: E402
from agent import skills  # noqa: E402

EXTRACTOR = ROOT / "skills/mongodb-log-diagnostic/scripts/extract_mongodb_log.py"
tg = skills.load_skill_module("log-trend-graphs", "trend_graphs")


def slow_line(ts, qh, ns, cpu, read=0, write=0):
    attr = {"type": "command", "ns": ns, "command": {"find": ns.split(".")[1], "filter": {"a": 1}, "$db": ns.split(".")[0]},
            "planSummary": "IXSCAN", "durationMillis": 1500, "cpuNanos": cpu, "queryHash": qh,
            "docsExamined": 10, "nreturned": 1}
    data = {k: v for k, v in (("bytesRead", read), ("bytesWritten", write)) if v}
    if data:
        attr["storage"] = {"data": data}
    return json.dumps({"t": {"$date": ts}, "s": "I", "c": "COMMAND", "id": 51803, "ctx": "c", "msg": "Slow query",
                       "attr": attr})


def extract(lines):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "in.json").write_text("\n".join(lines) + "\n")
        subprocess.run([sys.executable, str(EXTRACTOR), "--output", str(tmp / "out"), "--slow-ms", "1000",
                        str(tmp / "in.json")], check=True, capture_output=True)
        return json.loads((tmp / "out/extractionOccurence.json").read_text())


LINES = [
    slow_line("2026-12-01T10:05:00Z", "AAAA1111", "shop.orders", 5_000_000_000, read=10_000_000),
    slow_line("2026-12-01T10:15:00Z", "AAAA1111", "shop.orders", 4_000_000_000, read=2_000_000),
    slow_line("2026-12-01T10:25:00Z", "BBBB2222", "shop.items", 8_000_000_000, write=3_000_000),
    slow_line("2026-12-01T10:35:00Z", "CCCC3333", "shop.users", 1_000_000_000),
    slow_line("2026-12-01T10:45:00Z", "DDDD4444", "shop.carts", 2_000_000_000),
    slow_line("2026-12-01T10:50:00Z", "EEEE5555", "admin.system.users", 7_000_000_000, read=50_000_000),
    slow_line("2026-12-01T11:05:00Z", "BBBB2222", "shop.items", 1_000_000_000),
]


class ExtractorTrendBuckets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = extract(LINES)
        cls.buckets = {b["bucket_start"]: b for b in cls.payload["trends"]}

    def test_version(self):
        self.assertEqual(self.payload["metadata"]["parser_version"], "1.10")

    def test_totals_are_exact(self):
        b = self.buckets["2026-12-01T10:00:00Z"]
        self.assertEqual(b["slow_cpu_nanos_total"], 27_000_000_000)
        self.assertEqual(b["slow_storage_bytes_read_total"], 62_000_000)
        self.assertEqual(b["slow_storage_bytes_written_total"], 3_000_000)
        self.assertEqual(b["slow_operations"], 6)

    def test_top_three_per_metric(self):
        b = self.buckets["2026-12-01T10:00:00Z"]
        self.assertEqual([(h["query_hash"], h["cpu_nanos"], h["count"]) for h in b["top_cpu_query_hashes"]],
                         [("AAAA1111", 9_000_000_000, 2), ("BBBB2222", 8_000_000_000, 1),
                          ("EEEE5555", 7_000_000_000, 1)])
        self.assertEqual([h["query_hash"] for h in b["top_disk_read_query_hashes"]], ["EEEE5555", "AAAA1111"])
        self.assertEqual(b["top_disk_write_query_hashes"],
                         [{"bytes_written": 3_000_000, "count": 1, "namespace": "shop.items", "query_hash": "BBBB2222"}])

    def test_zero_fields_absent(self):
        b = self.buckets["2026-12-01T11:00:00Z"]
        self.assertEqual(b["slow_cpu_nanos_total"], 1_000_000_000)
        for key in ("slow_storage_bytes_read_total", "top_disk_read_query_hashes", "top_disk_write_query_hashes",
                    "top_query_hashes_capped_ops"):
            self.assertNotIn(key, b)

    def test_hash_table_cap_keeps_totals(self):
        lines = [slow_line(f"2026-12-01T09:{i % 60:02d}:{i // 60:02d}Z", f"{i:08X}", "shop.orders", 1_000_000)
                 for i in range(8)]
        with patch.dict("os.environ", {}):
            mod = skills.load_skill_module("mongodb-log-diagnostic", "extract_mongodb_log")
        with patch.object(mod, "TREND_MAX_HASHES_PER_BUCKET", 5):
            summary = mod.StreamingSummary(1000, 60)
            for line in lines:
                event, _, error, slow = mod.parse_record(line, 1000)
                summary.add(event, error, slow)
            b = summary.finish()["trends"][0]
        self.assertEqual(b["slow_cpu_nanos_total"], 8_000_000)
        self.assertEqual(b["top_query_hashes_capped_ops"], 3)
        self.assertEqual(len(b["top_cpu_query_hashes"]), 3)


class TrendGraphSkill(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = extract(LINES)

    def test_plan_hides_system_namespaces_and_keeps_their_cost_in_rest(self):
        p = tg.plan(self.payload)
        self.assertEqual(p["status"], "ok")
        b = p["buckets"][0]
        self.assertNotIn("EEEE5555", [e["query_hash"] for e in b["top"]["cpu"]])
        self.assertEqual(b["totals"]["cpu"], 27_000_000_000)
        self.assertEqual(b["rest"]["cpu"], 27_000_000_000 - 9_000_000_000 - 8_000_000_000)
        self.assertEqual(b["rest"]["read"], 50_000_000)
        self.assertNotIn("admin.system.users", json.dumps(p))

    def test_same_colour_for_a_hash_everywhere(self):
        p = tg.plan(self.payload)
        ids = {e["id"] for b in p["buckets"] for k in p["metrics"] for e in b["top"][k]}
        self.assertTrue(ids <= set(p["colours"]))
        self.assertEqual(len(set(p["colours"].values())), len(p["colours"]))

    def test_appendix_rendered_with_tables(self):
        out = tg.build_appendix(self.payload, "Node n1")
        self.assertEqual(out["status"], "rendered", out.get("reason"))
        md = out["markdown"]
        self.assertIn("![Node n1 — hourly slow-operation trends](data:image/png;base64,", md)
        self.assertIn("| 10:00 | 6 | 27.0 s — `AAAA1111` 33% |", md)
        self.assertIn("#### Query hashes in the graph", md)
        self.assertNotIn("EEEE5555", md)
        self.assertNotIn("admin.", md)

    def test_tables_only_without_matplotlib(self):
        with patch.object(tg, "render_png", side_effect=ImportError("no matplotlib")):
            out = tg.build_appendix(self.payload, "Node n1")
        self.assertEqual(out["status"], "tables_only")
        self.assertIn("Graph not available: matplotlib is not installed", out["markdown"])
        self.assertNotIn("data:image", out["markdown"])
        self.assertIn("#### Top query hash per bucket", out["markdown"])

    def test_old_parser_asks_to_reextract(self):
        old = {"metadata": {"parser_version": "1.9"}, "trends": [{"bucket_start": "2026-12-01T10:00:00Z",
                                                                  "slow_operations": 4}]}
        out = tg.build_appendix(old, "Node n1")
        self.assertEqual(out["status"], "not_extracted")
        self.assertIn("parser 1.9", out["markdown"])
        self.assertIn("parser 1.10", out["markdown"])

    def test_no_slow_cost_no_appendix(self):
        empty = {"metadata": {"parser_version": "1.10"}, "trends": [{"bucket_start": "2026-12-01T10:00:00Z",
                                                                    "errors": 2}]}
        self.assertEqual(tg.build_appendix(empty, "Node n1"), {"status": "no_data", "markdown": None, "reason": None})

    def test_cli_writes_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "x.json").write_text(json.dumps(self.payload))
            subprocess.run([sys.executable, str(ROOT / "skills/log-trend-graphs/scripts/trend_graphs.py"),
                            str(tmp / "x.json"), "--png", str(tmp / "g.png"), "--md", str(tmp / "a.md")],
                           check=True, capture_output=True)
            self.assertEqual((tmp / "g.png").read_bytes()[:4], b"\x89PNG")
            self.assertIn("data:image/png;base64,", (tmp / "a.md").read_text())


class ReportAppendix4(unittest.TestCase):
    def test_order_after_appendix_3_and_idempotent(self):
        md = "# Report\n\n## APPENDIX\n\n" + rsm.SHAPES_HEADING + "\n\nforms\n"
        md = rsm.append_metrics_appendix(md, "graphs")
        md = rsm.append_trend_appendix(md, "trend body")
        order = [md.index(h) for h in (rsm.METRICS_HEADING, rsm.SHAPES_HEADING, rsm.TRENDS_HEADING)]
        self.assertEqual(order, sorted(order))
        self.assertEqual(rsm.append_trend_appendix(md, "again"), md)
        md2 = rsm.append_trend_appendix("# R\n\nbody\n", "trend body")
        md2 = rsm.append_advisor_appendix(md2, "advisor")
        self.assertLess(md2.index(rsm.ADVISOR_HEADING), md2.index(rsm.TRENDS_HEADING))

    def test_report_stage_adds_appendix_4(self):
        from agent import report_stage as rs
        md = rs._add_appendices("# Report\n\nbody\n", None, None, "2026-12-01", "n1", None,
                                {"advisor_appendix_enabled": False}, extract=extract(LINES))
        self.assertIn(rsm.TRENDS_HEADING, md)
        self.assertIn("data:image/png;base64,", md)
        self.assertNotIn("data:image", rs._without_embedded_images(md))
        off = rs._add_appendices("# Report\n", None, None, "d", "n1", None,
                                 {"advisor_appendix_enabled": False, "trend_graphs_enabled": False},
                                 extract=extract(LINES))
        self.assertNotIn(rsm.TRENDS_HEADING, off)

    def test_missing_skill_warns_and_report_continues(self):
        from agent import report_stage as rs
        with patch.object(skills, "load_skill_module", side_effect=FileNotFoundError("Skill script not found")), \
                self.assertLogs("mongodb_log_agent", level="WARNING") as logs:
            self.assertIsNone(rs._trend_appendix({"trends": []}, "n1"))
        self.assertIn("log-trend-graphs skill not loadable", logs.output[0])


if __name__ == "__main__":
    unittest.main()
