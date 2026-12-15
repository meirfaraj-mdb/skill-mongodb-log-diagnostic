"""Slow-query findings always show Query targeting, Storage and CPU (CPU time human readable)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from agent import notifications as n  # noqa: E402
from agent import priority_rules as pr  # noqa: E402
from agent import slow_metrics as sm  # noqa: E402
from test_notifications import cfg  # noqa: E402
from test_priority_rules import extraction, rules, slow  # noqa: E402

MIB = 1024 ** 2


def rich_slow(count=12_000, qh="ABCDEF12"):
    op = slow("shop.orders", count, 150, mx=900, qh=qh, plan="COLLSCAN")
    op.update({"docs_examined": {"avg": 5000, "max": 9000}, "keys_examined": {"avg": 0, "max": 0},
               "n_returned": {"avg": 4, "max": 10}, "examined_returned_ratio_max": 90_000,
               "cpuNanos": {"min": 1e6, "median": 8e8, "avg": 8.5e8, "max": 4.2e9, "total": 3723e9},
               "occurrence_timestamps": {"20261207": [
                   {"10:00:01.12": {"storage": {"data": {"bytesRead": 2 * MIB, "timeReadingMicros": 12_000}}}},
                   {"10:05:01.12": {"duration_ms": 120}}]}})
    return op


class HumanFormatTest(unittest.TestCase):
    def test_cpu_duration(self):
        cases = {500: "500 ns", 12_345: "12 µs", 4_200_000: "4.2 ms", 850e6: "850 ms", 4.2e9: "4.2 s",
                 185e9: "3m 05s", 3723e9: "1h 02m 03s", 2 * 86400e9 + 3 * 3600e9: "2d 03h 00m", None: "n/a"}
        for ns, text in cases.items():
            self.assertEqual(sm.human_duration_ns(ns), text, ns)

    def test_bytes(self):
        self.assertEqual([sm.human_bytes(v) for v in (512, 123_456, 5 * MIB, 1.3 * 1024 ** 3)],
                         ["512 B", "121 KiB", "5.0 MiB", "1.3 GiB"])


class MetricsTextTest(unittest.TestCase):
    def test_display_has_the_four_metrics(self):
        text = sm.display(sm.from_group(rich_slow()))
        self.assertEqual(text, "Query targeting: 1,250 docs examined per returned doc (keys 0/returned, max ratio "
                               "90,000); Storage: avg 1.0 MiB read/op, max 2.0 MiB, ~12 GiB est. total (50% of 2 "
                               "sampled ops read from disk, avg 6.0 ms reading); CPU: 1h 02m 03s total, avg 850 ms, "
                               "max 4.2 s; Read preference: no $readPreference in the sample query shape (primary "
                               "default for reads) — node state not extracted (parser < 1.12: re-extract the day)")
        self.assertNotIn("|", text)

    def test_missing_metrics_are_explicit(self):
        text = sm.display(sm.from_group(slow("app.users", 10, 5)))
        self.assertIn("Query targeting: not reported", text)
        self.assertIn("Storage: not available (no sampled occurrences)", text)
        self.assertIn("CPU: not reported (no cpuNanos in the log)", text)

    def test_cache_hits_and_writes(self):
        op = slow("app.users", 10, 5)
        op.update({"docs_examined": {"avg": 1}, "keys_examined": {"avg": 1},
                   "occurrence_timestamps": {"20261207": [{"10:00": {"duration_ms": 5}}]}})
        text = sm.display(sm.from_group(op))
        self.assertIn("avg 1 docs / 1 keys examined per op, no nReturned (write or command)", text)
        self.assertIn("Storage: no disk reads in 1 sampled ops (data served from cache)", text)

    def test_combine_sums_and_weights(self):
        a, b = sm.from_group(rich_slow(1000)), sm.from_group(rich_slow(3000))
        b["cpu_ns_avg"] = 4.5e8
        m = sm.combine([a, b])
        self.assertEqual(m["count"], 4000)
        self.assertEqual(m["cpu_ns_total"], 2 * 3723e9)
        self.assertAlmostEqual(m["cpu_ns_avg"], (8.5e8 * 1000 + 4.5e8 * 3000) / 4000)
        self.assertEqual(m["storage_sampled_ops"], 4)


def exact_slow(count=1000, read=None, written=None):
    """Group of a parser >= 1.9 extract: exact storage statistics over every record (total/count)."""
    op = rich_slow(count)
    if read:
        op["storageBytesRead"] = {"min": MIB, "median": 2 * MIB, "max": 8 * MIB, "avg": read[0] / read[1],
                                  "total": read[0], "count": read[1]}
        op["storageTimeReadingMicros"] = {"min": 100, "median": 500, "max": 9000, "avg": 5000 / read[1],
                                          "total": 5000, "count": read[1]}
    if written:
        op["storageBytesWritten"] = {"min": 512, "median": 512, "max": 4096, "avg": written[0] / written[1],
                                     "total": written[0], "count": written[1]}
        op["storageTimeWritingMicros"] = {"min": 10, "median": 20, "max": 40, "avg": 2000 / written[1],
                                          "total": 2000, "count": written[1]}
    return op


class ExactStorageTest(unittest.TestCase):
    """Parser 1.9 group storage statistics are exact (every record), not estimated from the sample."""

    def test_exact_totals_replace_the_estimate(self):
        m = sm.from_group(exact_slow(1000, read=(500 * MIB, 250)))
        self.assertTrue(m["storage_exact"])
        self.assertEqual((m["bytes_read_total"], m["storage_read_ops"], m["bytes_read_max"]), (500 * MIB, 250, 8 * MIB))
        text = sm.storage_text(m)
        self.assertEqual(text, "Storage: avg 512 KiB read/op, max 8.0 MiB, 500 MiB total (25% of 1,000 ops read "
                               "from disk, avg 5.0 µs reading)")
        self.assertNotIn("est.", text)

    def test_writes_are_shown(self):
        text = sm.storage_text(sm.from_group(exact_slow(10, read=(10 * MIB, 10), written=(3 * MIB, 1))))
        self.assertIn("10 MiB total (100% of 10 ops read from disk", text)
        self.assertIn("3.0 MiB written by 1 op (2.0 ms writing)", text)
        self.assertIn("no disk reads in 10 ops, 3.0 MiB written by 1 op",
                      sm.storage_text(sm.from_group(exact_slow(10, written=(3 * MIB, 1)))))

    def test_legacy_extract_keeps_the_sampled_estimate(self):
        m = sm.from_group(rich_slow())
        self.assertNotIn("storage_exact", m)
        self.assertIn("est. total", sm.storage_text(m))

    def test_combine_sums_exact_only_when_every_group_is_exact(self):
        a, b = sm.from_group(exact_slow(1000, read=(100 * MIB, 100))), sm.from_group(exact_slow(3000, read=(300 * MIB, 300)))
        m = sm.combine([a, b])
        self.assertTrue(m["storage_exact"])
        self.assertEqual((m["bytes_read_total"], m["storage_read_ops"], m["count"]), (400 * MIB, 400, 4000))
        self.assertIn("400 MiB total (10% of 4,000 ops", sm.storage_text(m))
        mixed = sm.combine([a, sm.from_group(rich_slow(3000))])  # mixed parser versions: sampled fallback
        self.assertNotIn("storage_exact", mixed)
        self.assertIn("est. total", sm.storage_text(mixed))


class DecisionAndAnnotationTest(unittest.TestCase):
    def setUp(self):
        self.rules = rules()

    REPORT = "\n".join([
        "## 3. Prioritized findings", "",
        "| Priority | Finding | Evidence | Impact | Recommended resolution | Confidence |",
        "|---|---|---|---|---|---|",
        "| P0 | COLLSCAN on shop.orders query hash ABCDEF12 | 12,000 ops, avg 150 ms [rule: slow_high_volume] | CPU | Index | High |",
        "| P2 | Slow find hash 11112222 | 1,500 ops; CPU: 21 min total | x | y | Medium |",
        "| P1 | High CPU usage 96% | 2 samples | Latency | Fix | High |", "",
        "## 7. Recommended execution order", "",
        "1. P1: Add an index for ABCDEF12 on shop.orders.", "",
        "## Watch list", "", "- P2: hash 11112222 grows daily.", "",
        "## 5. Query and latency analysis", "", "- P1 query ABCDEF12 narrative is untouched.", ""])

    def decisions(self):
        return pr.evaluate(extraction([rich_slow(), rich_slow(1500, "11112222")]), self.rules)

    def test_every_slow_decision_carries_metrics(self):
        for d in self.decisions()["slow_operations"]:
            self.assertTrue(d["evidence_metrics"].startswith("Query targeting: "), d)
            self.assertIn("; CPU: ", d["evidence_metrics"])

    def test_apply_appends_missing_metrics_to_slow_rows(self):
        out, res = pr.apply(self.REPORT, self.decisions(), self.rules)
        row = next(line for line in out.splitlines() if "ABCDEF12 |" in line)
        self.assertIn("| P1 |", row)
        self.assertIn("avg 150 ms; Query targeting: 1,250 docs examined per returned doc", row)
        self.assertIn("CPU: 1h 02m 03s total, avg 850 ms, max 4.2 s; Read preference: ", row)
        self.assertIn("(parser < 1.12: re-extract the day) [rule: slow_high_volume] |", row)
        self.assertEqual(row.count("|"), 7)
        row2 = next(line for line in out.splitlines() if "11112222" in line)
        self.assertIn("CPU: 21 min total", row2)  # metric already present: not duplicated
        self.assertEqual(row2.count("CPU:"), 1)
        self.assertIn("Query targeting:", row2)
        self.assertIn("Storage:", row2)
        self.assertIn("| P1 | High CPU usage 96% | 2 samples |", out)  # not a slow query: untouched
        self.assertIn("1. P1: Add an index for ABCDEF12 on shop.orders.\n", out)  # action items: unchanged
        self.assertIn("- P2: hash 11112222 grows daily. — Query targeting:", out)  # finding list item
        self.assertIn("- P1 query ABCDEF12 narrative is untouched.", out)
        self.assertEqual(res["metrics_added"], 3)  # two rows + one watch-list item

    def test_apply_is_idempotent(self):
        once, _ = pr.apply(self.REPORT, self.decisions(), self.rules)
        twice, res = pr.apply(once, self.decisions(), self.rules)
        self.assertEqual(once, twice)
        self.assertEqual(res["metrics_added"], 0)

    def test_cluster_merge_recomputes_metrics(self):
        a = pr.evaluate(extraction([rich_slow(6000)]), self.rules)
        merged = pr.merge_decisions([a, a], self.rules)["slow_operations"][0]
        self.assertEqual((merged["rule"], merged["count"]), ("slow_high_volume", 12_000))
        self.assertIn("CPU: 2h 04m 06s total", merged["evidence_metrics"])

    def test_disabled_rule_skips_annotation(self):
        r = rules()
        r["rules"]["slow_query_metrics"]["enabled"] = False
        out, count = pr.annotate_slow_metrics(self.REPORT, self.decisions(), r)
        self.assertEqual((out, count), (self.REPORT, 0))

    def test_prompt_mentions_metrics(self):
        text = pr.render_prompt(self.rules)
        self.assertIn("'Query targeting: ...', 'Storage: ...', 'CPU: ...' and 'Read preference: ...'", text)
        self.assertIn("never quote raw cpuNanos values", text)


class NotificationTest(unittest.TestCase):
    EVIDENCE = ("12,000 ops; Query targeting: 1,250 docs examined per returned doc (keys 0/returned); "
                "Storage: avg 1.0 MiB read/op, max 2.0 MiB; CPU: 1h 02m 03s total, avg 850 ms, max 4.2 s "
                "[rule: slow_high_volume]")

    def test_extract_metrics(self):
        self.assertEqual(n.slow_query_metrics(self.EVIDENCE), {
            "Query targeting": "1,250 docs examined per returned doc (keys 0/returned)",
            "Storage": "avg 1.0 MiB read/op, max 2.0 MiB",
            "CPU": "1h 02m 03s total, avg 850 ms, max 4.2 s"})

    def test_long_evidence_keeps_metrics(self):
        text = n._evidence("x" * 3000 + "; " + self.EVIDENCE)
        self.assertLessEqual(len(text), 1500)
        self.assertTrue(text.endswith("CPU: 1h 02m 03s total, avg 850 ms, max 4.2 s"))

    def test_slack_shows_metrics_for_slow_query_items(self):
        s = n.settings(cfg(slack_mode="send", slack_channel="#c"))
        slow_item = n._finding("P1", "COLLSCAN on shop.orders", "summary", None, key="collscan-abcdef12",
                               evidence=self.EVIDENCE, action="Add index")
        other = n._finding("P1", "Disk", "summary", None, evidence="Storage: disk queue 22")
        payload = n.slack_payload([slow_item, other], s, "2026-12-07", {})
        texts = [b["text"]["text"] for b in payload["blocks"] if b.get("type") == "section"]
        slow_text = next(t for t in texts if "COLLSCAN" in t)
        self.assertIn("• Query targeting: 1,250 docs examined per returned doc", slow_text)
        self.assertIn("• Storage: avg 1.0 MiB read/op", slow_text)
        self.assertIn("• CPU: 1h 02m 03s total, avg 850 ms, max 4.2 s", slow_text)
        disk_text = next(t for t in texts if "Disk" in t)
        self.assertNotIn("• Storage:", disk_text)  # only slow-query items (Query targeting present)


if __name__ == "__main__":
    unittest.main()
