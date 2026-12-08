"""Report priority rules: change-stream COLLSCAN, slow-op volume bands, auth-failure bands."""
import unittest
from pathlib import Path

from agent import priority_rules as pr

RULES_FILE = Path(__file__).resolve().parents[1] / "skills/mongodb-log-diagnostic/references/priority-rules.json"


def rules():
    return pr.load_rules({"priority_rules_file": str(RULES_FILE)})


def rules_with_appendix_band():
    """Shipped rules plus an appendix_only auth band (< 100), to keep testing the suppression mechanism."""
    r = rules()
    r["rules"]["auth_failures"]["bands"] = [{"lt": 100, "placement": "appendix_only"},
                                            {"lt": 1000, "priority": "P3", "placement": "issues_and_actions"},
                                            {"lt": 5000, "priority": "P2", "placement": "issues_and_actions"},
                                            {"priority": "P1", "placement": "issues_and_actions"}]
    pr.validate_rules(r)
    return r


def slow(ns, count, avg, mx=None, docs=None, qh="ABCD1234", cs=False, plan="IXSCAN { a: 1 }"):
    shape = {"aggregate": "?", "pipeline": [{"$changeStream": {}}]} if cs else {"find": "?", "filter": {"a": "?"}}
    return {"namespace": ns, "plan_summary": "COLLSCAN" if cs else plan, "query_hash": qh, "count": count,
            "duration_ms": {"min": avg, "median": avg, "max": mx or avg, "avg": avg},
            "docs_examined": {"max": docs} if docs is not None else None, "sample_query_shape": shape}


def auth_group(count, msg):
    return {"fingerprint": msg[:6], "count": count, "sample_message": msg, "message_samples": [msg]}


def extraction(ops=(), groups=()):
    return {"metadata": {"time_range": {"first": "2026-10-24T00:00:00Z", "last": "2026-10-24T23:59:00Z"}},
            "slow": {"operations": list(ops), "global_stats": {"change_stream_count": 0}},
            "error_scan": {"groups": list(groups)}}


class RuleEvaluationTest(unittest.TestCase):
    def setUp(self):
        self.rules = rules()

    def test_short_change_stream_is_analysis_only(self):
        d = pr.evaluate(extraction([slow("app.orders", 5000, 1500, mx=4000, docs=20000, cs=True)]), self.rules)
        self.assertEqual(d["slow_operations"][0]["placement"], pr.ANALYSIS_ONLY)
        self.assertIsNone(d["slow_operations"][0]["priority"])

    def test_long_change_stream_is_p3(self):
        for kwargs in ({"mx": 90000}, {"mx": 2000, "docs": 5_000_000}):
            d = pr.evaluate(extraction([slow("app.orders", 3, 1500, cs=True, **kwargs)]), self.rules)
            self.assertEqual((d["slow_operations"][0]["placement"], d["slow_operations"][0]["priority"]),
                             (pr.ISSUES, "P3"))

    def test_cluster_wide_change_stream_on_admin_is_kept(self):
        d = pr.evaluate(extraction([slow("admin.$cmd.aggregate", 3, 1500, mx=90000, cs=True)]), self.rules)
        self.assertEqual(d["slow_operations"][0]["rule"], "change_stream_collscan")
        d = pr.evaluate(extraction([slow("admin.system.users", 3, 1500)]), self.rules)
        self.assertEqual(d["slow_operations"], [])

    def test_low_volume_slow_is_p3_and_kept(self):
        d = pr.evaluate(extraction([slow("app.users", 999, 3000)]), self.rules)  # ~0.83 h
        s = d["slow_operations"][0]
        self.assertEqual((s["placement"], s["priority"]), (pr.ISSUES, "P3"))
        self.assertEqual(s["estimated_total_duration_ms"], 2_997_000)

    def test_slow_thresholds_are_strict(self):
        for count, avg in ((999, 3700), (500, 7200)):  # total >= 1 h below the medium-volume count
            d = pr.evaluate(extraction([slow("app.users", count, avg)]), self.rules)
            self.assertEqual(d["slow_operations"][0]["placement"], pr.NO_CAP)

    def test_slow_volume_bands(self):
        cases = {999: ("slow_low_volume", "P3"), 1000: ("slow_medium_volume", "P2"),
                 9999: ("slow_medium_volume", "P2"), 10_000: ("slow_high_volume", "P1"),
                 250_000: ("slow_high_volume", "P1")}
        for count, expected in cases.items():
            s = pr.evaluate(extraction([slow("app.users", count, 1)]), self.rules)["slow_operations"][0]
            self.assertEqual((s["rule"], s["priority"]), expected, count)
            self.assertEqual(s["placement"], pr.ISSUES)

    def test_medium_volume_ignores_total_duration(self):
        s = pr.evaluate(extraction([slow("app.users", 1500, 60_000)]), self.rules)["slow_operations"][0]
        self.assertEqual((s["rule"], s["priority"]), ("slow_medium_volume", "P2"))

    def test_new_low_volume_group_is_watch_item(self):
        op = slow("app.users", 10, 2000)
        diffs = [{"label": "n-1", "slow_operation_groups": [{"key": pr._slow_key(op), "label": "new"}]}]
        d = pr.evaluate(extraction([op]), self.rules, diffs)
        self.assertTrue(d["slow_operations"][0]["watch"])
        self.assertEqual(d["slow_operations"][0]["trend"], {"n-1": "new"})

    def test_auth_bands(self):
        cases = {2: (pr.ISSUES, "P3"), 99: (pr.ISSUES, "P3"), 100: (pr.ISSUES, "P2"),
                 19_999: (pr.ISSUES, "P2"), 20_000: (pr.ISSUES, "P1"), 100_000: (pr.ISSUES, "P1"),
                 100_001: (pr.ISSUES, "P0")}
        for count, expected in cases.items():
            groups = [auth_group(count - count // 2, "Authentication failed"),
                      auth_group(count // 2, "Failed to authenticate")]  # summed across groups
            d = pr.evaluate(extraction(groups=groups), self.rules)
            a = d["auth_failures"][0]
            self.assertEqual((a["type"], a["count"]), ("authentication", count))
            self.assertEqual((a["placement"], a["priority"]), expected, count)

    def test_authorization_counted_separately(self):
        groups = [auth_group(50, "Authentication failed"), auth_group(1200, "Checking authorization failed")]
        d = {a["type"]: a for a in pr.evaluate(extraction(groups=groups), self.rules)["auth_failures"]}
        self.assertEqual((d["authentication"]["placement"], d["authentication"]["priority"]), (pr.ISSUES, "P3"))
        self.assertEqual(d["authorization"]["priority"], "P2")

    def test_auth_by_code_name(self):
        g = {"fingerprint": "x", "count": 150, "sample_message": "Command failed",
             "operation_details": {"error_code_names": ["Unauthorized"]}}
        self.assertEqual(pr.evaluate(extraction(groups=[g]), self.rules)["auth_failures"][0]["type"], "authorization")


class EnforcementTest(unittest.TestCase):
    def setUp(self):
        self.rules = rules_with_appendix_band()

    REPORT = "\n".join([
        "## 3. Prioritized findings", "",
        "| Priority | Finding | Evidence | Impact | Recommended resolution | Confidence |",
        "|---|---|---|---|---|---|",
        "| P1 | Authentication failures | 42 events | Login errors | Check users | High |",
        "| P2 | Change stream COLLSCAN on app.orders | 5000 getMore | CPU | Add index | Low |",
        "| P3 | Slow find app.users ABCD1234 | 999 ops [rule: slow_low_volume] | Low | Watch | Medium |",
        "", "## 7. Recommended execution order", "",
        "1. Review authentication failures for the reporting user.",
        "   Validate next day's count.",
        "2. Investigate change stream scans on app.orders.",
        "3. Watch app.users ABCD1234 after the next release.", "",
        "## Evidence appendix", "", "- Authentication failed: 42 events.", ""])

    def decisions(self):
        ops = [slow("app.orders", 5000, 1500, mx=4000, cs=True), slow("app.users", 999, 3000)]
        return pr.evaluate(extraction(ops, [auth_group(42, "Authentication failed")]), self.rules)

    def test_enforce_drops_suppressed_rows_and_actions(self):
        out, removed = pr.enforce(self.REPORT, self.decisions(), self.rules)
        self.assertEqual(removed, 4)
        self.assertNotIn("| P1 | Authentication", out)
        self.assertNotIn("Change stream COLLSCAN", out)
        self.assertNotIn("Validate next day's count", out)
        self.assertIn("| P3 | Slow find app.users", out)
        self.assertIn("3. Watch app.users", out)
        self.assertIn("- Authentication failed: 42 events.", out)  # appendix kept

    def test_shipped_rules_keep_42_auth_failures_as_p3(self):
        shipped = rules()
        ops = [slow("app.orders", 5000, 1500, mx=4000, cs=True), slow("app.users", 999, 3000)]
        d = pr.evaluate(extraction(ops, [auth_group(42, "Authentication failed")]), shipped)
        out, res = pr.apply(self.REPORT, d, shipped)
        self.assertIn("| P3 | Authentication failures | 42 events", out)
        self.assertNotIn("Change stream COLLSCAN", out)
        self.assertEqual(res["removed"], 2)

    def test_long_change_stream_row_is_kept(self):
        d = pr.evaluate(extraction([slow("app.orders", 3, 1500, mx=90000, cs=True)]), self.rules)
        out, _ = pr.enforce(self.REPORT, d, self.rules)
        self.assertIn("Change stream COLLSCAN on app.orders", out)

    def test_no_detected_change_stream_does_not_drop(self):
        out, _ = pr.enforce(self.REPORT, pr.evaluate(extraction(), self.rules), self.rules)
        self.assertIn("Change stream COLLSCAN on app.orders", out)

    def test_audit_flags_wrong_priority(self):
        report = self.REPORT.replace("| P3 | Slow find", "| P1 | Slow find")
        warnings = pr.audit(report, self.decisions(), self.rules)
        self.assertTrue(any("expected P3" in w for w in warnings), warnings)

    def test_prompt_renders_thresholds(self):
        text = pr.render_prompt(rules())
        for snippet in ("60,000 ms", "1,000,000", "3,600,000 ms (1 h)", "0-99: P3", "100-19,999: P2",
                        "20,000-100,000: P1", "100,001 or more: P0", "appears 10,000 times or more",
                        "appears 1,000 to 9,999 times", "Rule slow_medium_volume:", "Rule slow_query_metrics:"):
            self.assertIn(snippet, text)
        self.assertIn("0-99: not a finding (appendix_only)", pr.render_prompt(self.rules))
        self.assertNotIn("{", text.replace("{rule id}", ""))

    def test_merge_keeps_type_if_any_node_reports_it(self):
        a = pr.evaluate(extraction(groups=[auth_group(50, "Authentication failed")]), self.rules)
        b = pr.evaluate(extraction(groups=[auth_group(300, "Authentication failed")]), self.rules)
        merged = pr.merge_decisions([a, b])
        self.assertEqual(merged["auth_failures"][0]["placement"], pr.ISSUES)
        self.assertEqual(merged["auth_failures"][0]["count"], 350)

    def test_invalid_rules_rejected(self):
        bad = rules()
        bad["rules"]["auth_failures"]["bands"] = [{"lt": 1000, "placement": "issues_and_actions", "priority": "P3"},
                                                  {"lt": 100, "placement": "appendix_only"}]
        with self.assertRaises(ValueError):
            pr.validate_rules(bad)


class CorrectionTest(unittest.TestCase):
    """The model's priority is overwritten when a rule fixes it (P0 for 1,316 auth failures)."""
    def setUp(self):
        self.rules = rules()

    REPORT = "\n".join([
        "## 1. Executive summary", "",
        "- P0: Authentication failures (1,316 in the log day) block client logins.", "",
        "## 3. Prioritized findings", "",
        "| Priority | Finding | Evidence | Impact | Recommended resolution | Confidence |",
        "|---|---|---|---|---|---|",
        "| **P0** | Authentication failures | 1,316 AuthenticationFailed (code 18) | Logins fail | Check users | High |",
        "| P1 | Slow find app.users ABCD1234 | 999 ops | Latency | Index candidate | Medium |",
        "| P1 | CPU saturation | 95% normalized CPU | Latency | Investigate | Medium |", "",
        "### P0 — Authentication failures", "", "Narrative about P0 authentication failures stays as is.", ""])

    def decisions(self):
        return pr.evaluate(extraction([slow("app.users", 999, 3000)],
                                      [auth_group(1316, "Authentication failed")]), self.rules)

    def test_1316_auth_failures_are_p2(self):
        a = self.decisions()["auth_failures"][0]
        self.assertEqual((a["count"], a["placement"], a["priority"]), (1316, pr.ISSUES, "P2"))

    def test_apply_rewrites_model_priorities(self):
        out, res = pr.apply(self.REPORT, self.decisions(), self.rules)
        self.assertIn("| **P2** | Authentication failures", out)
        self.assertIn("- P2: Authentication failures", out)
        self.assertIn("### P2 — Authentication failures", out)
        self.assertIn("| P3 | Slow find app.users ABCD1234", out)
        self.assertIn("| P1 | CPU saturation", out)  # no rule -> untouched
        self.assertIn("Narrative about P0 authentication failures stays as is.", out)
        self.assertNotRegex(out, r"\bP0\b.*[Aa]uthentication failures \(|\| \*\*P0")
        self.assertEqual(len(res["corrected"]), 4)
        self.assertEqual(res["warnings"], [])

    def test_ambiguous_line_is_left_for_audit(self):
        d = pr.evaluate(extraction(groups=[auth_group(1316, "Authentication failed"),
                                           auth_group(25_000, "Checking authorization failed")]), self.rules)
        line = "| P0 | Authentication and authorization failures | x | x | x | x |"
        out, fixes = pr.correct(line, d, self.rules)
        self.assertEqual((out, fixes), (line, []))

    def test_merge_keeps_most_severe_node_priority(self):
        a = pr.evaluate(extraction(groups=[auth_group(50, "Authentication failed")]), self.rules)
        b = pr.evaluate(extraction(groups=[auth_group(1316, "Authentication failed")]), self.rules)
        c = pr.evaluate(extraction(groups=[auth_group(25_000, "Authentication failed")]), self.rules)
        m = pr.merge_decisions([a, b])["auth_failures"][0]
        self.assertEqual((m["placement"], m["priority"], m["count"]), (pr.ISSUES, "P2", 1366))
        m = pr.merge_decisions([a, b, c])["auth_failures"][0]
        self.assertEqual((m["priority"], m["node_counts"]), ("P1", [50, 1316, 25_000]))
        m = pr.merge_decisions([a, a])["auth_failures"][0]
        self.assertEqual((m["placement"], m["priority"]), (pr.ISSUES, "P3"))

    def test_merge_appendix_only_on_every_node_stays_appendix(self):
        legacy = rules_with_appendix_band()
        a = pr.evaluate(extraction(groups=[auth_group(50, "Authentication failed")]), legacy)
        m = pr.merge_decisions([a, a])["auth_failures"][0]
        self.assertEqual((m["placement"], m["priority"]), (pr.APPENDIX_ONLY, None))


class ReportStageWiringTest(unittest.TestCase):
    """Regression for 2bff181, which dropped the rules from the report stage."""
    def test_report_stage_uses_priority_rules(self):
        import inspect
        from agent import report_stage
        src = inspect.getsource(report_stage)
        for needle in ("priority_rules.render_prompt(rules)", "priority_rules.evaluate(",
                       "priority_rules.apply(", '_doc("priority_decisions"', "merge_decisions(",
                       "priority-decisions.json"):
            self.assertIn(needle, src)

    def test_budget_never_shrinks_decisions_first(self):
        from agent import report_budget
        self.assertIn("priority_decisions", report_budget.PROTECTED)


if __name__ == "__main__":
    unittest.main()
