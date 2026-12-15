"""Daily Slack message layout: title, environment, counts per priority, P0/P1 titles, report links."""
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import notifications as n  # noqa: E402
from agent import report_pdf_export as pdf  # noqa: E402
from agent.common import Layout  # noqa: E402

DAY = "2026-12-14"
LAYOUT = Layout("logs")


def settings(env="production", mentions=(), max_findings=10, base_url="https://jira.example.com"):
    return {"environment": env, "cluster": "MongoDB cluster", "group": "", "group_id": "",
            "jira": {"base_url": base_url}, "slack_priorities": ["P1"],
            "slack": {"mentions": list(mentions), "max_findings": max_findings, "channel": ""}}


FINDINGS = [
    {"priority": "P1", "finding": "Repeated authentication failures", "fingerprint": "c"},
    {"priority": "P0", "finding": "COLLSCAN on shop.orders", "fingerprint": "a"},
    {"priority": "P0", "finding": "Election storm on rs0", "fingerprint": "b"},
    {"priority": "P2", "finding": "TLS warnings", "fingerprint": "d"},
]
BOOK = {"a": {"key": "OPS-1"}}
DOCS = {"summary": {"label": "cluster summary", "url": "gs://bkt/logs/2026-12-14/cluster/reports/pdf/cluster-summary.pdf",
                    "pdf": True},
        "nodes": [{"label": "node-0 · mongodb", "url": "gs://bkt/logs/2026-12-14/node-0/reports/mongodb/report.md",
                   "pdf": False, "show_label": True}]}


def texts(payload):
    out = []
    for b in n.slack_blocks(payload):
        if b["type"] in ("header", "section"):
            out.append((b["type"], b["text"]["text"]))
        elif b["type"] == "context":
            out.append(("context", b["elements"][0]["text"]))
    return out


class LayoutTest(unittest.TestCase):
    def test_block_order_and_content(self):
        blocks = texts(n.slack_message(settings(), DAY, FINDINGS, jira_book=BOOK, docs=DOCS))
        self.assertEqual(blocks[0], ("header", f"MongoDB cluster — {DAY}"))
        self.assertEqual(blocks[1], ("header", "[PRODUCTION]:"))
        self.assertEqual(blocks[2], ("section", ":red_circle: *Highest: Critical(P0) - 2*"))
        self.assertEqual(blocks[3], ("section", ":large_orange_circle: *High: Warning(P1) - 1*"))
        self.assertEqual(blocks[4], ("section", "*Medium: Follow-up Required(P2) - 1*\n"
                                                "*Low: Required to examine &amp; Prioritize (P3) - 0*"))
        self.assertEqual(blocks[5], ("header", "Details :"))
        self.assertEqual(blocks[6], ("section", "• Critical(P0) - COLLSCAN on shop.orders - "
                                                "<https://jira.example.com/browse/OPS-1|OPS-1>\n"
                                                "• Critical(P0) - Election storm on rs0 - no Jira ticket\n"
                                                "• High: Warning(P1) - Repeated authentication failures"))
        self.assertEqual(blocks[7], ("section", "*Cluster summary:* <https://storage.cloud.google.com/bkt/logs/"
                                                "2026-12-14/cluster/reports/pdf/cluster-summary.pdf|cluster summary> (PDF)"))
        self.assertEqual(blocks[8], ("section", "*Detailed analysis per node:*\n• <https://storage.cloud.google.com/"
                                                "bkt/logs/2026-12-14/node-0/reports/mongodb/report.md|node-0 · mongodb> "
                                                "(Markdown)"))
        self.assertEqual(len(blocks), 9)

    def test_p0_line_red_bar_p1_line_orange_bar(self):
        payload = n.slack_message(settings(), DAY, FINDINGS)
        self.assertEqual([b["type"] for b in payload["blocks"]], ["header", "header"])
        p0, p1, rest = payload["attachments"]
        self.assertEqual(p0["color"], "#E01E1E")
        self.assertEqual(p0["blocks"], [{"type": "section", "text": {"type": "mrkdwn",
                                         "text": ":red_circle: *Highest: Critical(P0) - 2*"}}])
        self.assertEqual(p1["color"], "#FF8C00")
        self.assertEqual(p1["blocks"][0]["text"]["text"], ":large_orange_circle: *High: Warning(P1) - 1*")
        self.assertNotIn("color", rest)  # P2, P3 and everything below: no colored bar
        self.assertTrue(rest["blocks"][0]["text"]["text"].startswith("*Medium: Follow-up Required(P2)"))

    def test_production_has_no_blocker_mark(self):
        payload = n.slack_message(settings(), DAY, FINDINGS)
        self.assertNotIn("**", str(payload))
        self.assertNotIn("Blocker", str(payload))

    def test_staging_marks_p0_as_blocker(self):
        blocks = texts(n.slack_message(settings("staging"), DAY, FINDINGS))
        self.assertEqual(blocks[1], ("header", "[STAGING]:"))
        self.assertEqual(blocks[2], ("section", ":red_circle: *Highest: Critical(P0) - 2* **"))
        self.assertEqual(blocks[5], ("context", "** Blocker for Uploading Versions to prod"))
        self.assertEqual(blocks[6], ("header", "Details :"))

    def test_zero_counts_and_no_details(self):
        blocks = texts(n.slack_message(settings(), DAY, []))
        self.assertIn("Highest: Critical(P0) - 0*", blocks[2][1])
        self.assertIn("Low: Required to examine &amp; Prioritize (P3) - 0*", blocks[4][1])
        self.assertIn(("section", "No Critical(P0) or Warning(P1) finding."), blocks)

    def test_details_capped_by_max_findings(self):
        payload = n.slack_message(settings(max_findings=1), DAY, FINDINGS)
        self.assertIn("• +2 more in the cluster summary", str(payload))

    def test_ticket_key_without_jira_base_url(self):
        payload = n.slack_message(settings(base_url=""), DAY, FINDINGS, jira_book=BOOK)
        self.assertIn("COLLSCAN on shop.orders - OPS-1", str(payload))

    def test_mentions_top_level_but_not_in_counts_message(self):
        s = settings(mentions=["<!subteam^S1>"])
        payload = n.slack_message(s, DAY, FINDINGS)
        self.assertEqual(payload["blocks"][-1]["text"]["text"], "<!subteam^S1>")  # outside the attachments
        self.assertNotIn("subteam", str(payload["attachments"]))
        self.assertNotIn("subteam", str(n.slack_counts_payload(s, DAY, {}, FINDINGS, ["cluster-summary.md"])))


class PdfLinkTest(unittest.TestCase):
    PATHS = ["cluster/reports/cluster-summary.md", "node-0/reports/mongodb/report.md"]

    class Store:
        def __init__(self, keys=()):
            self.keys = set(keys)

        def list_keys(self, prefix):
            return sorted(k for k in self.keys if k.startswith(prefix))

        def exists(self, key):
            return key in self.keys

        def upload(self, *a, **k):
            pass

        def get_text(self, key):
            return ""

    def skill(self, available=True):
        spec = importlib.util.spec_from_file_location("report_pdf_t", ROOT / "skills/report-pdf/scripts/report_pdf.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.available = lambda: available
        return mod

    def test_pdf_when_export_will_run(self):
        with mock.patch.object(pdf, "_skill", return_value=self.skill()):
            keys = pdf.link_keys({}, self.Store(), LAYOUT, DAY, self.PATHS)
        self.assertEqual(keys[self.PATHS[0]], f"logs/{DAY}/cluster/reports/pdf/cluster-summary.pdf")
        self.assertEqual(keys[self.PATHS[1]], f"logs/{DAY}/cluster/reports/pdf/report-node-0-mongodb.pdf")

    def test_markdown_when_export_disabled(self):
        keys = pdf.link_keys({"pdf_export": "false"}, self.Store(), LAYOUT, DAY, self.PATHS)
        self.assertEqual(keys, {p: f"logs/{DAY}/{p}" for p in self.PATHS})

    def test_existing_pdf_only_when_renderer_unavailable(self):
        store = self.Store({f"logs/{DAY}/cluster/reports/pdf/cluster-summary.pdf"})
        with mock.patch.object(pdf, "_skill", return_value=self.skill(available=False)):
            keys = pdf.link_keys({}, store, LAYOUT, DAY, self.PATHS)
        self.assertTrue(keys[self.PATHS[0]].endswith("/pdf/cluster-summary.pdf"))
        self.assertEqual(keys[self.PATHS[1]], f"logs/{DAY}/{self.PATHS[1]}")

    def test_markdown_when_skill_fails(self):
        with mock.patch.object(pdf, "_skill", side_effect=ImportError("x")):
            keys = pdf.link_keys({}, self.Store(), LAYOUT, DAY, self.PATHS)
        self.assertEqual(keys, {p: f"logs/{DAY}/{p}" for p in self.PATHS})


class PreviewEmojiTest(unittest.TestCase):
    def test_preview_counts_the_detail_titles(self):
        from agent import notification_previews as previews
        skill = mock.MagicMock()
        skill.render_slack_preview.return_value = True
        s = {**settings(), "slack_mode": "json"}
        _, note = previews._draw(skill, "slack", n.slack_message(settings(), DAY, FINDINGS), "x.png", s, {})
        self.assertTrue(note.startswith("3 finding(s), exported"), note)

    def test_attachment_bars_drawn(self):
        sys.path.insert(0, str(ROOT / "skills/notification-preview/scripts"))
        import notification_preview as npv
        try:
            import matplotlib  # noqa: F401
        except ImportError:
            self.skipTest("matplotlib not installed")
        import tempfile
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            png = os.path.join(tmp, "s.png")
            self.assertTrue(npv.render_slack_preview(n.slack_message(settings(), DAY, FINDINGS), png))
            pixels = set(Image.open(png).convert("RGB").getdata())
        self.assertIn((224, 30, 30), pixels)   # P0 bar
        self.assertIn((255, 140, 0), pixels)   # P1 bar

    def test_priority_emoji_drawn_as_colored_dots(self):
        sys.path.insert(0, str(ROOT / "skills/notification-preview/scripts"))
        import notification_preview as npv
        runs = npv.slack_runs(":large_orange_circle: *High: Warning(P1) - 1* :red_circle:")
        self.assertEqual(runs[0], ("●", "dot_orange"))
        self.assertIn(("High: Warning(P1) - 1", "bold"), runs)
        self.assertEqual(runs[-1], ("●", "dot_red"))


if __name__ == "__main__":
    unittest.main()
