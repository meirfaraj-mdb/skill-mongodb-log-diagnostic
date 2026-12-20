"""Query shapes of the findings: APPENDIX 3 of the node reports -> cluster summary section and Jira issues."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent import notifications as n  # noqa: E402
from agent import query_shapes, report_stage  # noqa: E402
from agent.report_shape_mapping import append_reported_shapes  # noqa: E402
from tests.test_notifications import DAY, LAYOUT, SUMMARY, Store, cfg  # noqa: E402

QSI = "A" * 64
EXTRACT = {"slow": {"operations": [
    {"query_hash": "ABCDEF12", "namespace": "shop.orders",
     "sample_query_shape": {"find": "orders", "filter": {"status": "A", "sku": {"$in": ["x", "y", "z"]}},
                            "sort": {"ts": -1}, "$db": "shop", "maxTimeMS": 5000}},
    {"query_hash": "0BADF00D", "namespace": "shop.carts", "sample_query_shape": {"find": "carts"}}]}}
STATS = json.dumps({"scope": "cluster", "summaries": [{"key": {"queryShapeHash": QSI, "queryShape": {
    "cmdNs": {"db": "shop", "coll": "users"}, "command": "find", "filter": {"email": {"$eq": "?string"}}}}}]})


def node_report(node, extra=""):
    md = (f"# Node report {node}\n\n## Findings\n\nCOLLSCAN on `shop.orders` query hash ABCDEF12 and shape {QSI}."
          f"{extra}\n")
    return append_reported_shapes(md, EXTRACT, STATS)


REPORTS = [{"node": "node-0", "log_name": "mongodb.log", "report_md": node_report("node-0")},
           {"node": "node-1", "log_name": "mongodb.log", "report_md": node_report("node-1")}]


class ParseTest(unittest.TestCase):
    def test_collect_reads_appendix_3_and_merges_nodes(self):
        shapes = query_shapes.collect(REPORTS)
        self.assertEqual(set(shapes), {"ABCDEF12", QSI})  # 0BADF00D is not cited in the reports
        log = shapes["ABCDEF12"]
        self.assertEqual((log["kind"], log["namespace"], log["nodes"]), ("log", "shop.orders", ["node-0", "node-1"]))
        self.assertIn('"status": "?"', log["form"])
        self.assertIn('"? (3 values)"', log["form"])
        self.assertNotIn('"A"', log["form"])  # literals never copied
        self.assertIn("maxTimeMS: 5000", log["options"])
        self.assertEqual((shapes[QSI]["kind"], shapes[QSI]["scope"]), ("qsi", "cluster"))

    def test_section_lists_cited_hashes_only_and_is_idempotent(self):
        shapes = query_shapes.collect(REPORTS)
        summary = "## Executive summary\n\n- COLLSCAN hash abcdef12 (1,234 ops, 12345678 bytes).\n"
        out, listed = query_shapes.apply(summary, shapes)
        self.assertEqual(listed, 1)
        self.assertIn(query_shapes.HEADING, out)
        self.assertIn("#### Log query hash `ABCDEF12` — `shop.orders`", out)
        self.assertIn("*Nodes:* node-0, node-1", out)
        self.assertNotIn(QSI, out)
        again, _ = query_shapes.apply(out, shapes)
        self.assertEqual(again, out)
        self.assertEqual(query_shapes.parse(out)["ABCDEF12"]["form"], shapes["ABCDEF12"]["form"])

    def test_section_is_the_last_appendix(self):
        shapes = query_shapes.collect(REPORTS)
        summary = ("## Executive summary\n\n- hash ABCDEF12\n\n<!-- mldiag:related-documents -->\n"
                   "## Related documents\n<!-- /mldiag:related-documents -->\n\n<!-- mldiag:notification-previews -->\n"
                   "## Notification previews\n<!-- /mldiag:notification-previews -->\n")
        out, _ = query_shapes.apply(summary, shapes)
        self.assertLess(out.index("## Notification previews"), out.index(query_shapes.HEADING))
        self.assertTrue(out.rstrip().endswith(query_shapes.END))

    def test_move_last_after_rewritten_end_sections(self):
        shapes = query_shapes.collect(REPORTS)
        out, _ = query_shapes.apply("## Executive summary\n\n- hash ABCDEF12\n", shapes)
        out += "\n## Related documents\n\nx\n"  # an end section written behind it
        moved = query_shapes.move_last(out)
        self.assertLess(moved.index("## Related documents"), moved.index(query_shapes.HEADING))
        self.assertEqual(query_shapes.move_last(moved), moved)
        self.assertEqual(query_shapes.move_last("# no section\n"), "# no section\n")
        self.assertEqual(query_shapes.parse(moved)["ABCDEF12"]["form"], shapes["ABCDEF12"]["form"])

    def test_query_hash_column_drives_item_shapes(self):
        shapes = query_shapes.collect(REPORTS)
        item = {"query_hash": "ABCDEF12", "finding": "Slow query", "evidence": "6,120 ops"}
        self.assertEqual([e["hash"] for e in query_shapes.for_item(item, shapes)], ["ABCDEF12"])

    def test_no_cited_hash_no_section(self):
        out, listed = query_shapes.apply("## Executive summary\n\n- TLS warnings.\n", query_shapes.collect(REPORTS))
        self.assertEqual((listed, query_shapes.HEADING in out), (0, False))


class Llm:
    def __init__(self, answer):
        self.answer = answer

    def generate(self, system, user):
        return self.answer


class ClusterSummaryTest(unittest.TestCase):
    def test_cluster_summary_gets_the_query_shapes_of_its_findings(self):
        llm = Llm("## Executive summary\n\n- One risk.\n\n" + SUMMARY.split("## Prioritized findings", 1)[1]
                  .join(["## Prioritized findings", ""]))
        out = report_stage._finish_cluster_summary(llm, report_stage.CLUSTER_PROMPT, "Cluster `c0`",
                                                   reports=REPORTS)
        self.assertIn(query_shapes.HEADING, out)
        self.assertIn("#### Log query hash `ABCDEF12`", out)

    def test_internal_namespace_is_not_listed(self):
        extract = {"slow": {"operations": [{"query_hash": "ABCDEF12", "namespace": "local.oplog.rs",
                                            "sample_query_shape": {"find": "oplog.rs"}}]}}
        reports = [{"node": "n", "report_md": append_reported_shapes("hash ABCDEF12\n", extract)}]
        out = report_stage._add_query_shapes("## Executive summary\n\n- hash ABCDEF12\n", reports, "extract")
        self.assertNotIn(query_shapes.HEADING, out)


class JiraTest(unittest.TestCase):
    def store(self, summary):
        manifest = {"cluster_summary_source": "extract",
                    "reports": [{"node": r["node"], "log_name": r["log_name"]} for r in REPORTS]}
        items = {LAYOUT.cluster_report(DAY, "cluster-summary.md"): summary,
                 LAYOUT.cluster_report(DAY, "manifest.json"): json.dumps(manifest)}
        for r in REPORTS:
            items[LAYOUT.report(DAY, r["node"], r["log_name"], "report.md")] = r["report_md"]
        return Store(items)

    def fields(self, summary):
        store = self.store(summary)
        n.run(cfg(jira_mode="json"), DAY, store=store)
        body = json.loads(store.items[LAYOUT.cluster_report(DAY, n.JIRA_EXPORT_FILE)])
        return body["issueUpdates"][0]["fields"]

    def test_jira_issue_of_a_query_finding_has_its_shape(self):
        description = self.fields(SUMMARY)["description"]  # summary without the section: node reports used
        self.assertIn("h3. Query shape", description)
        self.assertIn("*Log query hash:* {{ABCDEF12}}", description)
        self.assertIn("{code:json}", description)
        self.assertIn('"status": "?"', description)
        self.assertLess(description.index("h3. Query shape"), description.index("h3. Reports"))

    def test_jira_uses_the_summary_section_first(self):
        shapes = query_shapes.collect(REPORTS)
        summary, _ = query_shapes.apply(SUMMARY, shapes)
        description = self.fields(summary)["description"]
        self.assertIn("*Nodes:* node-0, node-1", description)

    def test_non_query_finding_has_no_shape(self):
        summary = SUMMARY.replace("COLLSCAN on `shop.orders` query hash ABCDEF12", "Replication lag") \
            .replace("collscan-shop.orders-abcdef12", "repl-lag")
        self.assertNotIn("h3. Query shape", self.fields(summary)["description"])


if __name__ == "__main__":
    unittest.main()
