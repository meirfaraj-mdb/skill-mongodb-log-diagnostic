"""Slack bot token from a dedicated secret (SLACK_SECRET_ID / SLACK_CONFIG_FILE) and the Atlas project
(group) name in the notifications.

python3 -m unittest discover -s tests -p 'test_slack_secret_and_group.py'   (from the repository root)
All identifiers are placeholders.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import notifications as n  # noqa: E402
from tests.test_notifications import DAY, LAYOUT, base_store, cfg  # noqa: E402

BOT_TOKEN = "xoxb-fake-token"
WEBHOOK = "https://hooks.slack.com/services/T/B/X"
SLACK_SECRET_ID = "projects/example-project/secrets/example-slack-secret/versions/latest"
JIRA_SECRET_ID = "projects/example-project/secrets/example-jira-secret/versions/latest"


class FakeSlackApi:
    def __init__(self, response=None):
        self.calls = []
        self.response = response or {"ok": True}

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append({"method": method, "url": url, "headers": headers, "body": body})
        return 200, self.response


def _files(**payloads):
    tmp = tempfile.TemporaryDirectory()
    env = {}
    for env_name, payload in payloads.items():
        path = Path(tmp.name) / f"{env_name}.json"
        path.write_text(json.dumps(payload))
        env[env_name] = str(path)
    return tmp, env


class SlackSecretTests(unittest.TestCase):
    def setUp(self):
        n._GROUP_NAMES.clear()

    def test_dedicated_slack_secret_with_aliases(self):
        tmp, env = _files(SLACK_CONFIG_FILE={"token": BOT_TOKEN, "channel": "C0123ABC", "signing_secret": "x"})
        with tmp, mock.patch.dict(os.environ, env, clear=True):
            secrets = n.load_secrets({})
        self.assertEqual(secrets, {"slack_bot_token": BOT_TOKEN, "slack_channel": "C0123ABC"})

    def test_dedicated_slack_secret_replaces_slack_keys_of_the_jira_secret(self):
        tmp, env = _files(NOTIFICATION_CONFIG_FILE={"email": "bot@example.com", "api_token": "jira-token",
                                                    "slack_webhook_url": WEBHOOK},
                          SLACK_CONFIG_FILE={"slack_bot_token": BOT_TOKEN})
        with tmp, mock.patch.dict(os.environ, env, clear=True):
            secrets = n.load_secrets({})
        self.assertEqual(secrets, {"jira_email": "bot@example.com", "jira_api_token": "jira-token",
                                   "slack_bot_token": BOT_TOKEN})

    def test_without_slack_secret_the_notification_secret_is_still_used(self):
        tmp, env = _files(NOTIFICATION_CONFIG_FILE={"slack_bot_token": BOT_TOKEN})
        with tmp, mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(n.load_secrets({}), {"slack_bot_token": BOT_TOKEN})

    def test_slack_only_run_never_reads_the_jira_secret(self):
        storage = mock.MagicMock()
        storage.load_secret.return_value = {"token": BOT_TOKEN}
        env = {"SLACK_SECRET_ID": SLACK_SECRET_ID, "NOTIFICATION_SECRET_ID": JIRA_SECRET_ID}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("agent.skills.gcp_storage", return_value=storage):
            secrets = n.load_secrets({}, cloud="gcp", jira=False, slack=True)
        storage.load_secret.assert_called_once_with(SLACK_SECRET_ID)
        self.assertEqual(secrets, {"slack_bot_token": BOT_TOKEN})

    def test_jira_and_slack_secrets_are_both_read_when_both_are_live(self):
        storage = mock.MagicMock()
        storage.load_secret.side_effect = lambda sid: ({"jira_pat": "pat"} if sid == JIRA_SECRET_ID
                                                       else {"token": BOT_TOKEN})
        env = {"SLACK_SECRET_ID": SLACK_SECRET_ID, "NOTIFICATION_SECRET_ID": JIRA_SECRET_ID}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("agent.skills.gcp_storage", return_value=storage):
            secrets = n.load_secrets({}, cloud="gcp")
        self.assertEqual(secrets, {"jira_pat": "pat", "slack_bot_token": BOT_TOKEN})

    def test_unknown_or_conflicting_slack_keys_are_rejected(self):
        for payload in ({"token": BOT_TOKEN, "jira_pat": "nope"},
                        {"token": BOT_TOKEN, "slack_bot_token": "xoxb-other"}):
            tmp, env = _files(SLACK_CONFIG_FILE=payload)
            with tmp, mock.patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError):
                n.load_secrets({})

    def test_slack_secret_alone_is_a_credential_source_for_slack_only(self):
        with mock.patch.dict(os.environ, {"SLACK_SECRET_ID": SLACK_SECRET_ID}, clear=True):
            self.assertTrue(n._credential_source("slack"))
            self.assertFalse(n._credential_source("jira"))

    def test_send_with_bot_token_channel_from_secret_and_group_name(self):
        store, api = base_store(), FakeSlackApi()
        conf = cfg(slack_mode="send", group_id="5f0000000000000000000001", group_name="Payments Prod")
        tmp, env = _files(SLACK_CONFIG_FILE={"token": BOT_TOKEN, "channel": "C0123ABC"})
        with tmp, mock.patch.dict(os.environ, env, clear=True):
            out = n.run(conf, DAY, store=store, http=api)
        self.assertTrue(out["slack"]["sent"], out["slack"])
        self.assertEqual(out["slack"]["auth"], "bot_token")
        self.assertEqual(out["group"], "Payments Prod (5f0000000000000000000001)")
        call = api.calls[-1]
        self.assertEqual(call["url"], "https://slack.com/api/chat.postMessage")
        self.assertEqual(call["headers"]["Authorization"], "Bearer " + BOT_TOKEN)
        self.assertEqual(call["body"]["channel"], "C0123ABC")
        self.assertIn("Payments Prod / Cluster0", call["body"]["text"])
        self.assertIn("5f0000000000000000000001", json.dumps(call["body"]["blocks"]))

    def test_env_channel_wins_over_secret_channel(self):
        store, api = base_store(), FakeSlackApi()
        tmp, env = _files(SLACK_CONFIG_FILE={"token": BOT_TOKEN, "channel": "C0123ABC"})
        with tmp, mock.patch.dict(os.environ, env, clear=True):
            n.run(cfg(slack_mode="send", slack_channel="#mongo-alerts"), DAY, store=store, http=api)
        self.assertEqual(api.calls[-1]["body"]["channel"], "#mongo-alerts")

    def test_bot_token_without_channel_fails_clearly(self):
        tmp, env = _files(SLACK_CONFIG_FILE={"token": BOT_TOKEN})
        with tmp, mock.patch.dict(os.environ, env, clear=True):
            out = n.run(cfg(slack_mode="send"), DAY, store=base_store(), http=FakeSlackApi())
        self.assertIn("channel", out["slack"]["errors"][0]["error"])

    def test_slack_api_error_gets_a_hint(self):
        tmp, env = _files(SLACK_CONFIG_FILE={"token": BOT_TOKEN, "channel": "C0123ABC"})
        with tmp, mock.patch.dict(os.environ, env, clear=True):
            out = n.run(cfg(slack_mode="send"), DAY, store=base_store(),
                        http=FakeSlackApi({"ok": False, "error": "not_in_channel"}))
        self.assertFalse(out["slack"]["sent"])
        self.assertIn("invite the Slack app", out["slack"]["errors"][0]["error"])


class GroupNameTests(unittest.TestCase):
    def setUp(self):
        n._GROUP_NAMES.clear()

    def test_json_payload_and_jira_export_name_the_group(self):
        store = base_store()
        n.run(cfg(slack_mode="json", jira_mode="json", group_name="Payments Prod"), DAY, store=store)
        slack = json.loads(store.items[LAYOUT.cluster_report(DAY, n.SLACK_EXPORT_FILE)])["messages"][0]
        self.assertTrue(slack["text"].startswith("[PRODUCTION] Payments Prod / Cluster0 — " + DAY))
        self.assertIn("Atlas project (group): *Payments Prod*", json.dumps(slack["blocks"]))
        jira = json.loads(store.items[LAYOUT.cluster_report(DAY, n.JIRA_EXPORT_FILE)])
        self.assertIn("*Atlas project (group):* Payments Prod", jira["issueUpdates"][0]["fields"]["description"])

    def test_group_id_is_shown_when_the_name_is_unknown(self):
        store = base_store()
        n.run(cfg(slack_mode="json", group_id="5f0000000000000000000002"), DAY, store=store)
        slack = json.loads(store.items[LAYOUT.cluster_report(DAY, n.SLACK_EXPORT_FILE)])["messages"][0]
        self.assertIn("5f0000000000000000000002 / Cluster0", slack["text"])

    def test_no_group_no_project_line(self):
        store = base_store()
        n.run(cfg(slack_mode="json"), DAY, store=store)
        slack = json.loads(store.items[LAYOUT.cluster_report(DAY, n.SLACK_EXPORT_FILE)])["messages"][0]
        self.assertEqual(slack["text"], f"[PRODUCTION] Cluster0 — {DAY}: P0 1, P1 1, P2 1, P3 0")
        self.assertNotIn("Atlas project", json.dumps(slack["blocks"]))

    def test_group_name_resolved_from_atlas_once(self):
        client = mock.MagicMock()
        client.get_json.return_value = {"id": "g1", "name": "Resolved Project"}
        atlas = mock.MagicMock()
        atlas.AtlasClient.return_value = client
        conf = cfg(group_id="g1", atlas_public_key="pub", atlas_private_key="priv")
        with mock.patch("agent.skills.atlas_logs", return_value=atlas):
            for _ in range(2):
                s = n.settings(conf)
                n.resolve_group(s, conf)
                self.assertEqual(s["group"], "Resolved Project")
        client.get_json.assert_called_once_with("/groups/g1")

    def test_atlas_failure_falls_back_to_the_id(self):
        atlas = mock.MagicMock()
        atlas.AtlasClient.return_value.get_json.side_effect = RuntimeError("down")
        conf = cfg(group_id="g2", atlas_public_key="pub", atlas_private_key="priv")
        with mock.patch("agent.skills.atlas_logs", return_value=atlas):
            s = n.settings(conf)
            n.resolve_group(s, conf)
        self.assertEqual(n.group_label(s), "g2")

    def test_summary_template_group_placeholder(self):
        s = n.settings(cfg(jira_mode="json", group_name="Payments Prod",
                           jira_summary_template="[{environment}] {group}/{cluster}: {finding}"))
        item = {"priority": "P0", "finding": "COLLSCAN", "fingerprint": "abc", "origin": "x", "nodes": "",
                "evidence": "", "impact": "", "action": "", "confidence": ""}
        self.assertEqual(n.jira_fields(item, s, DAY, {})["summary"], "[PRODUCTION] Payments Prod/Cluster0: COLLSCAN")


if __name__ == "__main__":
    unittest.main()
