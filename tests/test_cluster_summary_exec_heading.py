"""Cluster summary after "Trend alerts": the executive-summary check must not abort the report stage.

Regression: the run stopped right after the "Trend alerts status=..." log without a cluster summary.
The model followed the numbered headings of the node reports it reads ("## 1. Executive summary");
the strict check (only "#"/"## Executive summary") rejected both attempts and raised
"Cluster summary omitted its required executive summary", which the extract variant did not catch.
"""
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.modules.setdefault("agent.offline_cve", types.ModuleType("agent.offline_cve"))
_oc = sys.modules["agent.offline_cve"]
for _attr, _value in (("check", lambda payload, **kw: {"matches": []}), ("load_catalog", lambda: {}),
                      ("check_server", lambda p, **k: {"matches": [], "match_count": 0,
                                                        "status": "no_match_in_snapshot"})):
    if not hasattr(_oc, _attr):
        setattr(_oc, _attr, _value)

from agent import report_stage  # noqa: E402
from agent.common import Layout  # noqa: E402

DAY = "2026-12-07"
NODES = ["n0", "n1", "n2"]


class _Llm:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def generate(self, system, user):
        self.calls.append((system, user))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer if "Cluster `" in user else "# Node report\n\n## 1. Executive summary\n\nok\n"


class _Store:
    def __init__(self):
        self.data = {}

    def put_text(self, key, text, content_type=None):
        self.data[key] = text
        return self.uri(key)

    def get_text(self, key):
        return self.data[key]

    def exists(self, key):
        return key in self.data

    def uri(self, key):
        return f"gs://b/{key}"

    def list_keys(self, prefix):
        return [k for k in self.data if k.startswith(prefix)]


def finish(*answers, **kw):
    llm = _Llm(*answers)
    return report_stage._finish_cluster_summary(llm, report_stage.CLUSTER_PROMPT, "Cluster `c`", **kw), llm


class NormalizeExecutiveSummary(unittest.TestCase):
    def test_forms(self):
        cases = {
            "## Executive summary\n\nx": ("## Executive summary\n\nx", "exact"),
            "# Executive Summary\n\nx": ("# Executive Summary\n\nx", "exact"),
            "## 1. Executive summary\n\nx": ("## Executive summary\n\nx", "normalized"),
            "### Executive summary\n\nx": ("## Executive summary\n\nx", "normalized"),
            "## **Executive summary**\n\nx": ("## Executive summary\n\nx", "normalized"),
            "**Executive summary**\n\nx": ("## Executive summary\n\nx", "normalized"),
            "**Executive summary:** risks here\n\nx": ("## Executive summary\n\nrisks here\n\nx", "normalized"),
            "```markdown\n## 1. Executive summary\n\nx\n```": ("## Executive summary\n\nx", "normalized"),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(report_stage.normalize_executive_summary(text), expected)

    def test_title_before_the_summary_is_kept(self):
        text = "# Cluster c — 2026-12-07\n\n## 1. Executive summary\n\n- r\n\n## 2. P0\n"
        out, how = report_stage.normalize_executive_summary(text)
        self.assertEqual(how, "normalized")
        self.assertTrue(out.startswith("# Cluster c — 2026-12-07\n\n## Executive summary\n\n- r"))
        self.assertIn("## 2. P0", out)

    def test_missing(self):
        self.assertIsNone(report_stage.normalize_executive_summary("# Summary\n\nno heading")[1])
        # beyond the window, or in running text, it does not count
        self.assertIsNone(report_stage.normalize_executive_summary("x" * 5000 + "\n## Executive summary")[1])
        self.assertIsNone(report_stage.normalize_executive_summary("See the Executive summary below.")[1])

    def test_inner_code_blocks_are_not_unwrapped(self):
        text = "```js\ndb.c.find()\n```\n\n## Executive summary\n\nx\n\n```js\ndb.d.find()\n```"
        self.assertEqual(report_stage.normalize_executive_summary(text), (text, "exact"))


class FinishClusterSummary(unittest.TestCase):
    def test_numbered_heading_is_accepted_without_retry(self):
        out, llm = finish("## 1. Executive summary\n\n- risk\n\n## 2. Prioritized findings\n")
        self.assertEqual(len(llm.calls), 1)
        self.assertTrue(out.startswith("## Executive summary"))

    def test_missing_twice_adds_a_placeholder_instead_of_failing(self):
        with self.assertLogs("mongodb_log_agent", level="WARNING") as logs:
            out, llm = finish("# Cluster summary\n\n## Prioritized findings\n\n- P1 slow ops\n")
        self.assertEqual(len(llm.calls), 2)
        self.assertTrue(out.startswith("## Executive summary"))
        self.assertIn("- P1 slow ops", out)
        self.assertTrue(any("still has no executive summary" in line for line in logs.output))

    def test_strict_mode_keeps_the_former_error(self):
        with self.assertRaisesRegex(ValueError, "omitted its required executive summary"):
            finish("# Cluster summary\n\nno heading", require_exec_summary=True)

    def test_answer_is_logged_with_headings(self):
        with self.assertLogs("mongodb_log_agent", level="INFO") as logs:
            finish("## 1. Executive summary\n\nx\n\n## 2. P0\n")
        line = next(l for l in logs.output if "Cluster summary model answer" in l)
        self.assertIn("executive_summary=normalized", line)
        self.assertIn("## 2. P0", line)


class ReportStageAfterTrendAlerts(unittest.TestCase):
    def setUp(self):
        self.layout = Layout("atlas-logs")
        self.store = _Store()
        for h in NODES:
            self.store.put_text(self.layout.extract(DAY, h, "mongodb", "extractionOccurence.json"), "{}")
            self.store.put_text(self.layout.report(DAY, h, "mongodb", "report.md"), f"# Node {h}\n\nok")
        self.cfg = {"prefix": "atlas-logs", "cluster_name": "c", "expected_node_count": 3}

    def run_stage(self, llm, **cfg):
        with mock.patch.object(report_stage, "_trend_alerts", return_value=None), \
                mock.patch.object(report_stage, "summarize_query_stats", return_value=[]):
            return report_stage.run({**self.cfg, **cfg}, DAY, store=self.store, llm=llm, summary_only=True)

    def test_numbered_heading_writes_the_cluster_summary(self):
        with self.assertLogs("mongodb_log_agent", level="INFO") as logs:
            manifest = self.run_stage(_Llm("## 1. Executive summary\n\n- risk\n"))
        key = self.layout.cluster_report(DAY, "cluster-summary.md")
        self.assertEqual(manifest["cluster_summary"], self.store.uri(key))
        self.assertTrue(self.store.data[key].startswith("## Executive summary"))
        text = "\n".join(logs.output)
        for expected in ("Cluster summary prompt variant=extract", "Cluster summary model answer variant=extract",
                         "Cluster summary stored variant=extract"):
            self.assertIn(expected, text)

    def test_model_error_is_logged_with_its_step_and_still_fails_the_stage(self):
        llm = _Llm(RuntimeError("Gemini produced no report text"))
        with self.assertLogs("mongodb_log_agent", level="ERROR") as logs, \
                self.assertRaisesRegex(RuntimeError, "no report text"):
            self.run_stage(llm)
        line = next(l for l in logs.output if "Cluster summary (extract) failed" in l)
        self.assertIn("RuntimeError", line)
        self.assertIn("Gemini produced no report text", line)

    def test_both_keeps_the_node_report_variant_when_extract_fails(self):
        class Llm(_Llm):
            def generate(self, system, user):
                self.calls.append((system, user))
                if "SOURCE RESTRICTION" not in system:
                    raise TimeoutError("read timed out")
                return "## Executive summary\n\nfrom node reports"
        with self.assertLogs("mongodb_log_agent", level="ERROR"):
            manifest = self.run_stage(Llm("unused"), cluster_summary_source="both")
        self.assertIsNone(manifest["cluster_summary"])
        self.assertTrue(manifest["cluster_summary_from_node_reports"])
        self.assertIn("TimeoutError", manifest["cluster_summary_errors"]["extract"])

    def test_skip_reason_is_logged_when_disabled(self):
        with self.assertLogs("mongodb_log_agent", level="INFO") as logs, \
                self.assertRaisesRegex(RuntimeError, "disabled or failed"):  # summary_only: nothing else to do
            self.run_stage(_Llm("## Executive summary\n\nx"), cluster_summary=False)
        self.assertTrue(any("Cluster summary not generated: reason=cluster_summary_disabled" in l
                            for l in logs.output))

if __name__ == "__main__":
    unittest.main()
