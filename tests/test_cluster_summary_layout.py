"""Cluster summary layout: executive summary + findings table (with Query hash) only; query shapes last."""
import json
import sys
import unittest
from pathlib import Path

from agent import finding_groups, notifications as n, query_shapes, report_stage, summary_links
from agent.common import Layout

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/report-pdf/scripts"))

HEADER = "| Priority | Key | Finding | Nodes | Query hash | Evidence | Impact | Recommended action | Confidence |"
SEP = "|---|---|---|---|---|---|---|---|---|"
ROW = ("| P1 | collscan-shop.orders | Unindexed query on `shop.orders` | node-a | `ABCDEF12` | 6,120 slow ops | "
       "Checkout latency | Validate an index with explain | High |")
MODEL = "\n".join([
    "## Executive summary", "", "- Checkout latency from an unindexed query.", "",
    "## Prioritized findings", "", HEADER, SEP, ROW, "",
    "## Software version compatibility", "", "MongoDB 8.0.4 on every node.", "",
    "## CVE review", "", "No match.", "",
    "## Resource and capacity review", "", "CPU 40%.", "", "```", "## not a heading", "```", ""])
REPORTS = [{"node": "node-a", "log_name": "mongodb", "report_md": "\n".join([
    "# Report", "", "### APPENDIX 3 — Reported query hashes and redacted query forms", "",
    "#### Log query hash `ABCDEF12` — `shop.orders`", "", "```json", '{"find":"orders","filter":{"s":"?"}}', "```", ""])}]


class Llm:
    def __init__(self, text):
        self.text = text

    def generate(self, system, user):
        return self.text


class SectionFilter(unittest.TestCase):
    def test_only_summary_and_findings_kept(self):
        out, dropped = report_stage._keep_summary_sections(MODEL)
        self.assertEqual(dropped, ["Software version compatibility", "CVE review", "Resource and capacity review"])
        self.assertIn("## Executive summary", out)
        self.assertIn(ROW, out)
        for gone in ("Software version", "CVE review", "Resource and capacity", "CPU 40%", "not a heading"):
            self.assertNotIn(gone, out)

    def test_without_findings_table_nothing_is_dropped(self):
        text = "## Executive summary\n\n- x\n\n## P1 findings\n\n- P1 slow query\n"
        self.assertEqual(report_stage._keep_summary_sections(text), (text, []))

    def test_prompt_asks_for_two_sections_and_the_hash_column(self):
        self.assertIn("exactly two sections", report_stage.CLUSTER_PROMPT)
        self.assertIn("no CVE review", report_stage.CLUSTER_PROMPT)
        self.assertIn("| Query hash |", report_stage.CLUSTER_PROMPT)

    def test_finish_cluster_summary_end_to_end(self):
        out = report_stage._finish_cluster_summary(Llm(MODEL), report_stage.CLUSTER_PROMPT, "Cluster `c`",
                                                   reports=REPORTS)
        self.assertNotIn("## CVE review", out)
        self.assertTrue(out.rstrip().endswith(query_shapes.END))
        self.assertIn('{"find":"orders","filter":{"s":"?"}}', out)


class QueryHashColumn(unittest.TestCase):
    def test_parsed_into_findings_identity_and_jira(self):
        item = n.parse_findings("\n".join(["## Prioritized findings", "", HEADER, SEP, ROW]), "cluster-summary")[0]
        self.assertEqual(item["query_hash"], "ABCDEF12")
        self.assertEqual(n.issue_identity(item), ("query shape", "abcdef12"))
        item = {**item, "fingerprint": "f", "origin": "cluster-summary"}
        s = {"environment": "prod", "cluster": "c", "group_name": "g", "group_id": "1"}
        desc = n._jira_description(item, s, "2026-10-30", {})
        self.assertIn("*Query hash:* ABCDEF12", desc)

    def test_key_hash_still_wins_over_column(self):
        item = {"key": "collscan-shop.orders-1a2b3c4d", "query_hash": "ABCDEF12", "finding": "", "evidence": ""}
        self.assertEqual(n.issue_identity(item), ("query shape", "1a2b3c4d"))

    def test_dash_means_no_query(self):
        row = "| P2 | auth-failures | Auth failures | node-a | - | 40 failures | Login errors | Fix the user | High |"
        item = n.parse_findings("\n".join([HEADER, SEP, row]), "cluster-summary")[0]
        self.assertEqual(item["query_hash"], "")
        self.assertNotEqual(n.issue_identity(item)[0], "query shape")

    def test_grouping_merges_one_hash_cell(self):
        row_b = ROW.replace("| node-a |", "| node-b |").replace("6,120", "4,310")
        out, merges = finding_groups.group_rows("\n".join([HEADER, SEP, ROW, row_b]) + "\n")
        self.assertEqual(len(merges), 1)
        row = [ln for ln in out.splitlines() if ln.startswith("| P1")][0]
        self.assertEqual(row.count("ABCDEF12"), 1)
        self.assertIn("node-a, node-b", row)


class Store:
    def __init__(self, items):
        self.items = items

    def exists(self, key):
        return key in self.items

    def get_text(self, key):
        return self.items[key]

    def put_text(self, key, value, content_type=None):
        self.items[key] = value
        return key


class EndSectionOrder(unittest.TestCase):
    def test_related_documents_rewrite_keeps_query_shapes_last(self):
        layout, day = Layout("p"), "2026-10-30"
        summary = report_stage._finish_cluster_summary(Llm(MODEL), report_stage.CLUSTER_PROMPT, "Cluster `c`",
                                                       reports=REPORTS)
        key = layout.cluster_report(day, "cluster-summary.md")
        store = Store({key: summary, layout.cluster_report(day, "manifest.json"):
                       json.dumps({"reports": [{"node": "node-a", "log_name": "mongodb"}]})})
        summary_links.update_related_documents(store, layout, day)
        text = store.items[key]
        self.assertLess(text.index("## Related documents"), text.index(query_shapes.HEADING))
        self.assertTrue(text.rstrip().endswith(query_shapes.END))
        summary_links.update_related_documents(store, layout, day)
        self.assertEqual(store.items[key], text)  # idempotent


class PdfColumnWidths(unittest.TestCase):
    def setUp(self):
        import report_pdf as rp
        if not rp.available():
            self.skipTest("reportlab not installed")
        self.rp = rp

    def widths(self, md):
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        table = next(b for b in self.rp.parse_blocks(md) if b["type"] == "table")
        r = self.rp.Renderer(A4[0] - 32 * mm, A4[1] - 36 * mm)
        return table["header"], r._col_widths(table["header"], table["rows"], 7.0), r.width

    def test_evidence_gets_the_widest_column_and_table_fills_frame(self):
        host = "atlas-abc123-shard-00-01.x1yz.mongodb.net, atlas-abc123-shard-00-02.x1yz.mongodb.net"
        ev = ("node-a: 6,120 slow ops, docsExamined/returned 48,000, max 9.8 s, keysExamined 0, COLLSCAN; "
              "node-b: 4,310, ratio 31,000; n-1 +240% [rule: slow_unindexed]")
        link = '[¹](../../atlas-abc123-shard-00-01/reports/mongodb/report.md#4-slow "node › 4. Slow queries")'
        row = (f"| P1 | slow-collscan-shop-orders-status | Unindexed query on shop.orders {link} | {host} | "
               f"`ABCDEF12` | {ev} | Checkout latency | Validate an index with explain | Medium |")
        header, widths, frame = self.widths("\n".join([HEADER, SEP] + [row] * 6))
        self.assertAlmostEqual(sum(widths), frame, places=3)
        evidence = widths[header.index("Evidence")]
        self.assertEqual(evidence, max(widths))
        # 9 columns: the bold header words alone need ~400 of the 505 pt; Evidence gets most of the rest.
        self.assertGreater(evidence, 0.23 * frame)
        self.assertGreater(evidence, 1.6 * widths[header.index("Nodes")])

    def test_extra_cells_do_not_add_headerless_columns(self):
        md = "| A | B |\n|---|---|\n| 1 | 2 | 3 |\n"
        table = next(b for b in self.rp.parse_blocks(md) if b["type"] == "table")
        self.assertEqual(table["header"], ["A", "B"])
        self.assertEqual(table["rows"], [["1", "2 | 3"]])


if __name__ == "__main__":
    unittest.main()
