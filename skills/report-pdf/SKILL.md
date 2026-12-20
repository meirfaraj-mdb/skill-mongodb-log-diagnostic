---
name: report-pdf
description: Export the MongoDB log diagnostic Markdown reports (cluster summaries and node report.md files) to professional-looking PDF files in one flat directory, with the links between reports rewritten for that location (PDF-to-PDF links to heading destinations), a PDF outline, a branded title block, header/footer with page numbers, colored priority cells and embedded images. Use when PDF copies of the reports are wanted, or to convert any report Markdown to PDF.
---

# Report PDF

Renders the reports of one day to PDF with ReportLab: pure Python, no network, no browser and no
external executable.

## Operating contract
- Input: the Markdown the pipeline wrote. It is not modified.
- Output: one PDF per report, all in the **same directory**, plus `manifest.json`.
- Requires `reportlab` (runtime requirement). Without it, `available()` is `False` and the pipeline logs
  "PDF export skipped" and continues. A missing dependency never raises.
- Fonts: the first installed Unicode TrueType family is used (DejaVu Sans, Liberation Sans, Noto Sans or
  Arial; also `MONGODB_LOG_DIAG_PDF_FONT_DIR` or `skills/report-pdf/fonts/`). The fallback is
  Helvetica/Courier, with `→ ≥ ✅ ⚠️` and other non-Latin-1 characters replaced by text (`->`, `>=`, `[ok]`,
  `(!)`). Emoji are always replaced, because text fonts have no emoji glyphs.

## Output layout (pipeline)
`<prefix>/<day>/cluster/reports/pdf/`

| Markdown (day-relative) | PDF |
|---|---|
| `cluster/reports/cluster-summary.md` | `cluster-summary.pdf` |
| `cluster/reports/cluster-summary.from-node-reports.md` | `cluster-summary.from-node-reports.pdf` |
| `<node>/reports/<log>/report.md` | `report-<node>-<log>.pdf` |
| any other `*/reports/**.md` | path with `/` replaced by `-` |

## Links (rewritten for the PDF directory)
The Markdown files live at different depths, but the PDFs all sit in one directory, so every relative link
is resolved against the Markdown location and then rewritten:

| Markdown link | In the PDF |
|---|---|
| `../../<node>/reports/<log>/report.md#high-cpu-usage` (cluster summary) | `report-<node>-<log>.pdf`, destination `high-cpu-usage` (PDF GoToR action, same directory) |
| `../../../cluster/reports/cluster-summary.md#prioritized-findings` (node report) | `cluster-summary.pdf`, destination `prioritized-findings` |
| `#section` / a link to the report itself | jump inside the PDF |
| `notifications.json`, `slack-messages.json`, `slack-preview.png` | `../<file>` (relative to `pdf/`) |
| `https://…`, `mailto:` | unchanged |
| `data:`, `javascript:`, `file:` and bucket-absolute `/…` paths | text only, no link |

Every heading gets a named destination, using the same GitHub-style anchor as `agent/summary_links.slugify`.
The destinations are published in the PDF name tree, so other PDFs and `file.pdf#anchor` URLs can reach
them. Headings also make up the PDF outline (bookmarks).

## Rendering
- **First page:** a title block with the H1, the scope (cluster summary or node/log, plus cluster and day)
  and the generation time.
- **Contents strip:** links to the H2 sections, shown when there are at least 3. It has 8 links per row and
  splits between rows across pages. Each title is cut at 90 characters, and links beyond 120 become
  "+N more sections". The banner title is cut at 240 characters.
- **Every page:** a header with the report title and a footer with the source path and `Page N of M`.
- **Tables:** dark header row that repeats on page breaks, zebra rows, and column widths that always fill
  the page width.
  - Width follows each column's average text length (link targets not counted), between a minimum
    (measured width of the widest bold header word, words up to 10 characters; longer words such as host
    names or keys are split) and the width of its longest cell on one line. The long-text column (e.g.
    Evidence) gets most of the width. Until 1.2 long words set the minimums, which could fill the page and
    leave Evidence about 16% of the width.
  - A row with more cells than the header (an unescaped `|` in a cell) has its extra cells joined into the
    last column, instead of adding empty columns without a header.
  - Priority cells are colored: `P0` red, `P1` orange, `P2` yellow, `P3` grey.
  - If a single row is taller than a page, the tables of that report are rendered as one block per row.
- **Supported Markdown:**
  - headings, paragraphs, hard breaks, `**bold**`, `*italic*`, `~~strike~~`, `` `code` ``, links,
    autolinks, bare URLs;
  - bullet, numbered (nested) and task lists, fenced code (long lines wrapped), block quotes, `---`;
  - images (`data:` URIs, which is how the reports embed their graphs, or local files with the CLI);
  - `<br>`, `<sup>`, `<b>`, `<i>`, `<code>`, `<details>`/`<summary>`. HTML comments and the pipeline
    markers are dropped.
- **Layout errors:** ReportLab raises `LayoutError` when one block (a table cell, boxed code chunk, image,
  banner, …) is taller than an A4 page. The renderer retries with `simple_tables`, then `plain`. If all
  three modes fail, the error and the `failed[].block` entry of `pdf/manifest.json` name the Markdown block:
  its type, line, section and first words (e.g. `table at line 42 (3 cols x 9 rows) in section 'Findings'`).
  The log line `PDF export failed report=… block=…` shows the same thing.
- **Incremental rendering:** a PDF is re-rendered only when its Markdown, the set of exported reports
  (which changes link targets) or the renderer version changes. Tracked by the `sha256` in `manifest.json`.

## Python API (`scripts/report_pdf.py`)
| Function | Purpose |
|---|---|
| `markdown_to_pdf(md, pdf_path, title=None, subtitle=None, source_name=None, link_resolver=None, image_loader=None) -> dict` | one PDF; returns pages, links, images, font family |
| `pdf_names(day_relative_md_paths) -> {md_path: pdf_name}` | flat, unique PDF names |
| `resolve_link(href, md_path, names, pdf_dir) -> str \| None` | link rewriting described above |
| `report_paths(paths, pdf_dir)` / `digest(md, names)` / `subtitle_for(path, day, cluster)` | helpers used by the pipeline |
| `export_folder(day_dir, out_dir=None, force=False)` | export a local day folder |
| `available()` / `unavailable_reason()` | dependency check |

## CLI
```bash
# every report of a local day folder (same layout as the bucket) -> <day>/cluster/reports/pdf/
python3 skills/report-pdf/scripts/report_pdf.py --root ./atlas-logs/2026-12-07
# one file
python3 skills/report-pdf/scripts/report_pdf.py --markdown report.md --pdf report.pdf
```

## Pipeline integration
`agent/report_pdf_export.py` runs last in each stage that writes reports, so the PDFs match the final
Markdown:
- **Report stage:** after the cluster summaries, notifications and Related documents. It also runs when
  nothing is regenerated, which fills in missing PDFs.
- **`stage=notify`:** after the notification sections and previews.

It reads the reports through the object store (S3, GCS or local) and uploads the PDFs as
`application/pdf`. The result is recorded in `manifest.json → pdf_export` and in `notifications.json →
pdf_export`.

It is **on by default**. Disable it with `MONGODB_LOG_DIAG_PDF_EXPORT=false`. A failed PDF is logged and
listed in `manifest.json → failed`, and never fails the run.
