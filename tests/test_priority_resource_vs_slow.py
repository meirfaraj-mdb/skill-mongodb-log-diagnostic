"""Regression: slow-query findings were rewritten to P0 by the high_resource_usage correction.

Since the slow_query_metrics rule every slow-query row shows 'Query targeting: ...; Storage: ...;
CPU: ... total, avg ..., max ...'. 'CPU' matched the CPU resource keyword and 'max'/'100%'/'high'
matched the usage keywords, so whenever the CPU rule was triggered, every prioritized slow-query line
without an upper-case 8-hex queryHash (cluster summary rows, lower-case hashes, 64-hex
queryShapeHash, updates/getMore without hash) became P0 regardless of its measured impact.
"""
import unittest

from agent import priority_rules as pr
from tests.test_priority_high_usage_volume import TRIGGERED
from tests.test_priority_rules import extraction, rules, slow

METRICS = ("Query targeting: 1,250 docs examined per returned doc (max ratio 98,000); "
           "Storage: avg 1.2 MB read/op, max 48 MB, ~2.3 GB est. total (100% of 40 sampled ops read from disk, "
           "avg 120 ms reading); CPU: 1h 01m 40s total, avg 850 ms, max 4.2 s")
HEADER = ["| Priority | Finding | Evidence | Impact | Recommended resolution | Confidence |",
          "|---|---|---|---|---|---|"]


def _decisions(r):
    ops = [slow("app.orders", 5_000, 200, qh="ABCD1234"), slow("app.events", 300, 150, qh="0F1E2D3C")]
    return pr.evaluate(extraction(ops), r, resources=TRIGGERED)


class SlowQueryRowsAreNotResourceRows(unittest.TestCase):
    def setUp(self):
        self.rules = rules()
        self.d = _decisions(self.rules)

    def _apply(self, *rows):
        out, res = pr.apply("\n".join(["## 3. Prioritized findings", "", *HEADER, *rows, ""]), self.d, self.rules)
        return out, res

    def test_slow_rows_keep_their_priority(self):
        rows = {
            "no hash, namespace only": f"| P2 | Slow aggregate on app.reports | {METRICS} | Latency | Add index | Medium |",
            "update without queryHash": f"| P3 | Slow update app.carts | {METRICS} | Low | Watch | Low |",
            "64-hex queryShapeHash": "| P2 | find on app.users shape "
                                     "3F2A9C0B1D4E5F60718293A4B5C6D7E8F90A1B2C3D4E5F60718293A4B5C6D7E8 | "
                                     f"{METRICS} | Latency | Index candidate | Medium |",
            "lower-case hash": f"| P2 | COLLSCAN find app.orders abcd1234 | {METRICS} | Latency | Index | High |",
            "no slow words at all": f"| P2 | Orders lookup by customer | {METRICS} | Latency | Index | Medium |",
            "high CPU per op wording": f"| P2 | Unindexed find on app.items with high CPU per op | {METRICS} | "
                                       "CPU | Index | High |",
        }
        for label, row in rows.items():
            out, res = self._apply(row)
            prio = row.split("|")[1].strip()
            self.assertIn(row.split("|")[2].strip(), out, label)
            line = next(l for l in out.splitlines() if row.split("|")[2].strip() in l)
            self.assertEqual(line.split("|")[1].strip(), prio, f"{label}: {res['corrected']}")
            self.assertFalse(any("-> P0" in f for f in res["corrected"]), label)

    def test_measured_volume_still_drives_slow_priority(self):
        out, _ = self._apply(f"| P0 | COLLSCAN find app.orders query hash abcd1234 | {METRICS} | x | x | x |")
        self.assertIn("| P2 | COLLSCAN find app.orders", out)  # slow_medium_volume (5,000 ops) wins, any case

    def test_resource_rows_still_p0(self):
        rows = ["| P1 | High CPU usage (normalized CPU 96%) | 2 samples over 90% | Latency | Fix the scan | High |",
                "| P2 | High CPU usage driven by a COLLSCAN on app.orders | peak 96% at 01:05 UTC | x | x | High |",
                "| P2 | Disk pressure on data | queue depth 22 | Write latency | Review IOPS | Medium |"]
        out, res = self._apply(*rows)
        self.assertIn("| P0 | High CPU usage (normalized CPU 96%)", out)
        self.assertIn("| P0 | High CPU usage driven by a COLLSCAN", out)
        self.assertIn("| P0 | Disk pressure on data", out)
        self.assertEqual(len(res["corrected"]), 3)

    def test_list_items(self):
        md = "\n".join(["## 1. Executive summary", "",
                        f"- P2: Slow find on app.reports ({METRICS}).",
                        "- P2: High CPU usage peaked at 96% between 01:00 and 01:10 UTC, driven by queries.", ""])
        out, _ = pr.apply(md, self.d, self.rules)
        self.assertIn("- P2: Slow find on app.reports", out)
        self.assertIn("- P0: High CPU usage peaked", out)

    def test_cluster_summary_merged_decisions(self):
        merged = pr.merge_decisions([self.d, _decisions(self.rules)], self.rules)
        row = f"| P2 | Slow aggregate on app.reports (2 nodes) | {METRICS} | Latency | Index | Medium |"
        out, res = pr.apply("\n".join([*HEADER, row, ""]), merged, self.rules)
        self.assertIn("| P2 | Slow aggregate on app.reports", out, res["corrected"])


if __name__ == "__main__":
    unittest.main()
