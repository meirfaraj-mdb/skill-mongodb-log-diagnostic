"""Slack step: a clear log line for every run that produces no Slack message, and a counts-only message."""
import json
import sys
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from agent import notifications as n  # noqa: E402
from test_notifications import DAY, LAYOUT, SUMMARY, FakeJira, Store, base_store, cfg  # noqa: E402

NO_P1 = SUMMARY.replace("| **P1** | auth-failures", "| P2 | auth-failures")
WEBHOOK = {"slack_webhook_url": "https://hooks.slack.com/services/T/B/X"}


def tagged(logs, tag):
    """JSON bodies of the log lines carrying ``tag``."""
    out = []
    for line in logs.output:
        if tag + " " in line:
            out.append(json.loads(line.split(tag + " ", 1)[1]))
    return out


def run(conf, store, day=DAY, **kw):
    with unittest.TestCase().assertLogs("mongodb_log_agent", level="INFO") as logs:
        result = n.run(conf, day, store=store, **kw)
    return result, logs


class DisabledAndOffTest(unittest.TestCase):
    def test_1_both_channels_off_logs_skip(self):
        result, logs = run(cfg(jira_mode="off", slack_mode="off"), base_store())
        skip = tagged(logs, n.SLACK_SKIP_TAG)
        self.assertEqual(len(skip), 1)
        self.assertEqual((skip[0]["reason"], skip[0]["environment"], skip[0]["cluster"], skip[0]["log_date"]),
                         ("notifications_disabled", "production", "Cluster0", DAY))
        self.assertIn("MONGODB_LOG_DIAG_SLACK_MODE=off", skip[0]["message"])
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(result["slack"]["skipped"]["reason"], "notifications_disabled")
        self.assertFalse(tagged(logs, "[SLACK_MESSAGE]"))

    def test_1_report_stage_logs_when_notifications_are_not_run(self):
        from agent import report_stage
        for conf, reason in ((cfg(jira_mode="off", slack_mode="off"), "notifications_disabled"),
                             (cfg(slack_mode="json", notify_after_report=False), "notify_after_report_off")):
            with self.assertLogs("mongodb_log_agent", level="INFO") as logs:
                self.assertIsNone(report_stage._run_notifications(conf, DAY, base_store()))
            self.assertEqual([x["reason"] for x in tagged(logs, n.SLACK_SKIP_TAG)], [reason])
        self.assertIn("stage=notify", tagged(logs, n.SLACK_SKIP_TAG)[0]["message"])
        with mock.patch.object(n, "run", side_effect=RuntimeError("boom")), \
                self.assertLogs("mongodb_log_agent", level="INFO") as logs:
            out = report_stage._run_notifications(cfg(slack_mode="json"), DAY, base_store())
        self.assertEqual(out["status"], "failed")
        self.assertEqual(tagged(logs, n.SLACK_SKIP_TAG)[0]["reason"], "notifications_failed")

    def test_2_slack_off_with_jira_on(self):
        result, logs = run(cfg(jira_mode="json", slack_mode="off"), base_store())
        skip = tagged(logs, n.SLACK_SKIP_TAG)
        self.assertEqual([s["reason"] for s in skip], ["slack_mode_off"])
        self.assertIn("MONGODB_LOG_DIAG_SLACK_MODE=off", skip[0]["message"])
        self.assertEqual(result["slack"]["skipped"]["reason"], "slack_mode_off")

    def test_2_environment_override_is_named(self):
        conf = cfg(environment="dev", jira_mode="json", slack_mode="json",
                   notify_env_overrides={"dev": {"slack_mode": "off"}})
        _, logs = run(conf, base_store())
        skip = tagged(logs, n.SLACK_SKIP_TAG)[0]
        self.assertEqual(skip["reason"], "slack_mode_off")
        self.assertIn("notify_env_overrides.dev.slack_mode=off", skip["message"])

    def test_2_defaulted_channel_not_configured(self):
        s = n.settings(cfg(jira_mode="json", slack_mode="json"))
        s["not_configured"]["slack"] = "no Slack secret"
        self.assertEqual(n.slack_off_reason(s)[0], "slack_not_configured")
        self.assertIn("no Slack secret", n.slack_off_reason(s)[1])


class CountsOnlyTest(unittest.TestCase):
    def test_3_no_p1_sends_counts_of_each_priority(self):
        store = base_store(NO_P1)
        result, logs = run(cfg(slack_mode="json", slack_mentions="<!subteam^S1>"), store)
        msg = json.loads(store.items[LAYOUT.cluster_report(DAY, n.SLACK_EXPORT_FILE)])["messages"][0]
        self.assertEqual(tagged(logs, "[SLACK_MESSAGE]"), [msg])
        self.assertFalse(tagged(logs, n.SLACK_SKIP_TAG))
        self.assertEqual("[PRODUCTION] Cluster0 — " + DAY + ": P0 1, P1 0, P2 2, P3 0", msg["text"])
        text = json.dumps(msg, ensure_ascii=False)
        for line in ("Highest: Critical(P0) - 1*", "High: Warning(P1) - 0*", "Medium: Follow-up Required(P2) - 2*",
                     "Low: Required to examine &amp; Prioritize (P3) - 0*"):
            self.assertIn(line, text)
        self.assertNotIn("subteam", text)  # nothing to act on: no mention
        self.assertTrue(result["slack"]["counts_only"])
        self.assertEqual(result["slack"]["counts"], {"P0": 1, "P1": 0, "P2": 2, "P3": 0})
        ledger = json.loads(store.items[n.ledger_key(LAYOUT, n.settings(cfg()))])
        self.assertEqual(ledger["slack"][n.COUNTS_ONLY_KEY]["last_sent"], DAY)

    def test_3_counts_message_once_per_day_with_clear_log(self):
        store = base_store(NO_P1)
        run(cfg(slack_mode="json"), store)
        result, logs = run(cfg(slack_mode="json"), store)
        self.assertFalse(tagged(logs, "[SLACK_MESSAGE]"))
        skip = tagged(logs, n.SLACK_SKIP_TAG)[0]
        self.assertEqual(skip["reason"], "counts_message_already_sent")
        self.assertIn("ledger", skip["message"])
        self.assertEqual(result["slack"]["suppressed"][0]["reason"], "already_sent_for_day")

    def test_3_no_findings_table_still_sends_counts(self):
        store = Store({LAYOUT.cluster_report(DAY, "manifest.json"): json.dumps({"reports": []})})
        _, logs = run(cfg(slack_mode="json"), store)
        text = json.dumps(tagged(logs, "[SLACK_MESSAGE]")[0])
        self.assertIn("Highest: Critical(P0) - 0", text)
        self.assertIn("No Critical(P0) or Warning(P1) finding.", text)
        self.assertIn("No cluster summary or node report with a findings table", text)

    def test_3_counts_message_is_posted_in_send_mode(self):
        http = FakeJira()
        result, _ = run(cfg(slack_mode="send"), base_store(NO_P1), http=http, secrets=WEBHOOK)
        self.assertTrue(result["slack"]["sent"])
        self.assertIn("P1 0", http.slack["text"])


class AlreadySentTest(unittest.TestCase):
    def test_4_same_day_rerun_logs_each_suppressed_finding(self):
        store, http = base_store(), FakeJira()
        conf = cfg(slack_mode="send")
        run(conf, store, http=http, secrets=WEBHOOK)
        result, logs = run(conf, store, http=http, secrets=WEBHOOK)
        self.assertFalse(tagged(logs, "[SLACK_MESSAGE]"))
        skip = tagged(logs, n.SLACK_SKIP_TAG)
        self.assertEqual([s["reason"] for s in skip], ["already_sent"])
        self.assertIn(f"1 finding(s) already sent for {DAY}", skip[0]["message"])
        self.assertIn("ledger.json", skip[0]["message"])
        entry = skip[0]["suppressed"][0]
        self.assertEqual((entry["priority"], entry["finding"], entry["last_sent"], entry["reason"]),
                         ("P1", "Repeated authentication failures", DAY, "already_sent_for_day"))
        detail = tagged(logs, n.SLACK_SUPPRESSED_TAG)[0]
        self.assertFalse(detail["message_sent"])
        self.assertEqual(detail["findings"][0]["fingerprint"], entry["fingerprint"])
        self.assertEqual(result["slack"]["skipped"]["reason"], "already_sent")

    def test_4_repeat_window_gives_next_allowed_date(self):
        store, http = base_store(), FakeJira()
        conf = cfg(slack_mode="json", slack_repeat_after_days=3)
        run(conf, store, http=http)
        store.items[LAYOUT.cluster_report("2026-11-03", "cluster-summary.md")] = SUMMARY
        _, logs = run(conf, store, day="2026-11-03", http=http)
        skip = tagged(logs, n.SLACK_SKIP_TAG)[0]
        self.assertIn("REPEAT_AFTER_DAYS=3, next on 2026-11-05", skip["message"])
        self.assertEqual(skip["suppressed"][0]["next_allowed"], "2026-11-05")

    def test_4_partial_suppression_sends_and_logs_detail(self):
        store, http = base_store(), FakeJira()
        conf = cfg(slack_mode="json", slack_priorities="P1,P2")
        settings = n.settings(conf)
        fp = n.fingerprint(n.parse_findings(SUMMARY, "cluster-summary.md")[1], settings["environment"],
                           settings["cluster"])
        store.items[n.ledger_key(LAYOUT, settings)] = json.dumps({"slack": {fp: {"last_sent": DAY}}})
        result, logs = run(conf, store, http=http)
        self.assertEqual(len(tagged(logs, "[SLACK_MESSAGE]")), 1)
        self.assertFalse(tagged(logs, n.SLACK_SKIP_TAG))
        detail = tagged(logs, n.SLACK_SUPPRESSED_TAG)[0]
        self.assertTrue(detail["message_sent"])
        self.assertEqual([f["fingerprint"] for f in detail["findings"]], [fp])

    def test_send_failure_is_logged_as_skip(self):
        class Fail(FakeJira):
            def __call__(self, method, url, headers, body, timeout):
                return 500, "boom"
        result, logs = run(cfg(slack_mode="send"), base_store(), http=Fail(), secrets=WEBHOOK)
        self.assertEqual(tagged(logs, n.SLACK_SKIP_TAG)[0]["reason"], "send_failed")
        self.assertFalse(result["slack"]["sent"])


class RelatedDocumentsTest(unittest.TestCase):
    def test_summary_explains_counts_only_and_already_sent(self):
        store = base_store(NO_P1)
        run(cfg(slack_mode="json"), store)
        text = store.items[LAYOUT.cluster_report(DAY, "cluster-summary.md")]
        self.assertNotIn("No Slack item for this day", text)
        store, http = base_store(), FakeJira()
        run(cfg(slack_mode="send"), store, http=http, secrets=WEBHOOK)
        run(cfg(slack_mode="send"), store, http=http, secrets=WEBHOOK)
        text = store.items[LAYOUT.cluster_report(DAY, "cluster-summary.md")]
        self.assertIn("Slack not sent: Slack P1 findings not repeated: 1 findings already sent", text)


if __name__ == "__main__":
    unittest.main()
