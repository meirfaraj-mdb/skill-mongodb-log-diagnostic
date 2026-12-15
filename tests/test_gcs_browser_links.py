"""gs:// links in markdown reports, Slack messages and Jira issues use https://storage.cloud.google.com/."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent import notifications as n  # noqa: E402
from agent.common import browser_links, browser_url  # noqa: E402

DAY = "2026-12-14"
GS = "gs://diag-bucket/mongodb-atlas-logs/prod/2026-12-14/cluster/reports/cluster-summary.md"
WEB = ("https://storage.cloud.google.com/diag-bucket/mongodb-atlas-logs/prod/2026-12-14/cluster/reports/"
       "cluster-summary.md")


def settings():
    return {"environment": "prod", "cluster": "Cluster0", "group_id": "", "group_name": "",
            "slack": {"mentions": [], "max_findings": 10, "channel": ""}, "slack_priorities": ["P1"]}


def item(priority="P1", evidence=""):
    return {"priority": priority, "finding": "Slow query on app.orders", "nodes": "node-1",
            "evidence": evidence, "impact": "latency", "action": "add index", "confidence": "high",
            "origin": "cluster-summary.md", "fingerprint": "abc123", "key": "slow query"}


class BrowserUrlTest(unittest.TestCase):
    def test_gs_uri_becomes_storage_cloud_url(self):
        self.assertEqual(browser_url(GS), WEB)
        self.assertEqual(browser_url("gs:/bucket/a/b.md"), "https://storage.cloud.google.com/bucket/a/b.md")

    def test_other_values_unchanged(self):
        for value in ("s3://bucket/key.md", "file:///tmp/key.md", "mock://key", WEB, "", None):
            self.assertEqual(browser_url(value), value)

    def test_unsafe_characters_are_quoted(self):
        self.assertEqual(browser_url("gs://b/my report|x.md"), "https://storage.cloud.google.com/b/my%20report%7Cx.md")

    def test_markdown_text_is_rewritten(self):
        md = f"See [summary]({GS}), the ledger `gs://b/l.json` and gs:/b/x.md.\nKeep s3://b/k and https://x/gs."
        self.assertEqual(browser_links(md),
                         f"See [summary]({WEB}), the ledger `https://storage.cloud.google.com/b/l.json` and "
                         "https://storage.cloud.google.com/b/x.md.\nKeep s3://b/k and https://x/gs.")
        self.assertEqual(browser_links("no link here"), "no link here")
        self.assertIsNone(browser_links(None))


class NotificationLinksTest(unittest.TestCase):
    def test_slack_reports_are_clickable_storage_links(self):
        payload = n.slack_payload([item()], settings(), DAY, {"cluster summary": GS})
        text = str(payload)
        self.assertIn(f"<{WEB}|cluster summary>", text)
        self.assertNotIn("gs://", text)

    def test_slack_counts_message_links(self):
        payload = n.slack_counts_payload(settings(), DAY, {"cluster reports": "gs://b/p/cluster/reports/"}, [], [])
        self.assertIn("<https://storage.cloud.google.com/b/p/cluster/reports/|cluster reports>", str(payload))

    def test_slack_finding_text_gs_uri_rewritten(self):
        payload = n.slack_payload([item(evidence="Query targeting 1000 see gs://b/r.md")], settings(), DAY, {})
        self.assertNotIn("gs://", str(payload))

    def test_slack_non_web_links_keep_code_format(self):
        payload = n.slack_payload([item()], settings(), DAY, {"cluster summary": "s3://b/p/cluster-summary.md"})
        self.assertIn("cluster summary: `s3://b/p/cluster-summary.md`", str(payload))

    def test_jira_reports_are_storage_links(self):
        text = n._jira_description(item(evidence="see gs://b/node/report.md"), settings(), DAY,
                                   {"cluster summary": GS, "other": "s3://b/k"})
        self.assertIn(f"* [cluster summary|{WEB}]", text)
        self.assertIn("* other: {{s3://b/k}}", text)
        self.assertIn("https://storage.cloud.google.com/b/node/report.md", text)
        self.assertNotIn("gs://", text)


if __name__ == "__main__":
    unittest.main()
