"""report-pdf skill and the cluster/reports/pdf export (links rewritten for one flat directory)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent import report_pdf_export, skills  # noqa: E402
from agent.common import Layout  # noqa: E402
from agent.providers import LocalStore  # noqa: E402

rp = skills.load_skill_module("report-pdf", "report_pdf")
try:
    import pypdf
except ImportError:  # pragma: no cover
    pypdf = None

DAY = "2026-12-07"
N0, N1 = "atlas-x-shard-00-00.abc.mongodb.net", "atlas-x-shard-00-01.abc.mongodb.net"
PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
SUMMARY = f"""# Cluster summary — Cluster0 — {DAY}

<!-- variant -->
## Executive summary
- **High CPU** on `{N0}` → P0 [¹](../../{N0}/reports/mongodb.log/report.md#high-cpu-usage "{N0} › High CPU usage")
- Docs: https://www.mongodb.com/docs/manual/ and [explain](https://www.mongodb.com/docs/manual/reference/explain-results/)

## Prioritized findings
| Priority | Finding | Evidence |
|---|---|---|
| **P0** | High CPU usage | Query targeting: 52,000 · CPU: 1h 02m 03s |
| P1 | Storage statistics telemetry timeouts | 1,516 events |

## Related documents
- [{N0} · mongodb.log](../../{N0}/reports/mongodb.log/report.md)
- [{N1} · mongodb.log](../../{N1}/reports/mongodb.log/report.md)
- [notifications.json](notifications.json)
- [back to top](#executive-summary)
"""
NODE = f"""# Node report — {{node}}

## Executive summary
3,204 slow operations ✅ ⚠️ → see [summary](../../../cluster/reports/cluster-summary.md#prioritized-findings).

## High CPU usage
1. Step one
   - nested `code`
2. Step two

```
db.orders.find({{status: "A"}}).explain("executionStats")
```

> quoted **note**

![graph]({PNG})
"""


def render(markdown, resolver=None):
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "x.pdf"
        info = rp.markdown_to_pdf(markdown, out, source_name="x.md", link_resolver=resolver)
        return info, internal_pages(out) if pypdf else None


def internal_pages(pdf_path):
    """Page index opened by each link inside the PDF."""
    reader = pypdf.PdfReader(str(pdf_path))
    ids = {p.indirect_reference.idnum: i for i, p in enumerate(reader.pages)}
    pages = []
    for page in reader.pages:
        for a in page.get("/Annots") or []:
            dest = a.get_object().get("/Dest")
            if dest is not None:
                pages.append(ids[list.__getitem__(dest.get_object(), 0).idnum])
    return pages


class NodeReportLinks(unittest.TestCase):
    """Links of the node reports that used to raise inside the renderer: the report then had no PDF."""

    def test_code_span_as_link_label(self):
        info, _ = render("# T\n\n## A\n\n[`1234ABCD`](#a) `x` [**b** `c` d](#a), `y`\n")
        self.assertEqual(info["links"], 2)
        markup = rp.Inline()("`x` [`1234ABCD`](#a) `y`")
        self.assertEqual([markup.count(v) for v in ("x</font>", "1234ABCD</font></a>", "y</font>")], [1, 1, 1])

    def test_query_hash_column_of_report_order(self):
        from agent import report_order
        filler = "\n\n".join(["text"] * 120)
        md, info = report_order.apply(
            "# Node\n\n## Prioritized findings\n\n| Priority | Finding | Evidence |\n|---|---|---|\n"
            f"| P1 | slow | `1234ABCD` |\n\n{filler}\n\n## APPENDIX\n\n### APPENDIX 3 - Query forms\n\n"
            "#### Log query hash `1234ABCD` \u2014 `shop.order_items`\n\nx\n")
        self.assertEqual(info["query_hash_rows"], 1)
        pdf, pages = render(md)
        if pages is not None:
            self.assertEqual(pages, [pdf["pages"] - 1])  # the namespace has "_": same anchor in both modules

    def test_missing_anchor_keeps_the_pdf(self):
        filler = "\n\n".join(["text"] * 120)
        body = f"# T\n\n[a](#3-limitations) [b](#nowhere) [c](#t)\n\n{filler}\n\n## 2. Limitations\n\nx\n"
        pdf, pages = render(body)
        if pages is not None:  # same title with another number, else the first page
            self.assertEqual(pages, [pdf["pages"] - 1, 0, 0])

    def test_anchors_are_those_of_summary_links(self):
        from agent import summary_links
        for title in ("Log query hash `AB12CD34` \u2014 `shop.order_items`", "2. Index_usage ~5% <b>x</b>", "[a_b](#c) *d*"):
            self.assertEqual(rp.slugify(title), summary_links.slugify(title))


def link_targets(pdf_path):
    out = []
    for page in pypdf.PdfReader(str(pdf_path)).pages:
        for a in page.get("/Annots") or []:
            a = a.get_object()
            action = a.get("/A") or {}
            if action.get("/S") == "/GoToR":
                out.append(("GoToR", str(action["/F"]), str(action["/D"]) if isinstance(action["/D"], str) else None))
            elif action.get("/S") == "/URI":
                out.append(("URI", str(action["/URI"]), None))
            elif a.get("/Dest") is not None:
                out.append(("internal", None, None))
    return out


class LinkResolutionTest(unittest.TestCase):
    NAMES = rp.pdf_names(["cluster/reports/cluster-summary.md", "cluster/reports/cluster-summary.from-node-reports.md",
                          f"{N0}/reports/mongodb.log/report.md", f"{N1}/reports/mongodb.log/report.md"])
    PDF_DIR = "cluster/reports/pdf"

    def resolve(self, href, src="cluster/reports/cluster-summary.md"):
        return rp.resolve_link(href, src, self.NAMES, self.PDF_DIR)

    def test_flat_names(self):
        self.assertEqual(self.NAMES["cluster/reports/cluster-summary.md"], "cluster-summary.pdf")
        self.assertEqual(self.NAMES["cluster/reports/cluster-summary.from-node-reports.md"],
                         "cluster-summary.from-node-reports.pdf")
        self.assertEqual(self.NAMES[f"{N0}/reports/mongodb.log/report.md"], f"report-{N0}-mongodb.log.pdf")
        self.assertEqual(len(set(self.NAMES.values())), 4)

    def test_report_links_point_to_sibling_pdfs(self):
        self.assertEqual(self.resolve(f"../../{N0}/reports/mongodb.log/report.md#high-cpu-usage"),
                         f"pdf:report-{N0}-mongodb.log.pdf#high-cpu-usage")
        self.assertEqual(self.resolve(f"../../../cluster/reports/cluster-summary.md#prioritized-findings",
                                      f"{N0}/reports/mongodb.log/report.md"),
                         "pdf:cluster-summary.pdf#prioritized-findings")
        self.assertEqual(self.resolve("cluster-summary.from-node-reports.md"),
                         "pdf:cluster-summary.from-node-reports.pdf")

    def test_other_links(self):
        self.assertEqual(self.resolve("#executive-summary"), "#executive-summary")
        self.assertEqual(self.resolve("cluster-summary.md#x"), "#x")          # the report itself
        self.assertEqual(self.resolve("notifications.json"), "../notifications.json")
        self.assertEqual(self.resolve("slack-preview.png"), "../slack-preview.png")
        self.assertEqual(self.resolve("https://jira.example.com/browse/OPS-1"), "https://jira.example.com/browse/OPS-1")
        self.assertIsNone(self.resolve("javascript:alert(1)"))
        self.assertIsNone(self.resolve(PNG))
        self.assertEqual(self.resolve(f"../../{N0}/extracts/mongodb.log/handoff.md", "cluster/reports/cluster-summary.md"),
                         f"../../../{N0}/extracts/mongodb.log/handoff.md")

    def test_slugify_matches_summary_links(self):
        from agent import summary_links
        for title in ("High CPU usage", "APPENDIX 1 — Metrics", "P0 · `shop.orders` (COLLSCAN)", "Évidence & co"):
            self.assertEqual(rp.slugify(title), summary_links.slugify(title))


class ParserTest(unittest.TestCase):
    def test_blocks(self):
        kinds = [b["type"] for b in rp.parse_blocks(NODE.replace("{node}", "n"))]
        self.assertEqual(kinds, ["heading", "heading", "paragraph", "heading", "list", "code", "quote", "image"])
        table = rp.parse_blocks(SUMMARY)[4]
        self.assertEqual(table["type"], "table")
        self.assertEqual(table["header"], ["Priority", "Finding", "Evidence"])
        self.assertEqual(len(table["rows"]), 2)

    def test_pipe_in_code_and_escaped(self):
        row = rp._split_row("| a `x|y` | b \\| c | d |")
        self.assertEqual(row, ["a `x|y`", "b \\| c", "d"])

    def test_inline_markup_is_valid(self):
        inline = rp.Inline()
        out = inline("**bold** *it* `co<de>` <b>unclosed [link](https://x.y) <details>")
        self.assertIn("<b>bold</b>", out)
        self.assertIn("co&lt;de&gt;", out)
        self.assertEqual(out.count("<b>"), out.count("</b>"))


@unittest.skipUnless(rp.available() and pypdf, "reportlab/pypdf not installed")
class ColumnWidthTest(unittest.TestCase):
    """Synthetic tables whose columns all reach their minimum or longest-cell width in the same pass."""

    def renderer(self):
        return rp.Renderer(504, 700)

    def test_random_tables_fill_the_frame(self):
        import random
        rnd = random.Random(1)
        r = self.renderer()
        for _ in range(6000):
            n = rnd.randint(1, 9)
            rows = [[" ".join("w" * rnd.randint(1, 14) for _ in range(rnd.choice([0, 1, 2, 8, 40, 90])))
                     for _ in range(n)] for _ in range(rnd.randint(0, 4))]
            header = ["H" * rnd.randint(1, 12) for _ in range(n)]
            widths = r._col_widths(header, rows, 7.8)
            self.assertEqual(len(widths), n)
            self.assertAlmostEqual(sum(widths), 504, places=3)
            self.assertGreater(min(widths), 0)

    def test_error_in_a_block_names_it(self):
        with mock.patch.object(rp.Renderer, "_col_widths", side_effect=ZeroDivisionError("float division by zero")):
            with self.assertRaises(ZeroDivisionError) as ctx:
                render("# T\n\n## Findings\n\n| A | B |\n|---|---|\n| 1 | 2 |\n")
        failure = report_pdf_export._failure("n1/reports/mongodb/report.md", ctx.exception)
        self.assertIn("table at line 5", failure["block"])
        self.assertIn("'Findings'", failure["block"])
        self.assertNotIn("hint", failure)  # the "too tall" advice is only for a LayoutError


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = LocalStore(self.tmp.name)
        self.layout = Layout("atlas-logs")
        self.config = {"prefix": "atlas-logs", "cluster_name": "Cluster0"}
        self.store.put_text(self.layout.cluster_report(DAY, "cluster-summary.md"), SUMMARY, "text/markdown")
        self.store.put_text(self.layout.cluster_report(DAY, "notifications.json"), "{}", "application/json")
        for node in (N0, N1):
            self.store.put_text(self.layout.report(DAY, node, "mongodb.log", "report.md"), NODE.replace("{node}", node),
                                "text/markdown")

    def pdf(self, name):
        return Path(self.tmp.name) / self.layout.cluster_report(DAY, f"pdf/{name}")

    def test_export_writes_every_report_in_one_directory(self):
        out = report_pdf_export.run(self.config, DAY, store=self.store)
        self.assertEqual(out["status"], "ok", out)
        self.assertEqual(sorted(out["written"]), sorted(["cluster-summary.pdf", f"report-{N0}-mongodb.log.pdf",
                                                         f"report-{N1}-mongodb.log.pdf"]))
        for name in out["written"]:
            self.assertTrue(self.pdf(name).read_bytes().startswith(b"%PDF"))
        manifest = json.loads(self.pdf("manifest.json").read_text())
        self.assertEqual(manifest["files"]["cluster/reports/cluster-summary.md"]["pdf"], "cluster-summary.pdf")
        node = manifest["files"][f"{N0}/reports/mongodb.log/report.md"]
        self.assertEqual(node["images"], 1)
        meta = json.loads(Path(str(self.pdf("cluster-summary.pdf")) + ".meta.json").read_text())
        self.assertEqual(meta["content_type"], "application/pdf")

    def test_links_between_pdfs_use_the_same_directory(self):
        report_pdf_export.run(self.config, DAY, store=self.store)
        links = link_targets(self.pdf("cluster-summary.pdf"))
        self.assertIn(("GoToR", f"report-{N0}-mongodb.log.pdf", "high-cpu-usage"), links)
        self.assertIn(("GoToR", f"report-{N1}-mongodb.log.pdf", None), links)
        self.assertIn(("URI", "../notifications.json", None), links)
        self.assertIn(("URI", "https://www.mongodb.com/docs/manual/", None), links)
        self.assertIn(("internal", None, None), links)
        self.assertFalse([l for l in links if l[1] and (".md" in l[1] or "../../" in l[1])], links)
        back = link_targets(self.pdf(f"report-{N0}-mongodb.log.pdf"))
        self.assertIn(("GoToR", "cluster-summary.pdf", "prioritized-findings"), back)

    def test_heading_anchors_are_named_destinations_and_outline(self):
        report_pdf_export.run(self.config, DAY, store=self.store)
        reader = pypdf.PdfReader(str(self.pdf(f"report-{N0}-mongodb.log.pdf")))
        self.assertIn("high-cpu-usage", reader.named_destinations)  # target of the summary's GoToR link
        reader = pypdf.PdfReader(str(self.pdf("cluster-summary.pdf")))
        self.assertIn("prioritized-findings", reader.named_destinations)
        self.assertEqual([o.title for o in reader.outline if not isinstance(o, list)],
                         ["Executive summary", "Prioritized findings", "Related documents"])
        text = "".join(p.extract_text() for p in reader.pages)
        self.assertIn("Storage statistics telemetry timeouts", text)
        self.assertIn("Page 1 of", text)

    def test_unchanged_reports_are_not_rendered_again(self):
        report_pdf_export.run(self.config, DAY, store=self.store)
        again = report_pdf_export.run(self.config, DAY, store=self.store)
        self.assertEqual(again["written"], [])
        self.assertEqual(len(again["skipped"]), 3)
        self.store.put_text(self.layout.cluster_report(DAY, "cluster-summary.md"), SUMMARY + "\nextra\n", "text/markdown")
        third = report_pdf_export.run(self.config, DAY, store=self.store)
        self.assertEqual(third["written"], ["cluster-summary.pdf"])

    def test_new_report_rerenders_all_links(self):
        report_pdf_export.run(self.config, DAY, store=self.store)
        self.store.put_text(self.layout.cluster_report(DAY, "cluster-summary.from-node-reports.md"), SUMMARY,
                            "text/markdown")
        out = report_pdf_export.run(self.config, DAY, store=self.store)
        self.assertEqual(len(out["written"]), 4)  # the set of exported reports changed the link targets

    def test_pdf_directory_is_not_exported_again(self):
        self.store.put_text(self.layout.cluster_report(DAY, "pdf/notes.md"), "# x", "text/markdown")
        out = report_pdf_export.run(self.config, DAY, store=self.store)
        self.assertNotIn("notes.pdf", out["written"])

    def test_disabled_and_failure_modes(self):
        for value in (False, "false", "off", "0"):
            self.assertEqual(report_pdf_export.run({**self.config, "pdf_export": value}, DAY, store=self.store),
                             {"status": "disabled"})
        self.assertTrue(report_pdf_export.enabled({}))  # on by default
        with mock.patch.object(rp, "markdown_to_pdf", side_effect=RuntimeError("boom")):
            out = report_pdf_export.run(self.config, DAY, store=self.store)
        self.assertEqual(out["status"], "partial")
        self.assertEqual(len(out["failed"]), 3)
        with mock.patch.object(rp, "available", lambda: False), \
                mock.patch.object(rp, "unavailable_reason", lambda: "reportlab is not installed"):
            self.assertEqual(report_pdf_export.run(self.config, DAY, store=self.store)["status"], "unavailable")

        class TextOnly:
            def put_text(self, *a): pass
        self.assertEqual(report_pdf_export.run(self.config, DAY, store=TextOnly())["status"], "unsupported_store")
        with mock.patch.object(report_pdf_export, "run", side_effect=RuntimeError("store down")):
            self.assertEqual(report_pdf_export.run_safely(self.config, DAY, store=self.store)["status"], "failed")

    def test_env_flag(self):
        from agent import providers
        self.assertEqual(providers._ENV_FIELDS["pdf_export"], "PDF_EXPORT")
        self.assertIn("pdf_export", providers._BOOL_FIELDS)

    def test_notify_stage_refreshes_pdfs(self):
        from agent import notifications
        self.store.put_text(self.layout.cluster_report(DAY, "manifest.json"), json.dumps({"reports": []}),
                            "application/json")
        result = notifications.run({**self.config, "environment": "production", "jira_mode": "off",
                                    "slack_mode": "json"}, DAY, store=self.store)
        self.assertEqual(result["pdf_export"]["status"], "ok", result.get("pdf_export"))
        self.assertTrue(self.pdf("cluster-summary.pdf").is_file())

    def test_long_table_cell_falls_back(self):
        big = "| A | B |\n|---|---|\n| " + ("word " * 9000) + " | x |\n"
        with tempfile.TemporaryDirectory() as tmp:
            info = rp.markdown_to_pdf("# T\n\n" + big, Path(tmp) / "t.pdf")
        self.assertTrue(info["simple_tables"])
        self.assertGreater(info["pages"], 1)

    def render(self, md, fonts=None):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rp, "_FONTS", fonts):
            if fonts is None:
                with mock.patch.object(rp, "_find_font_files", return_value={}):  # Helvetica/Courier
                    return rp.markdown_to_pdf(md, Path(tmp) / "t.pdf")
            return rp.markdown_to_pdf(md, Path(tmp) / "t.pdf")

    def test_long_code_block_splits_across_pages(self):
        # 1.0 boxed every code block under 6000 characters in one table cell: ~100 short lines raised LayoutError.
        code = "```\n" + "\n".join(f"db.c.find({{a: {i}}})" for i in range(220)) + "\n```\n"
        info = self.render("# T\n\n" + code)
        self.assertEqual(info["layout_mode"], "normal")
        self.assertGreater(info["pages"], 2)

    def test_long_quote_splits_across_pages(self):
        quote = "\n>\n".join("> " + "words in a long quoted paragraph " * 12 for _ in range(60)) + "\n"
        info = self.render("# T\n\n" + quote)
        self.assertEqual((info["layout_mode"], info["layout_retries"]), ("normal", []))
        self.assertGreater(info["pages"], 1)

    def test_quote_with_a_paragraph_taller_than_a_page(self):
        info = self.render("# T\n\n> " + "more detail. " * 2500 + "\n")
        self.assertEqual(info["layout_mode"], "normal")
        self.assertGreater(info["pages"], 2)

    def test_layout_error_in_every_mode_names_the_block(self):
        class Tall(rp.Flowable):
            def wrap(self, w, h):
                return w, 5000
        with mock.patch.object(rp.Renderer, "_paragraph", lambda self, b: [Tall()]), \
                tempfile.TemporaryDirectory() as tmp, self.assertLogs(level="WARNING") as logs:
            with self.assertRaises(rp.LayoutError) as ctx:
                rp.markdown_to_pdf("# T\n\ntext\n", Path(tmp) / "t.pdf", source_name="nodes/n1/report.md")
        self.assertIn("nodes/n1/report.md", str(ctx.exception))
        self.assertIn("plain", str(ctx.exception))
        self.assertEqual(sum("PDF layout retry" in line for line in logs.output), 3)
        # 1.2: the Markdown block (type and line) is named, not a ReportLab object dump.
        self.assertIn("paragraph at line 3", str(ctx.exception))
        self.assertEqual(ctx.exception.md_source, "paragraph at line 3: 'text'")

    def test_many_h2_sections_contents_splits_across_pages(self):
        # 1.1 put every H2 link in ONE table cell: ~65 finding headings made it taller than a page and
        # every layout mode failed ("Table 505x850pt starting 'Paragraph: Contents ...'").
        md = "# Node report\n\n" + "\n\ntext\n\n".join(
            f"## P{i % 4} — Collection scan on `shop.orders_{i}` (query hash `ABCDEF{i:02X}`) on node-0{i % 3}"
            for i in range(150))
        info = self.render(md)
        self.assertEqual((info["layout_mode"], info["layout_retries"]), ("normal", []))

    def test_very_long_title_is_shortened(self):
        info = self.render("# " + "Cluster summary " * 300 + "\n\nbody\n")
        self.assertEqual(info["layout_mode"], "normal")

    def test_blocks_keep_their_markdown_line(self):
        blocks = rp.parse_blocks("# T\n\n<!--\nx\n-->\npara\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```\nc\n```\n")
        self.assertEqual([(b["type"], b["line"]) for b in blocks],
                         [("heading", 1), ("paragraph", 6), ("table", 8), ("code", 12)])
        self.assertIn("table at line 8 (2 cols x 1 rows) in section 'T'", rp.describe_block(blocks[2], "T"))

    def test_export_failure_records_the_block(self):
        err = rp.LayoutError("Flowable too large")
        err.md_source = "table at line 42 (3 cols x 9 rows) in section 'Findings': 'Priority | Finding'"
        with mock.patch.object(rp, "markdown_to_pdf", side_effect=err), self.assertLogs(level="WARNING") as logs:
            result = report_pdf_export.run({"prefix": "atlas-logs"}, DAY, store=self.store, force=True)
        failed = result["failed"][0]
        self.assertEqual(failed["block"], err.md_source)
        self.assertIn("hint", failed)
        self.assertTrue(any("block=table at line 42" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
