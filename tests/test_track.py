"""Tracked issues (on the way / ignored): Track IDs, marks, reports, Jira, Slack and the chat tool."""
import contextlib
import io
import json
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_report_every_node import NODES, Store  # noqa: E402  (stubs offline_cve)
from tests.test_notifications import SECRETS, JiraWorld  # noqa: E402
from agent import notifications as n, report_stage, track  # noqa: E402
from agent.common import Layout  # noqa: E402

TODAY = date(2026, 11, 20)
D1, D2, D3 = "2026-11-17", "2026-11-18", "2026-11-19"
LAYOUT = Layout("atlas-logs")
CFG = {"prefix": "atlas-logs", "cluster_name": "c", "expected_node_count": 3, "environment": "production",
       "jira_mode": "off", "slack_mode": "off"}
QUERY, OTHER = "8A3F21BC", "BBBB2222"


def table(query_priority="P2", duplicate_priority="P3"):
    return ("## Prioritized findings\n\n| Priority | Finding | Query hash | Evidence | Recommended action |\n"
            "|---|---|---|---|---|\n"
            f"| P1 | COLLSCAN on `app.users` | `{OTHER}` | 900 ops | Create the missing index |\n"
            f"| {query_priority} | COLLSCAN on `app.orders` | `{QUERY}` | 700 ops | Create the index |\n"
            f"| {duplicate_priority} | Duplicate key errors on `app.items` | - | E11000, 40 times | Fix the upsert |\n")


class Model:
    """Writes the same findings on every node and in the summary."""
    def __init__(self, **priorities):
        self.table, self.summary_user = table(**priorities), None

    def generate(self, system, user):
        if "Cluster `" in user:
            self.summary_user = user
            return (f"# Summary\n\n## Executive summary\n\n- Query `{QUERY}` is slow.\n- Query `{OTHER}` is slow.\n\n"
                    + self.table)
        return ("# Report\n\n## Executive summary\n\nSome text.\n\n" + self.table +
                f"\n## Recommended execution order\n\n1. Index for `{OTHER}`\n2. Index for `{QUERY}`\n   on app.orders\n"
                f"3. Compare `{OTHER}` with `{QUERY}`\n")


class Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(track, "_today", return_value=TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = Store({LAYOUT.extract(d, h, "mongodb", "extractionOccurence.json"): {"slow": {"operations": []}}
                            for d in (D1, D2, D3) for h in NODES})

    def report(self, day, cfg=None, **priorities):
        model = Model(**priorities)
        report_stage.run(cfg or CFG, day, store=self.store, llm=model)
        return model

    def do(self, action, *args, cfg=None, **kw):
        return track.track(action, *args, config=cfg or CFG, store=self.store, **kw)

    def node(self, day):
        return self.store.items[LAYOUT.report(day, NODES[0], "mongodb", "report.md")]

    def summary(self, day):
        return self.store.items[LAYOUT.cluster_report(day, "cluster-summary.md")]


def part(markdown, title):
    """Text of one level-2 section ('' when absent)."""
    chunks = markdown.split("\n## ")
    return next((c for c in chunks if title in c.splitlines()[0]), "")


class IdentityTest(unittest.TestCase):
    def test_track_ids(self):
        for finding, query_hash, evidence, expected in (
                ("COLLSCAN on app.orders", f"`{QUERY}`", "", [QUERY]),
                ("COLLSCAN causing high CPU", f"`{QUERY}`", "", [QUERY]),
                ("High CPU usage driven by a COLLSCAN", f"`{QUERY}`", "", ["high-cpu"]),
                ("In-memory sort on app.a", f"`{QUERY}`, `{OTHER}`", "", [QUERY, OTHER]),
                ("Slow query on app.a", "-", f"query hash {QUERY.lower()}; CPU: 3 s total, max 9 ms", [QUERY]),
                ("Duplicate key errors", "-", "E11000", ["DuplicateKey"]),
                ("1,316 authentication failures", "-", "", ["authentication-failures"]),
                ("NetworkTimeout from app1", "-", "", ["NetworkTimeout"]),
                ("Server matches CVE-2025-14847", "-", "", ["CVE-2025-14847"]),
                ("Replication lag of 12345678 ms", "-", "", [])):
            self.assertEqual(track.ids_of({"finding": finding, "query_hash": query_hash, "evidence": evidence}),
                             expected, finding)


class ReportTest(Base):
    def test_no_mark_keeps_every_finding_and_adds_the_track_id(self):
        self.report(D1)
        for text in (self.node(D1), self.summary(D1)):
            self.assertIn("Track ID |", text)
            self.assertNotIn("already", text)
        self.assertIn("| `DuplicateKey` |", self.node(D1))
        self.assertFalse([k for k in self.store.items if k.endswith(track.FILE)])

    def test_sections_in_node_report_and_summary(self):
        self.report(D1)
        self.do("start", QUERY.lower(), "index planned")
        self.do("ignore", "duplicatekey")
        model = self.report(D2)
        node = self.node(D2)
        self.assertNotIn(QUERY, part(node, "Prioritized findings"))
        self.assertIn(OTHER, part(node, "Prioritized findings"))
        self.assertIn(f"`{QUERY}` (P2)", part(node, track.TITLES[track.IN_PROGRESS]))
        self.assertIn("Note: index planned", part(node, track.TITLES[track.IN_PROGRESS]))
        self.assertIn("`DuplicateKey` (P3)", part(node, track.TITLES[track.IGNORED]))
        self.assertLess(node.index("Prioritized findings"), node.index(track.TITLES[track.IN_PROGRESS]))
        self.assertLess(node.index(track.TITLES[track.IGNORED]), node.index("Recommended execution order"))
        order = part(node, "Recommended execution order")
        self.assertNotIn("on app.orders", order)          # the action and its second line
        self.assertIn(f"Compare `{OTHER}` with", order)   # also about a query that is not tracked
        reports = model.summary_user.split("node_report", 1)[1]
        self.assertNotIn("Things already ignored", reports)
        self.assertNotIn("index planned", reports)
        summary = self.summary(D2)
        self.assertNotIn(f"Query `{QUERY}`", summary)
        self.assertNotIn(QUERY, part(summary, "Prioritized findings"))
        self.assertIn(f"`{QUERY}`", part(summary, track.TITLES[track.IN_PROGRESS]))
        self.assertIn("## Related documents", summary)
        self.assertNotIn("DuplicateKey", summary)
        self.assertNotIn("⚠️", node + summary)
        self.assertEqual([f["query_hash"] for f in n.parse_findings(node, "x") if QUERY in str(f)], [])

    def test_worsened_stays_in_its_section_with_a_warning(self):
        self.report(D1)
        self.do("start", QUERY)
        self.do("ignore", "DuplicateKey")
        self.report(D2, query_priority="P0", duplicate_priority="P1")
        node, summary = self.node(D2), self.summary(D2)
        self.assertNotIn("P0", part(node, "Prioritized findings"))
        self.assertIn(f"⚠️ `{QUERY}`", part(node, track.TITLES[track.IN_PROGRESS]))
        self.assertIn("**worsened P2 → P0**", node)
        self.assertIn("**worsened P3 → P1**", part(node, track.TITLES[track.IGNORED]))
        self.assertIn("<sub>⚠️ 1 item on the way and 1 ignored item have worsened (highest: P0). "
                      "See the node reports.</sub>", summary)
        self.assertNotIn("DuplicateKey", summary)
        self.do("start", QUERY)  # marked again: the new priority is accepted
        self.report(D3, query_priority="P0")
        self.assertNotIn("⚠️", self.node(D3))

    def test_done_brings_the_finding_back(self):
        self.report(D1)
        self.do("ignore", QUERY)
        self.report(D2)
        self.do("done", QUERY)
        self.report(D3)
        self.assertIn(QUERY, part(self.node(D3), "Prioritized findings"))
        self.assertIn(QUERY, self.summary(D3))

    def test_rerun_of_a_complete_day_writes_nothing(self):
        self.report(D1)
        self.do("ignore", QUERY)
        self.report(D2)
        before = dict(self.store.items)
        self.report(D2)
        self.assertEqual(self.store.items, before)

    def test_row_about_an_untracked_query_stays(self):
        text = table().replace(f"| `{QUERY}` |", f"| `{QUERY}`, `{OTHER}` |")
        out, items = track.take_out(text, {QUERY: {"status": track.IGNORED}})
        self.assertEqual((out, items), (text, []))

    def test_unreadable_marks_never_block_reports_and_are_not_overwritten(self):
        _, key, _ = track._location(CFG)
        self.report(D1)
        self.store.items[key] = "{broken"
        self.report(D2)
        self.assertIn(QUERY, part(self.node(D2), "Prioritized findings"))
        with self.assertRaises(track.TrackError):
            self.do("ignore", QUERY)
        self.assertEqual(self.store.items[key], "{broken")


class MarkTest(Base):
    def test_refused_requests(self):
        with self.assertRaisesRegex(track.TrackError, "No report"):
            self.do("start", QUERY)
        self.report(D1)
        for args, message in ((("start", "DEADBEEF"), "not in the reports"), (("start", ""), "Track ID"),
                              (("done", QUERY), "not tracked"), (("remove", QUERY), "action must be")):
            with self.assertRaisesRegex(track.TrackError, message):
                self.do(*args)
        with self.assertRaisesRegex(track.TrackError, "only the cluster c"):
            self.do("start", QUERY, cluster="other")
        with self.assertRaisesRegex(track.TrackError, "several clusters"):
            self.do("list", cfg={**CFG, "cluster_name": ""})

    def test_one_entry_per_issue_and_safe_note(self):
        self.report(D1)
        self.do("start", QUERY, "a | b\n## <b>title</b>", user="ana")
        self.do("ignore", QUERY)
        issues = self.do("list")["issues"]
        self.assertEqual([(i["id"], i["status"], i["priority"]) for i in issues], [(QUERY, track.IGNORED, "P2")])
        self.assertEqual(issues[0]["note"], "a b ## b title /b")

    def test_old_marks_are_removed(self):
        self.report(D1)
        self.do("ignore", QUERY)
        with mock.patch.object(track, "_today", return_value=TODAY + timedelta(days=91)):
            track.record_seen(CFG, self.store, D1, [])
        self.assertEqual(self.do("list")["issues"], [])

    def test_command_line_and_chat(self):
        self.report(D1)
        real = track.track
        call = lambda *a, **k: real(*a, **{**k, "config": CFG, "store": self.store})  # noqa: E731
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(track, "track", side_effect=call), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            self.assertEqual(track.main(["start", QUERY, "--note", "index planned"]), 0)
            self.assertEqual(track.main(["list"]), 0)
            self.assertEqual(track.main(["done", "DEADBEEF"]), 2)
            chat = track.track_for_chat("done", QUERY, None, None, mock.Mock(user_id="ana"))
            failed = track.track_for_chat("done", QUERY, None, None, None)
        self.assertIn(f"in_progress  P2  {QUERY}", out.getvalue())
        self.assertIn("not tracked", err.getvalue())
        self.assertEqual((chat["status"], failed["status"]), ("completed", "failed"))


class JiraTest(Base):
    cfg = {**CFG, "jira_mode": "create", "jira_priorities": ["P2"], "jira_project_key": "OPS",
           "jira_base_url": "https://acme.atlassian.net"}

    def run_day(self, day, jira, **priorities):
        real = n.JiraClient
        with mock.patch.object(n, "load_secrets", return_value=SECRETS), \
                mock.patch.object(n, "_validate"), mock.patch.object(n, "_apply_defaults"), \
                mock.patch.object(n, "JiraClient", side_effect=lambda s, sec, http: real(s, sec, jira)):
            self.report(day, cfg=self.cfg, **priorities)

    def test_ticket_status_drives_the_reports(self):
        jira = JiraWorld()
        self.run_day(D1, jira)
        self.assertEqual(len(jira.created), 1)
        jira.issues[0]["fields"]["status"] = {"name": "Doing", "statusCategory": {"key": "indeterminate"}}
        self.run_day(D2, jira, query_priority="P1")
        text = part(self.node(D2), track.TITLES[track.IN_PROGRESS])
        self.assertIn("**worsened P2 → P1**", text)
        self.assertIn("[OPS-1](https://acme.atlassian.net/browse/OPS-1)", text)
        self.assertEqual(len(jira.created), 1)  # no second ticket
        jira.issues[0]["fields"].update(status={"name": "Closed", "statusCategory": {"key": "done"}},
                                        resolution={"name": "Ignored"})
        self.run_day(D3, jira)
        self.assertIn(QUERY, part(self.node(D3), track.TITLES[track.IGNORED]))
        self.assertNotIn(QUERY, self.summary(D3))
        jira.issues[0]["fields"]["resolution"] = {"name": "Fixed"}
        with mock.patch.object(n, "load_secrets", return_value=SECRETS), mock.patch.object(n, "_validate"), \
                mock.patch.object(n, "_request", jira, create=True):
            ledger, url = n.refresh_ticket_status(self.cfg, self.store, http=jira, secrets=SECRETS)
        marks = track._with_tickets(track.load(self.store, track._location(self.cfg)[1]), ledger["jira"], url, 90)
        self.assertEqual(marks, {})


class SlackTest(Base):
    cfg = {**CFG, "slack_mode": "json", "slack_priorities": ["P1"], "slack_mentions": "<!here>",
           "slack_repeat_after_days": 30}

    def message(self, day):
        raw = self.store.items.get(LAYOUT.cluster_report(day, n.SLACK_EXPORT_FILE))
        return json.dumps(json.loads(raw), ensure_ascii=False) if raw else ""

    def test_worsened_note_is_sent_once(self):
        self.report(D1, cfg=self.cfg)
        self.assertIn("<!here>", self.message(D1))
        self.do("start", QUERY)
        self.report(D2, cfg=self.cfg, query_priority="P0")
        text = self.message(D2)  # the P1 was sent the day before: only the note justifies this message
        self.assertIn("⚠️ 1 item on the way has worsened (highest: P0)", text)
        self.assertNotIn("<!here>", text)
        self.assertIn("P0 0", text)  # not in the counts
        self.report(D3, cfg=self.cfg, query_priority="P0")
        self.assertEqual(self.message(D3), "")


if __name__ == "__main__":
    unittest.main()
