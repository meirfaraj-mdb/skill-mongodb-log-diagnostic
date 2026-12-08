"""CodeQL py/clear-text-logging-sensitive-data / py/clear-text-storage-sensitive-data (alerts 28-34).

Credential values (Slack bot token, webhook URL, channel of the Slack config file, Jira credentials) must
never reach a log line, notifications.json, slack-messages.json or a printed result. The channel of the
Slack config file is used only in the body posted to Slack. Test variables avoid names that CodeQL treats as
sensitive (alert 35: a parameter named like a secret written by the _files() fixture helper).
"""
import contextlib
import io
import json
import logging
import os
import unittest
from unittest import mock

from agent import notifications as n
from agent import redaction
from tests.test_notifications import DAY, base_store, cfg
from tests.test_slack_secret_and_group import BOT_TOKEN, WEBHOOK, FakeSlackApi, _files

FILE_CHANNEL = "C9FILECHANNEL"  # channel stored in the Slack config file
JIRA_TOKEN = "jira-api-token-value"


class NoCredentialInLogsOrFiles(unittest.TestCase):
    def setUp(self):
        n._GROUP_NAMES.clear()

    def _run(self, conf, slack_file, http):
        tmp, env = _files(SLACK_CONFIG_FILE=slack_file)
        store = base_store()
        with tmp, mock.patch.dict(os.environ, env, clear=True), \
                self.assertLogs("mongodb_log_agent", level="INFO") as logs:
            logging.getLogger("mongodb_log_agent").info("start")
            out = n.run(conf, DAY, store=store, http=http)
        return out, store, "\n".join(logs.output)

    def _assert_clean(self, *texts, forbidden=(BOT_TOKEN, FILE_CHANNEL, WEBHOOK, JIRA_TOKEN)):
        for text in texts:
            for value in forbidden:
                self.assertNotIn(value, text)

    def test_bot_token_send_channel_from_slack_file(self):
        api = FakeSlackApi()
        out, store, logs = self._run(cfg(slack_mode="send"), {"token": BOT_TOKEN, "channel": FILE_CHANNEL}, api)
        self.assertTrue(out["slack"]["sent"], out["slack"])
        self.assertEqual(api.calls[-1]["body"]["channel"], FILE_CHANNEL)  # still delivered to that channel
        self.assertEqual(out["slack"]["channel_source"], "Slack secret")
        self._assert_clean(logs, json.dumps(out, default=str), *store.items.values())

    def test_json_mode_export_has_no_file_channel(self):
        out, store, logs = self._run(cfg(slack_mode="json"), {"token": BOT_TOKEN, "channel": FILE_CHANNEL},
                                     FakeSlackApi())
        self._assert_clean(logs, json.dumps(out, default=str), *store.items.values())

    def test_webhook_send(self):
        out, store, logs = self._run(cfg(slack_mode="send"), {"slack_webhook_url": WEBHOOK}, FakeSlackApi())
        self.assertTrue(out["slack"]["sent"], out["slack"])
        self._assert_clean(logs, json.dumps(out, default=str), *store.items.values())

    def test_failed_post_does_not_echo_credentials(self):
        api = FakeSlackApi({"ok": False, "error": "invalid_auth " + BOT_TOKEN})
        out, store, logs = self._run(cfg(slack_mode="send"), {"token": BOT_TOKEN, "channel": FILE_CHANNEL}, api)
        self.assertFalse(out["slack"]["sent"])
        self._assert_clean(logs, json.dumps(out, default=str), *store.items.values())


class RedactionTests(unittest.TestCase):
    def test_redact_keys_and_values(self):
        value = {"slack_bot_token": BOT_TOKEN, "jira_api_token": JIRA_TOKEN, "input_tokens": 1200,
                 "nested": [{"note": f"posted with {WEBHOOK}"}, "Authorization: Bearer abcdefghijklmnop1234"],
                 "auth": "bot_token", "cluster": "Cluster0"}
        text = redaction.dumps(value)
        for value in (BOT_TOKEN, JIRA_TOKEN, WEBHOOK, "abcdefghijklmnop1234"):
            self.assertNotIn(value, text)
        out = json.loads(text)
        self.assertEqual((out["input_tokens"], out["auth"], out["cluster"]), (1200, "bot_token", "Cluster0"))

    def test_printed_pipeline_result_is_redacted(self):
        from agent import handler
        result = {"notify": {"slack": {"note": f"token {BOT_TOKEN}"}, "slack_webhook_url": WEBHOOK}}
        buf = io.StringIO()
        with mock.patch.object(handler, "run_pipeline", return_value=result), contextlib.redirect_stdout(buf):
            handler.main(["--stage", "notify", "--log-date", DAY])
        self.assertNotIn(BOT_TOKEN, buf.getvalue())
        self.assertNotIn(WEBHOOK, buf.getvalue())


if __name__ == "__main__":
    unittest.main()
