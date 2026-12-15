"""Cluster summary: the same issue reported on several nodes is one row listing all its nodes."""
import unittest

from agent import finding_groups, notifications, report_stage

HEAD = ("## Prioritized findings\n\n"
        "| Priority | Key | Finding | Nodes | Evidence | Impact | Recommended action | Confidence |\n"
        "|---|---|---|---|---|---|---|---|\n")


def table(*rows):
    return HEAD + "".join("| " + " | ".join(r) + " |\n" for r in rows)


def body_rows(markdown):
    lines = markdown.splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("| Priority"))
    return [notifications._cells(l) for l in lines[start + 2:] if l.startswith("|")]


class GroupRowsTest(unittest.TestCase):
    def test_same_query_hash_on_three_nodes_is_one_row(self):
        md = table(
            ("P1", "collscan-shop.orders-abcdef12", "COLLSCAN on shop.orders hash ABCDEF12", "shard-00-00",
             "6,120 slow ops", "p99 2 s", "Test index candidate", "High"),
            ("P2", "collscan-shop.orders-abcdef12", "COLLSCAN on shop.orders hash ABCDEF12", "shard-00-01",
             "610 slow ops", "p99 1 s", "Test index candidate", "High"),
            ("P0", "collscan-shop.orders", "Unindexed shop.orders query ABCDEF12", "shard-00-02",
             "9,000 slow ops", "p99 6 s", "Create the index after explain", "High"),
        )
        out, merges = finding_groups.group_rows(md)
        rows = body_rows(out)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row[0], "P0")  # highest priority
        self.assertEqual(row[2], "Unindexed shop.orders query ABCDEF12")  # wording of the P0 row
        self.assertEqual(row[3], "shard-00-00, shard-00-01, shard-00-02")  # table order
        self.assertIn("shard-00-00: 6,120 slow ops", row[4])
        self.assertIn("shard-00-01: 610 slow ops", row[4])
        self.assertIn("shard-00-02: 9,000 slow ops", row[4])
        self.assertEqual(merges[0]["rows"], 3)
        self.assertEqual(merges[0]["priority"], "P0")

    def test_node_name_in_key_and_finding_does_not_split_an_issue(self):
        md = table(
            ("P2", "high-cpu-shard-00-01", "High CPU on shard-00-01", "shard-00-01", "CPU 92%", "-", "Review", "M"),
            ("P2", "high-cpu-shard-00-02", "High CPU on shard-00-02", "shard-00-02", "CPU 88%", "-", "Review", "M"),
            ("P2", "high-cpu-cl0-shard-00-00", "High CPU on cl0-shard-00-00.ab.mongodb.net",
             "cl0-shard-00-00.ab.mongodb.net", "CPU 90%", "-", "Review", "M"),
        )
        rows = body_rows(finding_groups.group_rows(md)[0])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][3], "shard-00-01, shard-00-02, cl0-shard-00-00.ab.mongodb.net")

    def test_same_error_code_merges_and_all_nodes_wins(self):
        md = table(
            ("**P1**", "auth-failures-node-0", "Authentication failures", "node-0", "310 AuthenticationFailed",
             "login errors", "Rotate credentials", "Medium"),
            ("P1", "auth-failures", "Repeated authentication failures", "all nodes", "1,316 AuthenticationFailed",
             "login errors", "Rotate credentials", "Medium"),
        )
        rows = body_rows(finding_groups.group_rows(md)[0])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "**P1**")  # first row on a tie
        self.assertEqual(rows[0][3], "all nodes")

    def test_identical_evidence_is_not_repeated(self):
        md = table(
            ("P3", "unused-index-shop.a-x_1", "Unused index x_1", "node-0", "0 ops since restart", "-", "Drop", "L"),
            ("P3", "unused-index-shop.a-x_1", "Unused index x_1", "node-1", "0 ops since restart", "-", "Drop", "L"),
        )
        row = body_rows(finding_groups.group_rows(md)[0])[0]
        self.assertEqual(row[4], "0 ops since restart")
        self.assertEqual(row[3], "node-0, node-1")

    def test_distinct_issues_and_text_outside_the_table_are_unchanged(self):
        md = ("## Executive summary\n\n- Two risks.\n\n" + table(
            ("P0", "collscan-shop.orders-abcdef12", "COLLSCAN hash ABCDEF12", "node-0", "1", "-", "a", "H"),
            ("P1", "collscan-shop.users-12345678", "COLLSCAN hash 12345678", "node-0", "2", "-", "b", "H"),
            ("P2", "tls-warn", "TLS warnings", "node-1", "12", "-", "c", "L"),
        ) + "\n## Recommended execution order\n\n1. a\n")
        out, merges = finding_groups.group_rows(md)
        self.assertEqual(out, md)
        self.assertEqual(merges, [])

    def test_order_by_priority_is_kept_after_a_merge(self):
        md = table(
            ("P1", "tls-warn", "TLS warnings", "node-0", "3", "-", "c", "L"),
            ("P2", "slow-backup", "Slow backup cursor", "node-1", "4", "-", "d", "L"),
            ("P0", "tls-warn", "TLS warnings", "node-2", "9", "-", "c", "L"),
        )
        rows = body_rows(finding_groups.group_rows(md)[0])
        self.assertEqual([(r[0], r[1]) for r in rows], [("P0", "tls-warn"), ("P2", "slow-backup")])

    def test_node_report_link_tokens_of_every_row_are_kept(self):
        md = table(
            ("P1", "tls-warn", "TLS warnings [R1]", "node-0", "3", "-", "c", "L"),
            ("P1", "tls-warn", "TLS warnings [R4, R1]", "node-1", "3", "-", "c", "L"),
        )
        row = body_rows(finding_groups.group_rows(md)[0])[0]
        self.assertEqual(row[2], "TLS warnings [R1] [R4]")

    def test_notifications_see_one_finding_with_all_nodes(self):
        md = table(
            ("P0", "collscan-shop.orders-abcdef12", "COLLSCAN hash ABCDEF12", "node-0", "1", "-", "a", "H"),
            ("P0", "collscan-shop.orders-abcdef12", "COLLSCAN hash ABCDEF12", "node-1", "2", "-", "a", "H"),
        )
        found = notifications.parse_findings(finding_groups.group_rows(md)[0], "cluster-summary")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["nodes"], "node-0, node-1")


class Llm:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def generate(self, system, user):
        self.calls.append((system, user))
        return self.answer


class ClusterSummaryTest(unittest.TestCase):
    def test_cluster_summary_groups_rows_and_prompt_asks_for_it(self):
        answer = "## Executive summary\n\n- One risk.\n\n" + table(
            ("P1", "tls-warn", "TLS warnings", "node-0", "3", "-", "c", "L"),
            ("P1", "tls-warn", "TLS warnings", "node-1", "5", "-", "c", "L"),
        )
        llm = Llm(answer)
        out = report_stage._finish_cluster_summary(llm, report_stage.CLUSTER_PROMPT, "Cluster `c0`")
        rows = body_rows(out)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][3], "node-0, node-1")
        self.assertIn("GROUP ACROSS NODES", llm.calls[0][0])
        self.assertIn("never one row per node", notifications.TABLE_INSTRUCTIONS)


if __name__ == "__main__":
    unittest.main()
