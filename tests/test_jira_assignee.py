"""JIRA_ASSIGNEE given as the name shown in Jira (or an email): resolved to the accountId / username."""
import json
import sys
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent import notifications as n  # noqa: E402
from tests.test_notifications import DAY, LAYOUT, base_store, cfg  # noqa: E402

CREDS = {"jira_email": "bot@example.com", "jira_api_token": "t0ken"}
MEIR = {"accountId": "712020:1b2c3d4e-5f60-4718-9a0b-1c2d3e4f5a6b", "displayName": "Meir Faraj",
        "emailAddress": "meir.faraj@mongodb.com", "active": True, "accountType": "atlassian"}
MEIRA = {"accountId": "5b10ac8d82e05b22cc7d4ef5", "displayName": "Meira Fara", "active": True,
         "accountType": "atlassian"}
BOT = {"accountId": "557058:0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b", "displayName": "Meir Faraj",
       "active": True, "accountType": "app"}


class FakeJira:
    """User search (assignable / all users), JQL search (no existing ticket) and issue creation."""

    def __init__(self, users, assignable=None):
        self.users, self.assignable, self.created, self.searches = users, assignable, [], []

    def __call__(self, method, url, headers, body, timeout):
        parsed = urllib.parse.urlparse(url)
        q = urllib.parse.parse_qs(parsed.query)
        if "/user/" in parsed.path:
            term = (q.get("query") or q.get("username"))[0].casefold()
            self.searches.append(parsed.path)
            pool = self.assignable if "assignable" in parsed.path and self.assignable is not None else self.users
            return 200, [u for u in pool if term in json.dumps(u).casefold()]
        if "search" in parsed.path:
            return 200, {"issues": []}
        if parsed.path.endswith("/rest/api/2/issue"):
            self.created.append(body["fields"])
            return 201, {"key": f"OPS-{len(self.created)}"}
        return 404, {}


def settings(**kw):
    s = n.settings(cfg(jira_mode="create", jira_base_url="https://acme.atlassian.net", **kw))
    return s


class LookupTest(unittest.TestCase):
    def setUp(self):
        n._USER_CACHE.clear()

    def test_account_id_is_used_as_is(self):
        s = settings(jira_assignee=MEIRA["accountId"])
        self.assertFalse(n.assignee_needs_lookup(s["jira"]))
        self.assertEqual(n.jira_assignee(s["jira"]), {"accountId": MEIRA["accountId"]})

    def test_display_name_resolves_to_account_id(self):
        s, http = settings(jira_assignee="Meir Faraj"), FakeJira([MEIR, MEIRA, BOT])
        out = n.resolve_assignee(s, CREDS, http)
        self.assertEqual((out["status"], out["display_name"]), ("resolved", "Meir Faraj"))
        self.assertEqual(n.jira_assignee(s["jira"]), {"accountId": MEIR["accountId"]})  # app account ignored
        self.assertIn("/rest/api/3/user/assignable/search", http.searches[0])

    def test_email_and_case_insensitive_name(self):
        for value in ("meir.faraj@mongodb.com", "meir faraj"):
            n._USER_CACHE.clear()
            s = settings(jira_assignee=value)
            n.resolve_assignee(s, CREDS, FakeJira([MEIR, MEIRA]))
            self.assertEqual(n.jira_assignee(s["jira"]), {"accountId": MEIR["accountId"]}, value)

    def test_falls_back_to_all_users_when_not_assignable(self):
        s, http = settings(jira_assignee="Meir Faraj"), FakeJira([MEIR], assignable=[])
        n.resolve_assignee(s, CREDS, http)
        self.assertEqual(n.jira_assignee(s["jira"]), {"accountId": MEIR["accountId"]})
        self.assertIn("/rest/api/3/user/search", http.searches[-1])

    def test_two_users_with_the_same_name_is_not_guessed(self):
        twin = {**MEIR, "accountId": "712020:aaaaaaaa-5f60-4718-9a0b-1c2d3e4f5a6b", "emailAddress": "m2@x.com"}
        s = settings(jira_assignee="Meir Faraj")
        out = n.resolve_assignee(s, CREDS, FakeJira([MEIR, twin]))
        self.assertEqual(out["status"], "unresolved")
        self.assertIn("2 users named", out["reason"])
        self.assertIsNone(n.jira_assignee(s["jira"]))

    def test_data_center_display_name_resolves_to_username(self):
        user = {"name": "mfaraj", "key": "JIRAUSER1", "displayName": "Meir Faraj", "active": True}
        s = settings(jira_assignee="Meir Faraj", jira_deployment="datacenter")
        http = FakeJira([user])
        n.resolve_assignee(s, {"jira_pat": "p"}, http)
        self.assertEqual(n.jira_assignee(s["jira"]), {"name": "mfaraj"})
        self.assertIn("/rest/api/2/user/", http.searches[0])

    def test_data_center_username_needs_no_lookup(self):
        s = settings(jira_assignee="mfaraj", jira_deployment="datacenter")
        self.assertEqual(n.resolve_assignee(s, {}, None)["status"], "id")
        self.assertEqual(n.jira_assignee(s["jira"]), {"name": "mfaraj"})

    def test_explicit_assignee_field_keeps_the_raw_value(self):
        s = settings(jira_assignee="Meir Faraj", jira_assignee_field="name")
        self.assertEqual(n.jira_assignee(s["jira"]), {"name": "Meir Faraj"})


class RunTest(unittest.TestCase):
    def setUp(self):
        n._USER_CACHE.clear()

    def test_create_mode_assigns_the_resolved_user_and_caches_it(self):
        store, http = base_store(), FakeJira([MEIR, MEIRA])
        conf = cfg(jira_mode="create", jira_base_url="https://acme.atlassian.net", jira_assignee="Meir Faraj")
        out = n.run(conf, DAY, store=store, http=http, secrets=CREDS)
        self.assertEqual(http.created[0]["assignee"], {"accountId": MEIR["accountId"]})
        self.assertEqual(out["jira"]["assignee"]["status"], "resolved")
        ledger = json.loads(store.items[n.ledger_key(LAYOUT, n.settings(conf))])
        self.assertEqual(ledger["jira_users"]["meir faraj"]["id"], MEIR["accountId"])
        # json mode later, without credentials: the ledger resolution is reused
        n._USER_CACHE.clear()
        store.items[LAYOUT.cluster_report("2026-11-03", "cluster-summary.md")] = \
            store.items[LAYOUT.cluster_report(DAY, "cluster-summary.md")].replace("ABCDEF12", "0BADF00D").replace("abcdef12", "0badf00d")
        n.run({**conf, "jira_mode": "json"}, "2026-11-03", store=store, secrets={})
        body = json.loads(store.items[LAYOUT.cluster_report("2026-11-03", n.JIRA_EXPORT_FILE)])
        self.assertEqual(body["issueUpdates"][0]["fields"]["assignee"], {"accountId": MEIR["accountId"]})

    def test_unresolved_name_creates_unassigned_issue(self):
        store, http = base_store(), FakeJira([])
        conf = cfg(jira_mode="create", jira_base_url="https://acme.atlassian.net", jira_assignee="Nobody Here")
        with self.assertLogs(level="WARNING") as logs:
            out = n.run(conf, DAY, store=store, http=http, secrets=CREDS)
        self.assertEqual(len(http.created), 1)
        self.assertNotIn("assignee", http.created[0])
        self.assertEqual(out["jira"]["assignee"]["status"], "unresolved")
        self.assertTrue(any("Jira assignee not resolved" in line for line in logs.output))
        self.assertFalse(any("t0ken" in line for line in logs.output))

    def test_json_mode_without_credentials_never_sends_the_name_as_an_id(self):
        store = base_store()
        out = n.run(cfg(jira_mode="json", jira_assignee="Meir Faraj"), DAY, store=store, secrets={})
        fields = json.loads(store.items[LAYOUT.cluster_report(DAY, n.JIRA_EXPORT_FILE)])["issueUpdates"][0]["fields"]
        self.assertNotIn("assignee", fields)
        self.assertEqual(out["jira"]["assignee"]["status"], "unresolved")

    def test_preview_shows_the_display_name(self):
        s = settings(jira_assignee="Meir Faraj")
        n.resolve_assignee(s, CREDS, FakeJira([MEIR]))
        fields = n._preview_fields({"assignee": n.jira_assignee(s["jira"])}, s["jira"])
        self.assertEqual(next(iter(fields["assignee"].values())), "Meir Faraj")


if __name__ == "__main__":
    unittest.main()
