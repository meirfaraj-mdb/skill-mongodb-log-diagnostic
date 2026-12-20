"""P0 -> Jira / P1 -> Slack notifications: 3 modes each, per-environment config, de-duplication."""
import json
import sys
import unittest
import urllib.parse
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent import notifications as n  # noqa: E402
from agent.common import Layout  # noqa: E402

DAY = "2026-11-02"
LAYOUT = Layout("atlas-logs")
SUMMARY = """# Cluster summary

## Executive summary

- Two risks.

## Prioritized findings

| Priority | Key | Finding | Nodes | Evidence | Impact | Recommended action | Confidence |
|---|---|---|---|---|---|---|---|
| P0 | collscan-shop.orders-abcdef12 | COLLSCAN on `shop.orders` query hash ABCDEF12 | node-0, node-1 | 1,204 slow ops, ratio 52,000 | p99 4.2 s | Test index candidate with explain | High |
| **P1** | auth-failures | Repeated authentication failures | node-2 | 310 AuthenticationFailed | login errors | Rotate credentials of the failing client | Medium |
| P2 | tls-warn | TLS warnings | node-0 | 12 | none | monitor | Low |
"""


class Store:
    def __init__(self, items=None):
        self.items = dict(items or {})

    def exists(self, key): return key in self.items
    def get_text(self, key): return self.items[key]
    def uri(self, key): return "mock://" + key
    def put_text(self, key, value, content_type):
        self.items[key] = value
        return self.uri(key)


def base_store(summary=SUMMARY):
    return Store({LAYOUT.cluster_report(DAY, "cluster-summary.md"): summary,
                  LAYOUT.cluster_report(DAY, "manifest.json"): json.dumps(
                      {"cluster_summary_source": "extract", "reports": []})})


def cfg(**kw):
    return {"prefix": "atlas-logs", "cluster_name": "Cluster0", "environment": "production",
            "jira_project_key": "OPS", "jira_mode": "off", "slack_mode": "off", **kw}


class FakeJira:
    def __init__(self, existing=None):
        self.existing, self.created, self.calls = dict(existing or {}), [], []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url))
        if "search" in url:
            label = next((v for v in self.existing if v in url), None)
            return 200, {"issues": [{"key": self.existing[label]}] if label else []}
        if url.endswith("/rest/api/2/issue"):
            self.created.append(body["fields"])
            key = f"OPS-{len(self.created)}"
            fp = next(lb for lb in body["fields"]["labels"] if lb.startswith("mldiag-") and "env-" not in lb)
            self.existing[fp] = key
            return 201, {"key": key}
        if url.startswith("https://hooks.slack.com/"):
            self.slack = body
            return 200, "ok"
        return 404, {}


class ParsingTest(unittest.TestCase):
    def test_table_rows(self):
        found = n.parse_findings(SUMMARY, "cluster-summary.md")
        self.assertEqual([f["priority"] for f in found], ["P0", "P1", "P2"])
        self.assertEqual(found[0]["key"], "collscan-shop.orders-abcdef12")
        self.assertIn("Test index candidate", found[0]["action"])

    def test_headings_and_bullets_fallback(self):
        md = "## Executive summary\n\n### P0 — Primary unreachable\n\nElections on node-0.\n\n## Other\n\n- **P1** Slow `shop.items`: 30 ops\n"
        found = n.parse_findings(md, "x")
        self.assertEqual([(f["priority"], f["finding"]) for f in found],
                         [("P0", "Primary unreachable"), ("P1", "Slow `shop.items`")])
        self.assertIn("Elections", found[0]["evidence"])

    def test_fingerprint_ignores_counts_and_priority_but_not_environment(self):
        a = {"finding": "COLLSCAN on `shop.orders` hash ABCDEF12", "evidence": "1204 ops"}
        b = {"finding": "Collection scan COLLSCAN on `shop.orders` hash abcdef12 grew", "evidence": "999 ops"}
        self.assertEqual(n.fingerprint(a, "production", "C"), n.fingerprint(b, "production", "C"))
        self.assertNotEqual(n.fingerprint(a, "production", "C"), n.fingerprint(a, "staging", "C"))


class JiraModesTest(unittest.TestCase):
    def test_default_modes_are_json_and_send_nothing(self):
        from unittest import mock
        store, http = base_store(), FakeJira()
        unset = cfg(jira_mode="", slack_mode="")  # empty = mode not set
        with mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("NOTIFICATION_SECRET_ID", None), env.pop("NOTIFICATION_CONFIG_FILE", None)
            s = n.settings(unset)
            out = n.run(unset, DAY, store=store, http=http)
        self.assertEqual((s["jira_mode"], s["slack_mode"]), ("json", "json"))
        self.assertEqual((out["jira_mode"], out["slack_mode"]), ("json", "json"))
        self.assertEqual(out["status"], "ok")
        self.assertNotIn("not_configured", out)
        self.assertEqual(http.calls, [])  # json mode never calls Jira or Slack
        jira = json.loads(store.items[LAYOUT.cluster_report(DAY, n.JIRA_EXPORT_FILE)])
        self.assertEqual(len(jira["issueUpdates"]), 1)  # P0 only
        slack = json.loads(store.items[LAYOUT.cluster_report(DAY, n.SLACK_EXPORT_FILE)])
        self.assertIn("Repeated authentication failures", json.dumps(slack["messages"][0]))

    def test_default_json_without_project_key_exports_both(self):
        store = base_store()
        conf = {"prefix": "atlas-logs", "cluster_name": "C"}
        out = n.run(conf, DAY, store=store)
        self.assertTrue(n.enabled(conf))
        self.assertEqual((out["jira_mode"], out["slack_mode"]), ("json", "json"))
        self.assertNotIn("not_configured", out)
        self.assertIn(LAYOUT.cluster_report(DAY, n.SLACK_EXPORT_FILE), store.items)
        jira = json.loads(store.items[LAYOUT.cluster_report(DAY, n.JIRA_EXPORT_FILE)])
        self.assertTrue(jira["issueUpdates"])
        self.assertNotIn("project", jira["issueUpdates"][0]["fields"])  # chosen at import time

    def test_explicit_json_without_project_key_is_valid(self):
        s = n.settings({"jira_mode": "json", "cluster_name": "C"})
        self.assertEqual(s["jira_mode"], "json")
        with self.assertRaises(ValueError):  # a key that is set is still checked
            n.settings({"jira_mode": "json", "jira_project_key": "not a key", "cluster_name": "C"})

    def test_environment_defaults_to_production(self):
        import os
        from unittest import mock
        with mock.patch.dict("os.environ"):
            os.environ.pop("MONGODB_LOG_DIAG_ENVIRONMENT", None)
            self.assertEqual(n.environment_name({}), "production")
            self.assertEqual(n.settings({"cluster_name": "C"})["environment"], "production")
        self.assertEqual(n.environment_name({"environment": "Staging"}), "staging")

    def test_needs_run_detects_outdated_result(self):
        store = base_store()
        conf = {"prefix": "atlas-logs", "cluster_name": "C"}  # defaults: production, json/json
        self.assertEqual(n.needs_run(conf, store, LAYOUT, DAY), "missing")
        key = LAYOUT.cluster_report(DAY, n.RESULT_FILE)
        store.items[key] = json.dumps({"status": "ok", "environment": "production", "jira_mode": "off",
                                       "slack_mode": "json", "not_configured": {"jira": "JIRA_PROJECT_KEY"}})
        self.assertIn("jira_mode", n.needs_run(conf, store, LAYOUT, DAY))  # older version skipped Jira
        n.run(conf, DAY, store=store)
        self.assertIsNone(n.needs_run(conf, store, LAYOUT, DAY))
        self.assertIn(LAYOUT.cluster_report(DAY, n.JIRA_EXPORT_FILE), store.items)

    def test_related_documents_written_when_notifications_off(self):
        from agent import summary_links as sl
        store = base_store()
        out = n.run(cfg(), DAY, store=store)  # jira_mode=off, slack_mode=off
        self.assertEqual(out["status"], "disabled")
        text = store.items[LAYOUT.cluster_report(DAY, "cluster-summary.md")]
        self.assertIn(sl.RELATED_START, text)
        self.assertIn("turned off", text.split(sl.RELATED_START)[1])

    def test_live_modes_stay_opt_in(self):
        from unittest import mock
        conf = cfg(jira_mode="", slack_mode="", jira_base_url="https://acme.atlassian.net")
        with mock.patch.dict("os.environ", {"NOTIFICATION_SECRET_ID": "projects/p/secrets/s"}):
            s = n.settings(conf)
        self.assertEqual((s["jira_mode"], s["slack_mode"]), ("json", "json"))  # a secret never implies create/send

    def test_explicit_off_and_explicit_mode_stay_strict(self):
        from unittest import mock
        with mock.patch.dict("os.environ", {"NOTIFICATION_SECRET_ID": "projects/p/secrets/s"}):
            off = n.run(cfg(jira_mode="off", slack_mode="off"), DAY, store=base_store())
            self.assertEqual(off["status"], "disabled")
            self.assertNotIn("not_configured", off)
            with self.assertRaises(ValueError):  # explicit create without a base URL still fails loudly
                n.settings(cfg(jira_mode="create"))

    def test_json_mode_exports_once_then_ledger_dedupes(self):
        store = base_store()
        out = n.run(cfg(jira_mode="json", jira_assignee="5b10ac8d82e05b22cc7d4ef5", jira_labels="mongodb,prod"),
                    DAY, store=store)
        body = json.loads(store.items[LAYOUT.cluster_report(DAY, n.JIRA_EXPORT_FILE)])
        self.assertEqual(len(body["issueUpdates"]), 1)  # P0 only
        fields = body["issueUpdates"][0]["fields"]
        self.assertEqual(fields["project"], {"key": "OPS"})
        self.assertEqual(fields["assignee"], {"accountId": "5b10ac8d82e05b22cc7d4ef5"})
        self.assertEqual(fields["priority"], {"name": "Highest"})
        self.assertTrue(fields["summary"].startswith("[PRODUCTION] Cluster0: COLLSCAN"))
        self.assertIn("mldiag-env-production", fields["labels"])
        self.assertEqual(out["slack_mode"], "off")
        store.items[LAYOUT.cluster_report("2026-11-03", "cluster-summary.md")] = SUMMARY.replace("1,204", "1,500")
        out2 = n.run(cfg(jira_mode="json"), "2026-11-03", store=store)
        self.assertEqual(out2["jira"]["exported"], [])
        self.assertEqual(len(out2["jira"]["existing"]), 1)

    def test_create_mode_dedupes_with_jql(self):
        store, http = base_store(), FakeJira()
        conf = cfg(jira_mode="create", jira_base_url="https://acme.atlassian.net")
        secrets = {"jira_email": "bot@acme.com", "jira_api_token": "t"}
        out = n.run(conf, DAY, store=store, http=http, secrets=secrets)
        self.assertEqual(len(out["jira"]["created"]), 1)
        self.assertEqual(out["jira"]["created"][0]["url"], "https://acme.atlassian.net/browse/OPS-1")
        out2 = n.run(conf, DAY, store=base_store(), http=http, secrets=secrets)  # fresh ledger: JQL still dedupes
        self.assertEqual(out2["jira"]["created"], [])
        self.assertEqual(out2["jira"]["existing"][0]["key"], "OPS-1")
        self.assertEqual(len(http.created), 1)
        searches = [urllib.parse.unquote_plus(u) for _, u in http.calls if "search" in u]
        self.assertTrue(all('labels = "mongodb-log-diagnostic"' in u and "statusCategory" not in u
                            for u in searches))

    def test_search_failure_never_creates(self):
        store = base_store()
        http = lambda *a: (500, {})  # noqa: E731
        out = n.run(cfg(jira_mode="create", jira_base_url="https://j.example.com", jira_deployment="datacenter"),
                    DAY, store=store, http=http, secrets={"jira_pat": "x"})
        self.assertEqual(out["jira"]["created"], [])
        self.assertEqual(out["status"], "partial")

    def test_create_requires_credentials_and_project(self):
        with self.assertRaises(ValueError):  # create still needs the project key
            n.settings({"jira_mode": "create", "jira_base_url": "https://j.example.com", "cluster_name": "C"})
        out = n.run(cfg(jira_mode="create", jira_base_url="https://j.example.com"), DAY, store=base_store(),
                    http=FakeJira(), secrets={})
        self.assertIn("jira_email", out["jira"]["errors"][0]["error"])


class JiraWorld:
    """Jira fake with status/resolution/created, label search, key search and comments."""
    def __init__(self):
        self.issues, self.comments, self.created = [], [], []

    def add(self, labels, status="Open", category="new", resolution=None, created="2026-10-01"):
        key = f"OPS-{len(self.issues) + 1}"
        self.issues.append({"key": key, "labels": set(labels), "fields": {
            "status": {"name": status, "statusCategory": {"key": category}},
            "resolution": {"name": resolution} if resolution else None, "created": created + "T10:00:00.000+0000"}})
        return key

    def __call__(self, method, url, headers, body, timeout):
        if "search" in url:
            jql = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["jql"][0]
            if jql.startswith("key in"):
                keys = set(jql[jql.index("(") + 1:jql.index(")")].replace(" ", "").split(","))
                hits = [i for i in self.issues if i["key"] in keys]
            else:
                wanted = set(jql.split("labels in (")[1].split(")")[0].replace('"', "").replace(" ", "").split(","))
                hits = [i for i in reversed(self.issues) if "mongodb-log-diagnostic" in i["labels"]
                        and i["labels"] & wanted]
            return 200, {"issues": [{"key": i["key"], "fields": i["fields"]} for i in hits]}
        if url.endswith("/comment"):
            self.comments.append((url.split("/issue/")[1].split("/")[0], body["body"]))
            return 201, {"id": "1"}
        if url.endswith("/rest/api/2/issue"):
            self.created.append(body["fields"])
            return 201, {"key": self.add(body["fields"]["labels"], created=DAY)}
        return 404, {}


CREATE = dict(jira_mode="create", jira_base_url="https://acme.atlassian.net")
SECRETS = {"jira_email": "bot@acme.com", "jira_api_token": "t"}


def p0_label(summary=SUMMARY):
    item = next(f for f in n.parse_findings(summary, "x") if f["priority"] == "P0")
    return "mldiag-" + n.fingerprint(item, "production", "Cluster0")


class JiraIdentityTest(unittest.TestCase):
    def test_query_hash_wins_over_reworded_key(self):
        a = {"key": "collscan-shop.orders-abcdef12", "finding": "COLLSCAN on `shop.orders`", "evidence": ""}
        b = {"key": "unindexed-orders-query", "finding": "Slow query shape ABCDEF12 on orders", "evidence": "x"}
        self.assertEqual(n.issue_identity(a), ("query shape", "abcdef12"))
        self.assertEqual(n.fingerprint(a, "production", "C"), n.fingerprint(b, "production", "C"))

    def test_repeating_error_is_the_identity(self):
        a = {"key": "auth-failures", "finding": "Repeated authentication failures", "evidence": "310 AuthenticationFailed"}
        b = {"key": "login-errors-app1", "finding": "Clients fail to log in", "evidence": "AuthenticationFailed x 12"}
        self.assertEqual(n.issue_identity(a), ("error", "AuthenticationFailed"))
        self.assertEqual(n.fingerprint(a, "production", "C"), n.fingerprint(b, "production", "C"))
        dup1 = {"finding": "Duplicate key errors", "evidence": "E11000 on inserts"}
        dup2 = {"finding": "DuplicateKey on inserts", "evidence": "40"}
        self.assertEqual(n.fingerprint(dup1, "production", "C"), n.fingerprint(dup2, "production", "C"))

    def test_counts_are_not_hashes(self):
        item = {"key": "", "finding": "Replication lag", "evidence": "12345678 ms behind, hash deadbeef"}
        self.assertEqual(n.issue_identity(item), ("query shape", "deadbeef"))
        self.assertEqual(n.issue_identity({"finding": "Replication lag", "evidence": "12345678 ms"})[0], "issue")


class JiraLifecycleTest(unittest.TestCase):
    def test_ignored_ticket_is_not_recreated_and_summary_keeps_one_sentence(self):
        jira, store = JiraWorld(), base_store()
        key = jira.add(["mongodb-log-diagnostic", p0_label()], status="Closed", category="done", resolution="Ignored")
        out = n.run(cfg(**CREATE), DAY, store=store, http=jira, secrets=SECRETS)
        self.assertEqual(jira.created, [])
        self.assertEqual(out["jira"]["ignored"][0]["key"], key)
        summary = store.items[LAYOUT.cluster_report(DAY, "cluster-summary.md")]
        self.assertNotIn("| P0 |", summary)
        self.assertIn("Repeated authentication failures", summary)  # other rows untouched
        note = [ln for ln in summary.splitlines() if n.IGNORED_MARKER in ln]
        self.assertEqual(len(note), 1)
        self.assertIn(f"({key})", note[0])
        self.assertLess(len(note[0]), 250)  # one short sentence, no analysis
        self.assertEqual(summary.count("Skipped, closed as Ignored in Jira"), 1)
        again = n.run(cfg(**CREATE), DAY, store=store, http=jira, secrets=SECRETS)  # idempotent re-run
        self.assertEqual(store.items[LAYOUT.cluster_report(DAY, "cluster-summary.md")], summary)
        self.assertEqual(again["jira"]["created"], [])

    def test_closed_fixed_ticket_reopens_only_with_open_scope(self):
        jira = JiraWorld()
        jira.add(["mongodb-log-diagnostic", p0_label()], status="Done", category="done", resolution="Fixed")
        n.run(cfg(**CREATE, jira_dedupe_scope="all"), DAY, store=base_store(), http=jira, secrets=SECRETS)
        self.assertEqual(jira.created, [])
        n.run(cfg(**CREATE), DAY, store=base_store(), http=jira, secrets=SECRETS)
        self.assertEqual(len(jira.created), 1)

    def test_still_present_comment_every_10_days(self):
        jira, store = JiraWorld(), base_store()
        key = jira.add(["mongodb-log-diagnostic", p0_label()], created="2026-10-25")  # 8 days before DAY
        n.run(cfg(**CREATE), DAY, store=store, http=jira, secrets=SECRETS)
        self.assertEqual(jira.comments, [])
        for day, expected in (("2026-11-04", 1), ("2026-11-05", 1), ("2026-11-13", 1), ("2026-11-14", 2)):
            store.items[LAYOUT.cluster_report(day, "cluster-summary.md")] = SUMMARY
            n.run(cfg(**CREATE), day, store=store, http=jira, secrets=SECRETS)
            self.assertEqual(len(jira.comments), expected, day)
        self.assertEqual(jira.comments[0][0], key)
        self.assertIn("Still present on 2026-11-04", jira.comments[0][1])
        self.assertEqual(jira.created, [])

    def test_ticket_from_pre_hash_fingerprint_is_found(self):
        jira = JiraWorld()
        item = next(f for f in n.parse_findings(SUMMARY, "x") if f["priority"] == "P0")
        legacy = "mldiag-" + n.legacy_fingerprint(item, "production", "Cluster0")
        self.assertNotEqual(legacy, p0_label())
        key = jira.add(["mongodb-log-diagnostic", legacy])
        out = n.run(cfg(**CREATE), DAY, store=base_store(), http=jira, secrets=SECRETS)
        self.assertEqual(jira.created, [])
        self.assertEqual(out["jira"]["existing"][0]["key"], key)

    def test_prompt_lists_tickets_ignored_since_last_run(self):
        jira, store = JiraWorld(), base_store()
        n.run(cfg(**CREATE), DAY, store=store, http=jira, secrets=SECRETS)  # creates OPS-1
        self.assertEqual(n.ignored_instructions(cfg(**CREATE), store, http=jira, secrets=SECRETS), "")
        jira.issues[0]["fields"].update({"status": {"name": "Closed", "statusCategory": {"key": "done"}},
                                         "resolution": {"name": "Ignored"}})
        text = n.ignored_instructions(cfg(**CREATE), store, http=jira, secrets=SECRETS)
        self.assertIn("JIRA IGNORED", text)
        self.assertIn("query shape abcdef12 (OPS-1)", text)
        self.assertEqual(n.ignored_instructions(cfg(**CREATE), store, http=lambda *a: (500, {}), secrets=SECRETS),
                         text)  # Jira down: ledger knowledge is reused, never raises


class IgnoredPromptTest(unittest.TestCase):
    def test_cluster_summary_prompt_gets_ignored_issues(self):
        from agent import report_stage
        store = base_store()
        conf = cfg(jira_mode="json")
        self.assertNotIn("JIRA IGNORED", report_stage._notification_instructions(conf, store))
        store.items[n.ledger_key(LAYOUT, n.settings(conf))] = json.dumps({"jira": {"abc123abc123": {
            "key": "OPS-7", "status": "ignored", "identity": "query shape abcdef12", "last_seen": "2026-10-30"}}})
        text = report_stage._notification_instructions(conf, store)
        self.assertIn(n.TABLE_INSTRUCTIONS, report_stage.CLUSTER_PROMPT)  # always asked, notifications on or off
        self.assertIn("query shape abcdef12 (OPS-7)", text)
        self.assertEqual(report_stage._notification_instructions(cfg(), store), "")  # notifications off


class SlackModesTest(unittest.TestCase):
    def test_json_mode_payload(self):
        store = base_store()
        with mock.patch.object(n.logger, "info") as log_info:
            n.run(cfg(slack_mode="json", slack_channel="#mongo-alerts", slack_mentions="<!subteam^S1>"), DAY, store=store)
        slack_logs = [c for c in log_info.call_args_list if c.args and c.args[0] == "[SLACK_MESSAGE] %s"]
        self.assertEqual(len(slack_logs), 1)  # exactly one log line a log-based alert can trigger on
        logged_payload = json.loads(slack_logs[0].args[1])
        msg = json.loads(store.items[LAYOUT.cluster_report(DAY, n.SLACK_EXPORT_FILE)])["messages"][0]
        self.assertEqual(msg["channel"], "#mongo-alerts")
        self.assertEqual(logged_payload, msg)
        text = json.dumps(msg)
        self.assertIn("High: Warning(P1) - Repeated authentication failures", text)
        self.assertIn("Critical(P0) - COLLSCAN", text)  # P0 titles are listed under Details (ticket in Jira)
        self.assertIn("<!subteam^S1>", text)

    def test_json_payload_counts_every_priority_and_lists_only_p0_p1_titles(self):
        store = base_store()
        n.run(cfg(slack_mode="json"), DAY, store=store)
        msg = json.loads(store.items[LAYOUT.cluster_report(DAY, n.SLACK_EXPORT_FILE)])["messages"][0]
        text = json.dumps(msg)
        self.assertIn("Highest: Critical(P0) - 1", text)
        self.assertIn("Medium: Follow-up Required(P2) - 1", text)
        self.assertIn("Low: Required to examine &amp; Prioritize (P3) - 0", text)
        self.assertIn("Critical(P0) - COLLSCAN", text)
        self.assertNotIn("TLS warnings", text)  # P2: counted, title not listed

    def test_preview_receives_the_count_only_slack_payload(self):
        from agent import notification_previews as previews
        preview_payloads = {}

        def capture(*args, **kwargs):
            preview_payloads.update(args[-1])
            return {}

        with mock.patch.object(previews, "render", side_effect=capture), \
                mock.patch.object(previews, "apply", return_value=[]):
            n.run(cfg(slack_mode="json"), DAY, store=base_store())
        preview_text = json.dumps(preview_payloads["slack"])
        self.assertIn("Highest: Critical(P0) - 1", preview_text)
        self.assertNotIn("TLS warnings", preview_text)

    def test_send_mode_once_per_day_and_repeat_window(self):
        store, http = base_store(), FakeJira()
        conf = cfg(slack_mode="send", slack_repeat_after_days=3)
        secrets = {"slack_webhook_url": "https://hooks.slack.com/services/T/B/X"}
        with mock.patch.object(n.logger, "info") as log_info:
            self.assertTrue(n.run(conf, DAY, store=store, http=http, secrets=secrets)["slack"]["sent"])
        slack_logs = [c for c in log_info.call_args_list if c.args and c.args[0] == "[SLACK_MESSAGE] %s"]
        self.assertEqual(len(slack_logs), 1)  # exactly one log line a log-based alert can trigger on
        logged_payload = json.loads(slack_logs[0].args[1])
        self.assertEqual({k: v for k, v in logged_payload.items() if k != "channel"}, http.slack)
        again = n.run(conf, DAY, store=store, http=http, secrets=secrets)["slack"]
        self.assertFalse(again["sent"])
        self.assertEqual(again["suppressed"][0]["reason"], "already_sent_for_day")
        store.items[LAYOUT.cluster_report("2026-11-03", "cluster-summary.md")] = SUMMARY
        later = n.run(conf, "2026-11-03", store=store, http=http, secrets=secrets)["slack"]
        self.assertEqual(later["suppressed"][0]["reason"], "sent_within_3_days")

    def test_environment_overrides(self):
        conf = cfg(environment="dev", slack_mode="send",
                   notify_env_overrides={"dev": {"slack_mode": "off", "jira_mode": "json"}})
        s = n.settings(conf)
        self.assertEqual((s["slack_mode"], s["jira_mode"]), ("off", "json"))
        with self.assertRaises(ValueError):
            n.settings(cfg(notify_env_overrides={"production": {"jira_api_token": "x"}}))


class NotificationPreviewTest(unittest.TestCase):
    def test_preview_is_not_generated_when_both_channels_are_disabled(self):
        from agent import notification_previews as previews
        store = base_store()
        with mock.patch.object(previews, "_skill", side_effect=AssertionError("preview should be skipped")):
            result = previews.render(store, LAYOUT, DAY, n.settings(cfg()), {}, {})
        self.assertEqual(result, {})
        self.assertNotIn(LAYOUT.cluster_report(DAY, previews.STORE_FILE), store.items)


class NodeReportFallbackTest(unittest.TestCase):
    def test_node_reports_used_when_summary_has_no_priorities(self):
        store = base_store("# Summary\n\n## Executive summary\n\nNothing prioritized.\n")
        store.items[LAYOUT.cluster_report(DAY, "manifest.json")] = json.dumps(
            {"reports": [{"node": "node-0", "log_name": "mongodb"}, {"node": "node-1", "log_name": "mongodb"}]})
        row = ("| Priority | Finding | Evidence | Impact | Recommended resolution | Confidence |\n|---|---|---|---|---|---|\n"
               "| P0 | Duplicate key DuplicateKey on `shop.users` | 40 | writes fail | dedupe | High |\n")
        for node in ("node-0", "node-1"):
            store.items[LAYOUT.report(DAY, node, "mongodb", "report.md")] = row
        out = n.run(cfg(jira_mode="json"), DAY, store=store)
        self.assertEqual(len(out["findings"]), 1)  # merged across nodes
        self.assertEqual(out["findings"][0]["nodes"], "node-0, node-1")


if __name__ == "__main__":
    unittest.main()
