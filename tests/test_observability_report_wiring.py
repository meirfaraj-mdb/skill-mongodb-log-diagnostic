"""Node report wiring of agent/observability_analysis: prompt document, deterministic tables, bounds."""
import json
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent import observability_analysis as oa
from agent import report_stage, skills
from agent.common import Layout
from agent.report_order import strip_numbers

ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-10-12"


class Store:
    def __init__(self, items=None):
        self.items = items or {}
        self.reads = []

    def exists(self, key):
        return key in self.items

    def get_text(self, key):
        self.reads.append(key)
        value = self.items[key]
        return value if isinstance(value, str) else json.dumps(value)

    def put_text(self, key, value, content_type=None):
        self.items[key] = value
        return key

    def list_keys(self, prefix):
        raise AssertionError("observability analysis must not list the bucket prefix")

    def uri(self, key):
        return "mock://" + key


def index_stats(names, ops=0):
    return {"retrievedAt": DAY + "T00:00:00Z", "collections": [
        {"namespace": "shop.c", "indexes": [{"name": n, "accesses": {"ops": ops, "since": "2025-01-01T00:00:00Z"}}
                                            for n in names]}]}


QUERY_STATS = {"data": [{"queryShapeHash": "abc", "namespace": "shop.c",
                         "metrics": {"execCount": 2, "totalExecMicros": {"sum": 2000}}}]}


def items_for(layout, **kinds):
    items = {layout.extract(DAY, "node", "mongodb", "extractionOccurence.json"): {"slow": {"operations": []}}}
    for kind, payload in kinds.items():
        items[layout.observability(DAY, "node", kind)] = payload
    return items


def run_report(store, layout, answer="# Report\n", config=None, max_chars=600000):
    llm = types.SimpleNamespace(generate=Mock(return_value=answer))
    with patch.object(skills, "diagnostic_skill_dir", return_value=ROOT / "skills/mongodb-log-diagnostic"), \
            patch.object(report_stage.offline_cve, "check", return_value={"matches": []}, create=True), \
            patch.object(report_stage.offline_cve, "check_server", create=True,
                         return_value={"matches": [], "match_count": 0, "status": "no_match_in_snapshot"}):
        result = report_stage.report_node(store, layout, llm, "system", DAY, "node", "mongodb", max_chars,
                                          config=config)
    return result, llm.generate.call_args.args[1]


class LoadEvidence(unittest.TestCase):
    def test_reads_only_previous_days_by_exact_key(self):
        layout = Layout("p")
        old = {"retrievedAt": "2026-10-11T00:00:00Z", "data": []}
        store = Store({layout.observability(DAY, "n", "query_stats"): QUERY_STATS,
                       layout.observability("2026-10-11", "n", "query_stats"): old,
                       layout.observability("2026-10-10", "n", "coll_stats"): {"retrievedAt": "x"},
                       layout.observability("2026-10-05", "n", "query_stats"): old,     # outside 2 days
                       layout.observability("2026-10-11", "other", "query_stats"): old,  # other node
                       layout.observability("2026-10-11", "n", "index_stats"): [1, 2]})  # no timestamp
        evidence, history, issues = oa.load_evidence(store, layout, DAY, "n")
        self.assertEqual(sorted(evidence), ["query_stats"])
        self.assertEqual(len(history["query_stats"]), 1)
        self.assertEqual(len(history["coll_stats"]), 1)
        self.assertEqual(issues, [{"kind": "index_stats", "day": "2026-10-11",
                                   "status": "historical_array_has_no_collection_timestamp"}])
        self.assertNotIn(layout.observability("2026-10-05", "n", "query_stats"), store.reads)


class Rendering(unittest.TestCase):
    def test_rows_capped_review_candidates_first_and_table_separated(self):
        stats = index_stats([f"used{i}" for i in range(5)], ops=7)
        stats["collections"][0]["indexes"].append({"name": "unused", "accesses": {"ops": 0, "since": "2025-01-01T00:00:00Z"}})
        md = oa.append_sections("# R", oa.build_analysis({"index_stats": stats}, {}, []), max_rows=3)
        table = md.split("## Index analysis")[1]
        self.assertLess(table.index("| shop.c | unused |"), table.index("| shop.c | used0 |"))
        self.assertIn("3 more index(es) not shown", md)
        self.assertNotIn("used4", md)

    def test_cluster_scope_note_and_blank_line_before_table(self):
        payload = dict(QUERY_STATS, scope="cluster")
        md = oa.append_sections("# R", oa.build_analysis({"query_stats": payload}, {}, []))
        self.assertIn("cluster-wide (copied to this node)", md)
        self.assertIn("\n\n| Namespace | Hash |", md)

    def test_prompt_view_is_bounded(self):
        analysis = oa.build_analysis({"index_stats": index_stats([f"i{n}" for n in range(80)])}, {}, [])
        view = oa.prompt_view(analysis)
        self.assertEqual(len(view["indexes"]), 60)
        self.assertEqual(view["omitted_from_prompt"], {"indexes": 20, "collections": 0})
        self.assertEqual(len(analysis["indexes"]), 80)  # the original is not modified

    def test_strip_sections(self):
        md = ("# R\n\n## Top 10 workload queries by total execution time\n\nx\n\n### sub\n\ny\n\n"
              "## Index review\n\nkeep\n\n```\n## Index analysis\n```\n\n## Index analysis\n\nz\n")
        out, removed = oa.strip_sections(md)
        self.assertEqual(removed, 2)  # Top 10 and the last Index analysis; not the one inside the code fence
        self.assertNotIn("\nx\n", out)
        self.assertNotIn("sub", out)
        self.assertIn("keep", out)
        self.assertIn("```\n## Index analysis\n```", out)
        self.assertNotIn("\nz\n", out)


class NodeReportWiring(unittest.TestCase):
    def test_tables_appended_prompt_doc_and_model_copy_replaced(self):
        layout = Layout("p")
        store = Store(items_for(layout, query_stats=QUERY_STATS, index_stats=index_stats(["a_1"])))
        answer = "# Report\n\n## Top 10 workload queries by total execution time\n\ninvented\n\n## Index review\n\nok\n"
        result, prompt = run_report(store, layout, answer)
        md = strip_numbers(result["report_md"])  # sections are numbered: "## 2. Title"
        self.assertIn('label="observability_analysis"', prompt)
        self.assertIn("Index review", prompt)  # NODE_PROMPT instructions
        self.assertEqual(md.count("## Top 10 workload queries by total execution time"), 1)
        self.assertNotIn("invented", md)
        self.assertIn("| shop.c | a_1 |", md)
        self.assertIn("## Index review\n\nok", md)
        self.assertLess(md.index("## Index analysis"), md.index("## APPENDIX"))

    def test_metrics_only_adds_nothing(self):
        layout = Layout("p")
        store = Store(items_for(layout, metrics={"measurements": []}))
        with patch.object(report_stage, "_load_metrics", return_value=None):
            result, prompt = run_report(store, layout)
        self.assertNotIn("observability_analysis", prompt)
        self.assertNotIn("## Observability evidence and coverage", result["report_md"])

    def test_disabled(self):
        layout = Layout("p")
        store = Store(items_for(layout, query_stats=QUERY_STATS))
        result, prompt = run_report(store, layout, config={"observability_analysis_enabled": False})
        self.assertNotIn("observability_analysis", prompt)
        self.assertNotIn("## Top 10 workload queries", result["report_md"])

    def test_analysis_error_never_blocks_the_report(self):
        layout = Layout("p")
        store = Store(items_for(layout, query_stats=QUERY_STATS))
        with patch.object(oa, "build_analysis", side_effect=RuntimeError("boom")):
            result, prompt = run_report(store, layout)
        self.assertNotIn("observability_analysis", prompt)
        self.assertTrue(result["report_md"].startswith("# Report"))

    def test_prompt_doc_dropped_under_budget_but_tables_kept(self):
        layout = Layout("p")
        big = index_stats([f"index_with_a_long_name_{n}" for n in range(400)])
        store = Store(items_for(layout, query_stats=QUERY_STATS, index_stats=big))
        result, prompt = run_report(store, layout, max_chars=12000)
        self.assertNotIn('label="observability_analysis"', prompt)
        self.assertIn("## Top 10 workload queries by total execution time", strip_numbers(result["report_md"]))
        self.assertIn("350 more index(es) not shown", result["report_md"])


if __name__ == "__main__":
    unittest.main()
