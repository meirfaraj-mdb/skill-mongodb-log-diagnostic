"""Cluster summary clarity: high-cost low-volume queries are not P3, P3 rows are shown as a count, every P0-P2
row has a concrete action, Slack titles of query findings carry the query hash, Jira tickets carry the
DBA-agent provenance label. All data is synthetic."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from agent import index_health  # noqa: E402
from agent import notifications as n  # noqa: E402
from agent import priority_rules as pr  # noqa: E402
from agent import report_stage  # noqa: E402
from agent import summary_findings as sf  # noqa: E402
from test_notifications import LAYOUT, base_store, cfg  # noqa: E402
from test_notifications import DAY as NDAY  # noqa: E402
from test_priority_rules import extraction, rules, slow  # noqa: E402
from test_slack_daily_message import DAY, settings, texts  # noqa: E402

GIB = 1024 ** 3
HEADER = ("| Priority | Key | Finding | Nodes | Query hash | Evidence | Impact | Recommended action | Confidence |\n"
          "|---|---|---|---|---|---|---|---|---|\n")
SUMMARY = ("# Cluster summary\n\n## Executive summary\n\n- Synthetic risks.\n\n## Prioritized findings\n\n" + HEADER +
           "| P1 | collscan-app.orders-aaaa1111 | COLLSCAN on `app.orders` | node-a | `AAAA1111` | 12,000 ops "
           "| latency | Review | High |\n"
           "| P3 | slow-app.items-bbbb2222 | Slow find on `app.items` | node-a | `BBBB2222` | 4 ops | none | watch | Low |\n"
           "| P2 | auth-failures-authenticationfailed | Authentication failures | node-b | - | 300 events | logins "
           "| - | High |\n"
           "| P3 | slow-app.carts-cccc3333 | Slow update on `app.carts` | node-b | `CCCC3333` | 2 ops | none | watch "
           "| Low |\n"
           "| P2 | tls-handshake | TLS handshake warnings | node-a | - | 12 | none | Rotate the client certificate "
           "of app-x | Medium |\n\n"
           "## Related documents\n\n- node reports\n")


def costly(count=40, cpu_s=None, read=None, docs_avg=None, qh="DDDD4444"):
    op = slow("app.events", count, 900, qh=qh, plan="COLLSCAN")
    if cpu_s is not None:
        op["cpuNanos"] = {"avg": cpu_s * 1e9 / count, "max": cpu_s * 1e9 / count, "total": cpu_s * 1e9}
    if read is not None:
        op["storageBytesRead"] = {"min": 0, "max": read / count, "avg": read / count, "total": read, "count": count}
    if docs_avg is not None:
        op["docs_examined"] = {"avg": docs_avg, "max": docs_avg}
    return op


class HighCostIsNotP3Test(unittest.TestCase):
    def setUp(self):
        self.rules = rules()

    def decision(self, op):
        return pr.evaluate(extraction([op]), self.rules)["slow_operations"][0]

    def test_cheap_low_volume_stays_p3(self):
        d = self.decision(costly(cpu_s=60, read=GIB, docs_avg=1000))
        self.assertEqual((d["rule"], d["priority"]), ("slow_low_volume", "P3"))

    def test_each_cost_signal_escalates_to_p2(self):
        for op, signal in ((costly(cpu_s=2 * 3600), "CPU 2h"), (costly(read=20 * GIB), "GiB read from disk"),
                           (costly(docs_avg=5_000_000), "200,000,000 docs examined")):
            d = self.decision(op)
            self.assertEqual((d["rule"], d["priority"], d["placement"]), ("slow_high_cost", "P2", pr.ISSUES))
            self.assertTrue(any(signal in s for s in d["cost_signals"]), d["cost_signals"])
            self.assertIn("not a P3 watch item", d["reason"])

    def test_volume_rules_still_come_first(self):
        d = self.decision(costly(count=12_000, cpu_s=10 * 3600))
        self.assertEqual(d["rule"], "slow_high_volume")

    def test_cluster_merge_adds_up_the_cost_of_one_query(self):
        node = pr.evaluate(extraction([costly(cpu_s=40 * 60)]), self.rules)  # 40 min of CPU on each node: P3
        self.assertEqual(node["slow_operations"][0]["priority"], "P3")
        merged = pr.merge_decisions([node, node], self.rules)["slow_operations"]
        self.assertEqual([(d["rule"], d["priority"], d["count"]) for d in merged], [("slow_high_cost", "P2", 80)])

    def test_prompt_and_row_correction(self):
        text = pr.render_prompt(self.rules)
        self.assertIn("Rule slow_high_cost:", text)
        self.assertIn(">= 1 h in total", text)
        self.assertIn(">= 10 GiB read from disk", text)
        report = ("| Priority | Finding | Evidence | Impact | Action | Confidence |\n|---|---|---|---|---|---|\n"
                  "| P3 | COLLSCAN on app.events hash DDDD4444 | 40 ops | CPU | Create index | High |\n")
        out, _ = pr.correct(report, pr.evaluate(extraction([costly(cpu_s=3 * 3600)]), self.rules), self.rules)
        self.assertIn("| P2 | COLLSCAN on app.events hash DDDD4444", out)


class P3CountTest(unittest.TestCase):
    def test_p3_rows_become_one_count_line(self):
        out, removed = sf.collapse_p3(SUMMARY)
        self.assertEqual(removed, 2)
        self.assertNotIn("BBBB2222", out)
        self.assertNotIn("CCCC3333", out)
        self.assertIn("**P3 (low urgency): 2 findings, not listed here.**", out)
        self.assertLess(out.index("TLS handshake"), out.index("P3 (low urgency)"))
        self.assertLess(out.index("P3 (low urgency)"), out.index("## Related documents"))
        self.assertEqual(sf.hidden_count(out), 2)
        self.assertEqual([f["priority"] for f in n.parse_findings(out, "cluster-summary.md")], ["P1", "P2", "P2"])

    def test_idempotent_and_adds_new_p3_rows(self):
        once, _ = sf.collapse_p3(SUMMARY)
        self.assertEqual(sf.collapse_p3(once), (once, 0))
        extra = once.replace("| P2 | tls-handshake", "| P3 | slow-app.x-eeee5555 | Slow x | node-a | `EEEE5555` | 1 "
                                                        "| none | watch | Low |\n| P2 | tls-handshake")
        twice, removed = sf.collapse_p3(extra)
        self.assertEqual(removed, 1)
        self.assertEqual(twice.count("mldiag:p3-count"), 1)
        self.assertIn("3 findings", twice)

    def test_only_p3_rows_leaves_a_placeholder_row(self):
        md = "## Prioritized findings\n\n" + HEADER + "| P3 | k | Slow y | n | `FFFF6666` | 1 | - | watch | Low |\n"
        out, removed = sf.collapse_p3(md)
        self.assertEqual(removed, 1)
        self.assertIn("| - | - | - | - | - | - | - | - | - |", out)
        self.assertEqual(n.parse_findings(out, "s"), [])

    def test_index_health_counts_its_p3_items_in_the_line(self):
        once, _ = sf.collapse_p3(SUMMARY)
        item = {"type": "unused", "priority": "P3", "key_id": "unused-index-app.items-old_1", "nodes": ["node-a"],
                "node_count": 2, "name": "old_1", "ns": "app.items", "days": 40, "unused_since": "2026-11-01T00:00:00Z",
                "size": 1024, "hidden": False, "confidence": "High", "key": [("old", 1)], "pending": None}
        agg = {"nodes": ["node-a", "node-b"], "missing": [], "items": [item]}
        s = index_health.settings({})
        out = index_health.apply_summary(once, agg, s)
        self.assertNotIn("| P3 | unused-index-app.items-old_1", out)
        self.assertIn("3 findings (2 from the node reports, 1 index-health item)", out)
        self.assertEqual(index_health.apply_summary(out, agg, s), out)
        # Without the count line (CLUSTER_SUMMARY_P3=rows) the index row is listed as before.
        self.assertIn("unused-index-app.items-old_1", index_health.apply_summary(SUMMARY, agg, s).split("## Index")[0])

    def test_p3_rows_are_kept_when_listed_or_notified(self):
        self.assertIsNone(sf.keep_p3_rows({}))
        self.assertEqual(sf.keep_p3_rows({"cluster_summary_p3": "rows"}), "CLUSTER_SUMMARY_P3=rows")
        self.assertEqual(sf.keep_p3_rows(cfg(jira_mode="json", jira_priorities="P0,P3")),
                         "Jira notifications include P3")
        self.assertIsNone(sf.keep_p3_rows(cfg(jira_mode="off", jira_priorities="P3")))

    def test_finish_cluster_summary_counts_p3_before_the_query_shapes(self):
        class Llm:
            def generate(self, system, user):
                return SUMMARY.split("## Related documents")[0]
        out = report_stage._finish_cluster_summary(Llm(), report_stage.CLUSTER_PROMPT, "Cluster `c`", p3_count=True)
        self.assertIn("P3 (low urgency): 2 findings", out)
        self.assertNotIn("BBBB2222", out)
        kept = report_stage._finish_cluster_summary(Llm(), report_stage.CLUSTER_PROMPT, "Cluster `c`")
        self.assertIn("BBBB2222", kept)
        self.assertIn("Never list P3", report_stage.CLUSTER_PROMPT)


class ClearActionTest(unittest.TestCase):
    def test_vague_or_empty_actions_get_a_concrete_default(self):
        out, fixes = sf.ensure_actions(SUMMARY)
        self.assertEqual([(f["priority"], f["kind"], f["was"]) for f in fixes],
                         [("P1", "collscan", "Review"), ("P2", "auth", "-")])
        rows = {f["key"]: f["action"] for f in n.parse_findings(out, "s")}
        self.assertTrue(rows["collscan-app.orders-aaaa1111"].startswith("Run explain("))
        self.assertTrue(rows["auth-failures-authenticationfailed"].startswith("Identify the client application"))
        self.assertEqual(rows["tls-handshake"], "Rotate the client certificate of app-x")  # concrete: kept
        self.assertEqual(rows["slow-app.items-bbbb2222"], "watch")  # P3: untouched
        self.assertEqual(sf.ensure_actions(out), (out, []))

    def test_slow_query_metrics_do_not_choose_the_action(self):
        evidence = "Query targeting: 1 docs examined per returned doc; Storage: avg 1 MiB; CPU: 2 s total"
        self.assertEqual(sf.default_action("slow-query-app.x Slow point updates", evidence)[0], "slow-query")
        self.assertEqual(sf.default_action("key-1 Unusual pattern", evidence)[0], "other")
        self.assertEqual(sf.default_action("key-1 Unusual pattern", "300 AuthenticationFailed")[0], "auth")

    def test_vague_detection(self):
        for text in ("", "-", "TBD", "See node report", "Monitor", "Investigate index", "**Review**"):
            self.assertTrue(sf._vague(text), text)
        for text in ("Create index { a: 1 } on app.orders", "Rotate credentials of the failing client"):
            self.assertFalse(sf._vague(text), text)

    def test_prompt_asks_for_concrete_actions(self):
        self.assertIn("never only 'Review', 'Monitor', 'Investigate'", n.TABLE_INSTRUCTIONS)


class SlackQueryHashTest(unittest.TestCase):
    FINDINGS = [
        {"priority": "P1", "finding": "Slow aggregation on app.orders", "query_hash": "`ab12cd34`", "fingerprint": "q"},
        {"priority": "P1", "finding": "COLLSCAN on app.items (hash 9F8E7D6C)", "query_hash": "`9F8E7D6C`",
         "fingerprint": "r"},
        {"priority": "P0", "finding": "Election storm on rs0", "query_hash": "-", "fingerprint": "s"},
        {"priority": "P1", "finding": "Slow find on app.carts", "query_hash": "-",
         "key": "slow-query-app.carts-0a1b2c3d", "fingerprint": "t"},
    ]

    def lines(self, findings):
        return [t for kind, t in texts(n.slack_message(settings(), DAY, findings)) if kind == "section"]

    def test_query_titles_carry_the_hash(self):
        text = "\n".join(self.lines(self.FINDINGS))
        self.assertIn("Slow aggregation on app.orders — query hash `AB12CD34`", text)
        self.assertIn("COLLSCAN on app.items (hash 9F8E7D6C)\n", text + "\n")  # already in the title: not repeated
        self.assertNotIn("9F8E7D6C`", text)
        self.assertIn("Slow find on app.carts — query hash `0A1B2C3D`", text)  # from the Key
        self.assertRegex(text, r"Election storm on rs0 - no Jira ticket")  # not a query: no hash

    def test_query_hashes_helper(self):
        self.assertEqual(n.query_hashes({"query_hash": "`AAAA1111`, `BBBB2222`"}), ["AAAA1111", "BBBB2222"])
        self.assertEqual(n.query_hashes({"query_hash": "-", "evidence": "12345678 ops"}), [])
        self.assertEqual(n.query_hashes({"key": "unused-index-app.x-abcdef12"}), [])

    def test_counts_include_the_p3_count_line(self):
        findings = n.Findings([{"priority": "P1", "finding": "x"}], {"P3": 47})
        joined = "\n".join(self.lines(findings))
        self.assertIn("Low: Required to examine &amp; Prioritize (P3) - 47", joined)
        self.assertIn("High: Warning(P1) - 1", "\n".join(t for _, t in texts(n.slack_message(settings(), DAY, findings))))

    def test_collect_findings_reads_the_count_line(self):
        summary, _ = sf.collapse_p3(SUMMARY)
        found, used = n.collect_findings(base_store(summary), LAYOUT, NDAY, n.settings(cfg()))
        self.assertEqual(used, ["cluster-summary.md"])
        self.assertEqual(n.finding_counts(found)["P3"], 2)


class JiraProvenanceLabelTest(unittest.TestCase):
    def test_tickets_carry_the_dba_agent_label(self):
        store = base_store()
        n.run(cfg(jira_mode="json"), NDAY, store=store)
        body = json.loads(store.items[LAYOUT.cluster_report(NDAY, n.JIRA_EXPORT_FILE)])
        labels = body["issueUpdates"][0]["fields"]["labels"]
        self.assertIn("DBA-agent", labels)
        self.assertIn(n.AGENT_LABEL, labels)  # dedupe search label unchanged
        self.assertFalse(any(" " in lb for lb in labels))

    def test_label_with_a_space_is_rejected(self):
        with self.assertRaises(ValueError):
            n.settings(cfg(jira_mode="json", jira_labels="DBA agent"))


if __name__ == "__main__":
    unittest.main()
