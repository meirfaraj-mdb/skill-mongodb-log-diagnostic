"""Priority rules: high resource usage is P0; a slow query seen 10k+ times in the day is P1, 1k-10k is P2."""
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

    def test_10k_or_more_is_p1(self):
        for count, expected in ((9_999, ("slow_medium_volume", "P2")), (10_000, ("slow_high_volume", "P1")),
                                (100_001, ("slow_high_volume", "P1"))):
            s = pr.evaluate(extraction([slow("app.orders", count, 5)]), self.rules)["slow_operations"][0]
            self.assertEqual((s["rule"], s["priority"], s["placement"]), (*expected, pr.ISSUES), count)

    def test_legacy_count_gt_still_supported(self):
        legacy = rules()
        legacy["rules"]["slow_high_volume"] = {"enabled": True, "count_gt": 100_000, "priority": "P1"}
        legacy["rules"]["slow_medium_volume"]["enabled"] = False
        pr.validate_rules(legacy)
        for count, expected in ((100_000, None), (100_001, "P1")):
            s = pr.evaluate(extraction([slow("app.orders", count, 5)]), legacy)["slow_operations"][0]
            self.assertEqual(s["priority"], expected, count)

    def test_groups_of_one_hash_are_added_up(self):
        ops = [slow("app.orders", 6_000, 5, plan="IXSCAN { a: 1 }"), slow("app.orders", 5_000, 5, plan="COLLSCAN")]
        d = pr.evaluate(extraction(ops), self.rules)["slow_operations"]
        self.assertEqual({(x["priority"], x["query_hash_count"]) for x in d}, {("P1", 11_000)})
        ops = [slow("app.orders", 600, 5, plan="IXSCAN { a: 1 }"), slow("app.orders", 500, 5, plan="COLLSCAN")]
        d = pr.evaluate(extraction(ops), self.rules)["slow_operations"]
        self.assertEqual({(x["rule"], x["priority"]) for x in d}, {("slow_medium_volume", "P2")})

    def test_change_streams_are_not_counted(self):
        s = pr.evaluate(extraction([slow("app.orders", 500_000, 5, cs=True)]), self.rules)["slow_operations"][0]
        self.assertEqual(s["rule"], "change_stream_collscan")

    def test_cluster_sums_nodes(self):
        a = pr.evaluate(extraction([slow("app.orders", 6_000, 5)]), self.rules)
        b = pr.evaluate(extraction([slow("app.orders", 6_000, 5)]), self.rules)
        self.assertEqual(a["slow_operations"][0]["priority"], "P2")
        merged = pr.merge_decisions([a, b], self.rules)["slow_operations"]
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0]["rule"], merged[0]["priority"], merged[0]["count"], merged[0]["node_counts"]),
                         ("slow_high_volume", "P1", 12_000, [6_000, 6_000]))
        line = "| P2 | Slow find app.orders ABCD1234 | 12,000 ops | x | x | x |"
        self.assertIn("| P1 |", pr.correct(line, pr.merge_decisions([a, b], self.rules), self.rules)[0])
        self.assertEqual(pr.merge_decisions([a, b])["slow_operations"][0]["priority"], "P2")  # without rules

    def test_cluster_sums_low_volume_nodes_into_medium(self):
        a = pr.evaluate(extraction([slow("app.orders", 600, 5)]), self.rules)
        b = pr.evaluate(extraction([slow("app.orders", 600, 5)]), self.rules)
        self.assertEqual(a["slow_operations"][0]["priority"], "P3")
        merged = pr.merge_decisions([a, b], self.rules)["slow_operations"]
        self.assertEqual((len(merged), merged[0]["rule"], merged[0]["priority"], merged[0]["count"]),
                         (1, "slow_medium_volume", "P2", 1_200))
        c = pr.evaluate(extraction([slow("app.orders", 300, 5)]), self.rules)
        merged = pr.merge_decisions([c, c], self.rules)["slow_operations"]
        self.assertEqual([(m["rule"], m["priority"]) for m in merged], [("slow_low_volume", "P3")] * 2)

    def test_invalid_priority_rejected(self):
        bad = rules()
        bad["rules"]["slow_high_volume"]["priority"] = "P5"
        with self.assertRaises(ValueError):
            pr.validate_rules(bad)
        bad = rules()
        bad["rules"]["slow_medium_volume"]["count_lt"] = 500
        with self.assertRaises(ValueError):
            pr.validate_rules(bad)


if __name__ == "__main__":
    unittest.main()
