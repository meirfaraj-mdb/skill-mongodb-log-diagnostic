"""Slack/Jira preview images embedded at the end of the cluster summary."""
import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from agent import notification_previews as previews  # noqa: E402
from agent import notifications as n  # noqa: E402
from agent import skills  # noqa: E402
from agent import summary_links as sl  # noqa: E402
from test_notifications import DAY, LAYOUT, SUMMARY, FakeJira, base_store, cfg  # noqa: E402

try:
    import matplotlib  # noqa: F401
    HAVE_MPL = True
except ImportError:
    HAVE_MPL = False

PNG = b"\x89PNG\r\n\x1a\n"
SECRETS = {"jira_email": "bot@example.com", "jira_api_token": "token", "slack_webhook_url": "https://hooks.slack.com/x"}


def active(**kw):
    return cfg(jira_mode="create", jira_base_url="https://acme.atlassian.net", slack_mode="send",
               slack_channel="#mongodb-alerts", **kw)


def summary(store):
    return store.get_text(LAYOUT.cluster_report(DAY, "cluster-summary.md"))


@unittest.skipUnless(HAVE_MPL, "matplotlib not installed")
class RendererTest(unittest.TestCase):
    def setUp(self):
        self.mod = skills.load_skill_module("notification-preview", "notification_preview")
        self.s = n.settings(active(slack_mentions="<!subteam^S0123ABC|dba-oncall>"))
        self.items = n.parse_findings(SUMMARY, "cluster-summary.md")
        for i in self.items:
            i["fingerprint"] = n.fingerprint(i, "production", "Cluster0")
        self.links = {"cluster summary": "s3://b/p/cluster-summary.md"}

    def test_slack_and_jira_png_from_pipeline_json(self):
        payload = n.slack_payload(self.items[1:], self.s, DAY, self.links)
        fields = n.jira_fields(self.items[0], self.s, DAY, self.links)
        with tempfile.TemporaryDirectory() as tmp:
            slack, jira = f"{tmp}/s.png", f"{tmp}/j.png"
            self.assertTrue(self.mod.render_slack_preview({"messages": [payload]}, slack))
            self.assertTrue(self.mod.render_jira_preview({"issueUpdates": [{"fields": fields}]}, jira))
            for path in (slack, jira):
                data = Path(path).read_bytes()
                self.assertTrue(data.startswith(PNG))
                self.assertLess(len(data), 400_000)

    def test_empty_inputs_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(self.mod.render_slack_preview({"messages": []}, f"{tmp}/s.png"))
            self.assertFalse(self.mod.render_jira_preview({"issueUpdates": []}, f"{tmp}/j.png"))

    def test_mrkdwn_runs(self):
        runs = self.mod.slack_runs("*P1 — x* <@U1> `a.b` &amp; <https://e.com|site>")
        self.assertIn(("P1 — x", "bold"), runs)
        self.assertIn(("@U1", "mention"), runs)
        self.assertIn(("a.b", "code"), runs)
        self.assertIn(("site", "link"), runs)

    def test_section_is_idempotent_and_has_no_priority_tokens(self):
        section = self.mod.section_markdown([{"title": "Slack message", "image": "data:image/png;base64,AAAA"}])
        once = self.mod.append_section("# S\n", section)
        self.assertEqual(once, self.mod.append_section(once, section))
        self.assertEqual(once.count(self.mod.START), 1)
        self.assertEqual(n.parse_findings(section, "x"), [])


@unittest.skipUnless(HAVE_MPL, "matplotlib not installed")
class PipelineTest(unittest.TestCase):
    def test_active_channels_embed_both_previews_last(self):
        store, http = base_store(), FakeJira()
        result = n.run(active(), DAY, store=store, http=http, secrets=SECRETS)
        self.assertEqual(result["previews"], {"slack": "rendered", "jira": "rendered"})
        self.assertNotIn("_preview", json.dumps(result))  # payloads never leak into notifications.json
        text = summary(store)
        tail = text.split(previews.START)[1]
        self.assertTrue(text.rstrip().endswith(previews.END))
        self.assertLess(text.index(sl.RELATED_END), text.index(previews.START))
        self.assertIn("### Slack message", tail)
        self.assertIn("### Jira issues", tail)
        self.assertIn("created: OPS-1", tail)
        self.assertIn("sent to #mongodb-alerts", tail)
        uri = tail.split("![Jira issues](")[1].split(")")[0]
        self.assertTrue(base64.b64decode(uri.split(",", 1)[1]).startswith(PNG))
        self.assertIn("Preview images", text.split(sl.RELATED_START)[1])

    def test_rerun_keeps_previews_and_parser_ignores_them(self):
        store, http = base_store(), FakeJira()
        n.run(active(), DAY, store=store, http=http, secrets=SECRETS)
        first = summary(store)
        again = n.run(active(), DAY, store=store, http=http, secrets=SECRETS)  # dedup: nothing new
        self.assertNotIn("previews", again)
        self.assertEqual(len(http.created), 1)
        second = summary(store)
        self.assertEqual(second.count(previews.START), 1)
        self.assertEqual(first.split(previews.START)[1], second.split(previews.START)[1])  # kept as is
        sl.update_related_documents(store, LAYOUT, DAY)  # report stage re-run keeps previews last
        self.assertTrue(summary(store).rstrip().endswith(previews.END))
        found, _ = n.collect_findings(store, LAYOUT, DAY, n.settings(active()))
        self.assertEqual(sorted(f["priority"] for f in found), ["P0", "P1", "P2"])

    def test_json_mode_previews_export_files(self):
        store = base_store()
        n.run(cfg(jira_mode="json", slack_mode="json"), DAY, store=store)
        tail = summary(store).split(previews.START)[1]
        self.assertIn("[jira-issues.json](jira-issues.json), not created", tail)
        self.assertIn("[slack-messages.json](slack-messages.json), not sent", tail)

    def test_only_active_channel_and_disable_switch(self):
        store = base_store()
        n.run(cfg(jira_mode="json"), DAY, store=store)
        tail = summary(store).split(previews.START)[1]
        self.assertIn("### Jira issues", tail)
        self.assertNotIn("### Slack message", tail)
        store = base_store()
        n.run(cfg(jira_mode="json", slack_mode="json", notify_preview_images="false"), DAY, store=store)
        self.assertNotIn(previews.START, summary(store))
        self.assertFalse(store.exists(LAYOUT.cluster_report(DAY, previews.STORE_FILE)))


if __name__ == "__main__":
    unittest.main()
