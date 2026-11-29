"""High memory: the analysis must always account for the connection memory cost (~1 MB per connection)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import report_stage as rs  # noqa: E402
from agent import resource_investigation as ri  # noqa: E402
from tests.test_resource_investigation import payload  # noqa: E402

TOTAL_KB = 16 * 1024 * 1024  # 16 GB


def memory_payload(conns=None):
    used = [0.5 * TOTAL_KB, 0.8 * TOTAL_KB, 0.5 * TOTAL_KB]
    return payload([10, 10, 10], used, [TOTAL_KB - u for u in used], conns=conns)


class ConnectionMemoryRuleTest(unittest.TestCase):
    def test_rule_reaches_every_prompt(self):
        system = rs.build_system_prompt()
        self.assertIn("do not forget the connection memory cost", system)  # analysis-prompt.md
        self.assertIn("about 1 MB per open connection, outside the WiredTiger cache", system)
        self.assertIn("Do not forget the connection memory cost", system)  # resource-investigation-rules.md
        self.assertIn("always quote connections × 1 MB", rs.RESOURCE_INSTRUCTIONS)
        self.assertIn("connection memory cost from the node reports", rs.CLUSTER_PROMPT)

    def test_document_carries_rule_and_baseline(self):
        mem = ri.analyze(memory_payload(conns=[100, 3000, 100]), {}, {})["memory"]
        self.assertEqual(mem["status"], "triggered")
        self.assertIn("about 1 MB per open connection", mem["connection_memory_rule"])
        self.assertEqual(mem["connection_memory_mb_per_connection"], 1.0)
        self.assertEqual(mem["connections_day_median"], 100)
        self.assertEqual(mem["connections_day_max"], 3000)

    def test_rendered_section_states_connection_memory(self):
        md = ri.render_markdown(ri.analyze(memory_payload(conns=[100, 3000, 100]), {}, {}))
        self.assertIn("Connection memory: 3000 connections × ~1 MB ≈ 3000 MB outside the WiredTiger cache "
                      "(18.3% of RAM); day median 100 connections (30.0× at the peak).", md)

    def test_missing_connection_count_is_said_not_omitted(self):
        md = ri.render_markdown(ri.analyze(memory_payload(conns=None), {}, {}))
        self.assertIn("Connection memory: not quantified (CONNECTIONS metric missing at the peak)", md)

    def test_per_connection_cost_is_configurable(self):
        res = ri.analyze(memory_payload(conns=[100, 2000, 100]), {},
                         {"resource_thresholds": {"connection_memory_mb": 1.5}})
        at = res["memory"]["episodes_over_75"][0]["at_peak"]
        self.assertEqual(at["connection_memory_estimate_mb"], 3000)
        self.assertIn("about 1.5 MB per open connection", res["memory"]["connection_memory_rule"])
        self.assertIn("2000 connections × ~1.5 MB ≈ 3000 MB", ri.render_markdown(res))


if __name__ == "__main__":
    unittest.main()
