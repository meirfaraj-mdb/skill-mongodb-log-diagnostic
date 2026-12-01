"""Priority rules: high resource usage is P0; a slow query seen more than 100k times in the day is P1."""
import unittest

from agent import priority_rules as pr
from tests.test_priority_rules import extraction, rules, slow

TRIGGERED = {
    "cpu": {"status": "triggered", "max_percent": 96.0, "max_at_utc": "2026-10-27T01:05:00+00:00",
            "peak_episodes_over_90": [{"start_utc": "2026-10-27T01:00:00+00:00", "end_utc": "2026-10-27T01:10:00+00:00"}],
            "sustained_episodes_over_70_for_20min": []},
    "memory": {"status": "not_triggered", "max_percent": 60.0},
    "disk": {"status": "triggered", "partitions": [
        {"partition": "data", "pressure": True, "max_queue_depth": 22.0,
         "episodes": [{"start_utc": "2026-10-27T02:00:00+00:00", "end_utc": "2026-10-27T02:15:00+00:00"}]}]},
}

REPORT = "\n".join([
    "## 1. Executive summary", "",
    "- P2: High CPU usage peaked at 96% between 01:00 and 01:10 UTC.", "",
    "## 3. Prioritized findings", "",
    "| Priority | Finding | Evidence | Impact | Recommended resolution | Confidence |",
    "|---|---|---|---|---|---|",
    "| P1 | High CPU usage (normalized CPU 96%) | 2 samples over 90% | Latency | Fix the scan below | High |",
    "| P2 | Disk pressure on data | queue depth 22 | Write latency | Review IOPS | Medium |",
    "| P2 | Memory usage 60% | below threshold | none | none | Low |",
    "| P2 | COLLSCAN find app.orders query hash ABCD1234 driving CPU | 150,000 ops | CPU | Index candidate | High |",
    "| P2 | Slow find app.users EEEE0000 | 20 ops | Low | Watch | Low |", ""])


class HighResourceUsageTest(unittest.TestCase):
    def setUp(self):
        self.rules = rules()

    def test_triggered_resources_are_p0(self):
        d = pr.evaluate(extraction(), self.rules, resources=TRIGGERED)["high_resource_usage"]
        self.assertEqual([(x["resource"], x["priority"], x["placement"]) for x in d],
                         [("cpu", "P0", pr.ISSUES), ("disk", "P0", pr.ISSUES)])
        self.assertEqual(d[0]["windows"], ["2026-10-27T01:00-01:10 UTC"])
        self.assertEqual(d[1]["peak"], 22.0)

    def test_no_metrics_no_decision(self):
        self.assertEqual(pr.evaluate(extraction(), self.rules)["high_resource_usage"], [])

    def test_correct_rewrites_high_usage_rows_only(self):
        ops = [slow("app.orders", 150_000, 200, qh="ABCD1234"), slow("app.users", 20, 300, qh="EEEE0000")]
        d = pr.evaluate(extraction(ops), self.rules, resources=TRIGGERED)
        out, res = pr.apply(REPORT, d, self.rules)
        self.assertIn("- P0: High CPU usage peaked", out)
        self.assertIn("| P0 | High CPU usage (normalized CPU 96%)", out)
        self.assertIn("| P0 | Disk pressure on data", out)
        self.assertIn("| P2 | Memory usage 60%", out)  # memory rule not triggered
        self.assertIn("| P1 | COLLSCAN find app.orders query hash ABCD1234", out)  # query row: volume rule
        self.assertIn("| P3 | Slow find app.users EEEE0000", out)
        self.assertEqual(res["warnings"], [])

    def test_audit_flags_missing_p0_row(self):
        d = pr.evaluate(extraction(), self.rules, resources=TRIGGERED)
        warnings = pr.audit("| P1 | Something else | x | x | x | x |", d, self.rules)
        self.assertIn("high_resource_usage: no P0 findings row for High CPU usage", warnings)

    def test_prompt_lists_rule(self):
        text = pr.render_prompt(self.rules)
        self.assertIn("Rule high_resource_usage:", text)
        self.assertIn("is a P0 finding", text)


class SlowHighVolumeTest(unittest.TestCase):
    def setUp(self):
        self.rules = rules()

    def test_more_than_100k_is_p1_strictly(self):
        for count, expected in ((100_000, None), (100_001, "P1")):
            s = pr.evaluate(extraction([slow("app.orders", count, 5)]), self.rules)["slow_operations"][0]
            self.assertEqual(s["priority"], expected, count)
            if expected:
                self.assertEqual((s["rule"], s["placement"]), ("slow_high_volume", pr.ISSUES))

    def test_groups_of_one_hash_are_added_up(self):
        ops = [slow("app.orders", 60_000, 5, plan="IXSCAN { a: 1 }"), slow("app.orders", 50_000, 5, plan="COLLSCAN")]
        d = pr.evaluate(extraction(ops), self.rules)["slow_operations"]
        self.assertEqual({(x["priority"], x["query_hash_count"]) for x in d}, {("P1", 110_000)})

    def test_change_streams_are_not_counted(self):
        s = pr.evaluate(extraction([slow("app.orders", 500_000, 5, cs=True)]), self.rules)["slow_operations"][0]
        self.assertEqual(s["rule"], "change_stream_collscan")

    def test_cluster_sums_nodes(self):
        a = pr.evaluate(extraction([slow("app.orders", 60_000, 5)]), self.rules)
        b = pr.evaluate(extraction([slow("app.orders", 60_000, 5)]), self.rules)
        self.assertIsNone(a["slow_operations"][0]["priority"])
        merged = pr.merge_decisions([a, b], self.rules)["slow_operations"]
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0]["priority"], merged[0]["count"], merged[0]["node_counts"]),
                         ("P1", 120_000, [60_000, 60_000]))
        line = "| P2 | Slow find app.orders ABCD1234 | 120,000 ops | x | x | x |"
        self.assertIn("| P1 |", pr.correct(line, pr.merge_decisions([a, b], self.rules), self.rules)[0])
        self.assertIsNone(pr.merge_decisions([a, b])["slow_operations"][0]["priority"])  # without rules: unchanged

    def test_invalid_priority_rejected(self):
        bad = rules()
        bad["rules"]["slow_high_volume"]["priority"] = "P5"
        with self.assertRaises(ValueError):
            pr.validate_rules(bad)


if __name__ == "__main__":
    unittest.main()
