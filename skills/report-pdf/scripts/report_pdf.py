#!/usr/bin/env python3
"""Export the MongoDB log diagnostic Markdown reports to professional-looking PDF files.

Pure rendering with ReportLab (no network, no external executable): a small Markdown renderer covers what
the reports use — ATX headings, paragraphs, bold/italic/code spans, links, bullet and numbered lists
(nested), GitHub pipe tables, fenced code blocks, block quotes, horizontal rules, images (``data:`` URIs
and local files), ``<br>``/``<sup>``/``<details>`` HTML and HTML comments (dropped).

Every PDF of one export is written to the SAME directory, so the links between reports are rewritten:
``../../<node>/reports/<log>/report.md#section`` in a cluster summary becomes a PDF-to-PDF link to
``report-<node>-<log>.pdf`` at the named destination ``section`` (GoToR action). Links to other files
(JSON exports, PNG previews) become relative links from the PDF directory; absolute URLs are unchanged.
Headings keep their GitHub-style anchor (same algorithm as ``agent/summary_links.slugify``) as PDF named
destinations, and form the PDF outline (bookmarks).

CLI (local folder laid out like the bucket, ``<day>/<node>/reports/<log>/report.md``):
    python3 report_pdf.py --root atlas-logs/2026-11-02 --out atlas-logs/2026-11-02/cluster/reports/pdf
    python3 report_pdf.py --markdown report.md --pdf report.pdf
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import posixpath
import logging
import re
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

RENDERER_VERSION = "1.4"
logger = logging.getLogger(__name__)
PDF_DIR = "pdf"
MANIFEST_FILE = "manifest.json"

try:  # optional dependency: available() is False without it, never an import error for callers
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.platypus import (BaseDocTemplate, CondPageBreak, Flowable, Frame, HRFlowable, Image,
                                    Indenter, KeepTogether, PageTemplate, Paragraph, Preformatted, Spacer,
                                    Table, TableStyle)
    from reportlab.platypus.doctemplate import LayoutError
    _IMPORT_ERROR = None
except ImportError as exc:  # pragma: no cover - exercised only without reportlab
    _IMPORT_ERROR = exc


def available() -> bool:
    return _IMPORT_ERROR is None


def unavailable_reason() -> str | None:
    return None if _IMPORT_ERROR is None else f"reportlab is not installed ({_IMPORT_ERROR})"


# --------------------------------------------------------------------------- theme
BRAND = "#00684A"        # MongoDB green
BRAND_DARK = "#001E2B"   # slate
BRAND_LIGHT = "#E3FCF7"
GREY = "#5C6C75"
RULE = "#C1C7C6"
ZEBRA = "#F5F7F7"
CODE_BG = "#F4F6F6"
PRIORITY_COLORS = {"P0": ("#DB3030", "#FFFFFF"), "P1": ("#E8750A", "#FFFFFF"),
                   "P2": ("#F5C518", "#001E2B"), "P3": ("#889397", "#FFFFFF")}

# Characters missing from the base-14 PDF fonts (used when no TrueType font is found) and emoji that no
# usual text font has: replaced by readable text.
_FALLBACK_CHARS = {
    "\u2192": "->", "\u2190": "<-", "\u2194": "<->", "\u21d2": "=>", "\u2265": ">=", "\u2264": "<=",
    "\u2260": "!=", "\u2248": "~", "\u00d7": "x", "\u2212": "-", "\u2011": "-", "\u2009": " ", "\u202f": " ",
    "\u2713": "[ok]", "\u2714": "[ok]", "\u2705": "[ok]", "\u274c": "[x]", "\u2717": "[x]", "\u26a0": "(!)",
    "\ufe0f": "", "\u2b06": "^", "\u2b07": "v", "\u2191": "^", "\u2193": "v", "\u25b2": "^", "\u25bc": "v",
    "\u2074": "^4", "\u2075": "^5", "\u2076": "^6", "\u2077": "^7", "\u2078": "^8", "\u2079": "^9",
    "\u2070": "^0", "\u203a": ">", "\u2039": "<",
}
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u26FF\u2700-\u27BF]")
_EMOJI_TEXT = {"\U0001F534": "(red)", "\U0001F7E0": "(orange)", "\U0001F7E1": "(yellow)", "\U0001F7E2": "(green)",
               "\U0001F4C8": "", "\U0001F4C9": "", "\u26a0": "(!)", "\u2705": "[ok]", "\u274c": "[x]"}

_FONT_SETS = (  # (regular, bold, italic, bold italic, mono, mono bold)
    ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans-Oblique.ttf", "DejaVuSans-BoldOblique.ttf",
     "DejaVuSansMono.ttf", "DejaVuSansMono-Bold.ttf"),
    ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf", "LiberationSans-Italic.ttf",
     "LiberationSans-BoldItalic.ttf", "LiberationMono-Regular.ttf", "LiberationMono-Bold.ttf"),
    ("NotoSans-Regular.ttf", "NotoSans-Bold.ttf", "NotoSans-Italic.ttf", "NotoSans-BoldItalic.ttf",
     "NotoSansMono-Regular.ttf", "NotoSansMono-Bold.ttf"),
    ("Arial.ttf", "Arial Bold.ttf", "Arial Italic.ttf", "Arial Bold Italic.ttf", "Courier New.ttf",
     "Courier New Bold.ttf"),
)
_FONT_DIRS = ("/usr/share/fonts", "/usr/local/share/fonts", "/opt/fonts", "/Library/Fonts",
              "/System/Library/Fonts/Supplemental", "C:/Windows/Fonts")
_FONTS: dict | None = None


def _find_font_files() -> dict[str, Path]:
    dirs = [d for d in (os.environ.get("MONGODB_LOG_DIAG_PDF_FONT_DIR"),
                        str(Path(__file__).resolve().parents[1] / "fonts"), *_FONT_DIRS) if d]
    found: dict[str, Path] = {}
    wanted = {name for fs in _FONT_SETS for name in fs}
    for base in dirs:
        root = Path(base)
        if not root.is_dir():
            continue
        for dirpath, _, files in os.walk(root):
            for name in files:
                if name in wanted and name not in found:
                    found[name] = Path(dirpath) / name
    return found


def fonts() -> dict:
    """Registered font names: a Unicode TrueType family when one is installed, else Helvetica/Courier."""
    global _FONTS
    if _FONTS is not None:
        return _FONTS
    base = {"regular": "Helvetica", "bold": "Helvetica-Bold", "italic": "Helvetica-Oblique",
            "bolditalic": "Helvetica-BoldOblique", "mono": "Courier", "monobold": "Courier-Bold", "unicode": False}
    try:
        files = _find_font_files()
        for fs in _FONT_SETS:
            if not all(name in files for name in fs[:2]) or fs[4] not in files:
                continue
            family = Path(fs[0]).stem.split("-")[0].replace(" ", "")
            names = {}
            for key, name in zip(("regular", "bold", "italic", "bolditalic", "mono", "monobold"), fs):
                path = files.get(name) or files[fs[0] if key in ("italic", "bolditalic") else fs[4]]
                reg = f"RP{family}-{key}"
                pdfmetrics.registerFont(TTFont(reg, str(path)))
                names[key] = reg
            pdfmetrics.registerFontFamily(names["regular"], normal=names["regular"], bold=names["bold"],
                                          italic=names["italic"], boldItalic=names["bolditalic"])
            pdfmetrics.registerFontFamily(names["mono"], normal=names["mono"], bold=names["monobold"],
                                          italic=names["mono"], boldItalic=names["monobold"])
            _FONTS = {**names, "unicode": True, "family": family}
            return _FONTS
    except Exception:  # unreadable font file: fall back to the base-14 fonts
        pass
    _FONTS = base
    return _FONTS


def clean_text(text: str) -> str:
    """Replace characters the selected fonts cannot draw."""
    text = _EMOJI.sub(lambda m: _EMOJI_TEXT.get(m.group(0), _FALLBACK_CHARS.get(m.group(0), "")), text)
    if fonts()["unicode"]:
        return text.replace("\ufe0f", "")
    out = []
    for ch in text:
        if ch in _FALLBACK_CHARS:
            out.append(_FALLBACK_CHARS[ch])
            continue
        try:
            ch.encode("cp1252")
            out.append(ch)
        except UnicodeEncodeError:
            out.append("?")
    return "".join(out)


# --------------------------------------------------------------------------- anchors and names
def slugify(title: str, used: dict[str, int] | None = None) -> str:
    """GitHub-style heading anchor; identical to agent.summary_links.slugify."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", title)
    text = re.sub(r"<[^>]+>", "", text).replace("`", "").replace("*", "").strip().lower()
    slug = re.sub(r"[^\w\- ]", "", text, flags=re.UNICODE).replace(" ", "-")
    if used is not None:
        count = used.get(slug, 0)
        used[slug] = count + 1
        if count:
            slug = f"{slug}-{count}"
    return slug


def _safe(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._") or "x"


def pdf_names(md_paths: list[str]) -> dict[str, str]:
    """PDF file name (flat, one directory) of each report, by its path relative to the day folder.

    ``cluster/reports/<name>.md`` -> ``<name>.pdf``; ``<node>/reports/<log>/report.md`` ->
    ``report-<node>-<log>.pdf``; anything else -> its path with ``/`` replaced by ``-``."""
    out: dict[str, str] = {}
    taken: set[str] = set()
    for path in sorted(md_paths, key=lambda p: (not p.startswith("cluster/"), p)):
        parts = path.split("/")
        stem = posixpath.splitext(parts[-1])[0]
        if parts[:2] == ["cluster", "reports"] and len(parts) == 3:
            name = _safe(stem)
        elif len(parts) == 4 and parts[1] == "reports" and stem == "report":
            name = f"report-{_safe(parts[0])}-{_safe(parts[2])}"
        else:
            name = _safe("-".join(parts[:-1] + [stem]))
        candidate, n = name, 2
        while candidate.lower() in taken:
            candidate, n = f"{name}-{n}", n + 1
        taken.add(candidate.lower())
        out[path] = candidate + ".pdf"
    return out


_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def resolve_link(href: str, md_path: str, names: dict[str, str], pdf_dir: str) -> str | None:
    """Link target inside the PDF of ``md_path`` (all paths relative to the day folder).

    ``#frag`` (same report) -> ``#frag``; a converted report -> ``pdf:<name>.pdf#frag`` (GoToR; same
    directory, so no path); another relative file -> its path relative to ``pdf_dir``; absolute URL and
    ``mailto:`` unchanged; ``data:``/``javascript:`` -> None (no link)."""
    href = (href or "").strip()
    if not href:
        return None
    if href.startswith("#"):
        return href if len(href) > 1 else None
    if _SCHEME.match(href):
        scheme = href.split(":", 1)[0].lower()
        return None if scheme in ("data", "javascript", "vbscript", "file") else href
    path, _, frag = href.partition("#")
    path = urllib.parse.unquote(path.split("?", 1)[0])
    if path.startswith("/"):
        return None  # bucket-absolute paths have no meaning next to the PDF
    target = posixpath.normpath(posixpath.join(posixpath.dirname(md_path), path)) if path else md_path
    if target == md_path:
        return f"#{frag}" if frag else None
    if target in names:
        return f"pdf:{names[target]}" + (f"#{frag}" if frag else "")
    rel = posixpath.relpath(target, pdf_dir)
    return urllib.parse.quote(rel, safe="/-._~") + (f"#{frag}" if frag else "")


# --------------------------------------------------------------------------- inline markup
_CODE_SPAN = re.compile(r"(`+)(.+?)\1", re.S)
_IMAGE = re.compile(r"!\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_LINK = re.compile(r"\[((?:[^\[\]]|\[[^\]]*\])*)\]\(\s*<?([^)\s>]*)>?(?:\s+\"([^\"]*)\")?\s*\)")
_AUTOLINK = re.compile(r"<(https?://[^>\s]+)>")
_BARE_URL = re.compile(r"(?<![\"'=(\w])(https?://[^\s<>()\"']+[^\s<>()\"'.,;:!?])")
_BOLD = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", re.S)
_ITALIC = re.compile(r"(?<![\w*])\*(?=\S)([^*]+?)(?<=\S)\*(?![\w*])|(?<![\w_])_(?=\S)([^_]+?)(?<=\S)_(?![\w_])")
_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_HTML_KEEP = {"br": "<br/>", "b": "<b>", "/b": "</b>", "strong": "<b>", "/strong": "</b>", "i": "<i>",
              "/i": "</i>", "em": "<i>", "/em": "</i>", "sup": "<super>", "/sup": "</super>", "sub": "<sub>",
              "/sub": "</sub>", "u": "<u>", "/u": "</u>", "code": "\x00CODE\x00", "/code": "\x00/CODE\x00"}
_HTML_TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)\b[^<>]*?/?>")


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _attr(text: str) -> str:
    return _esc(text).replace('"', "&quot;")


class Inline:
    """Markdown inline -> ReportLab paragraph markup, with the link resolver of the report."""

    def __init__(self, resolver=None, link_color: str = BRAND):
        self.resolver = resolver or (lambda href: href if not href.startswith(("data:", "javascript:")) else None)
        self.link_color = link_color
        self.links = 0

    def __call__(self, text: str) -> str:
        return self._render(re.sub("[\x00-\x02]", "", clean_text(text)), [])  # \x00-\x02 mark the slots below

    def _render(self, text: str, slots: list[str]) -> str:
        """``slots`` holds the markup already made; a link label shares it, because its code spans are already
        slots (until 1.3 a label like [`HASH`](#x) raised IndexError and the report had no PDF)."""

        def keep(markup: str) -> str:
            slots.append(markup)
            return f"\x01{len(slots) - 1}\x02"

        mono = fonts()["mono"]
        text = _CODE_SPAN.sub(lambda m: keep(f'<font face="{mono}" backColor="{CODE_BG}">'
                                             f'{_esc(m.group(2).strip())}</font>'), text)
        text = _IMAGE.sub(lambda m: keep(_esc(f"[image: {m.group(1)}]" if m.group(1) else "[image]")), text)
        text = _LINK.sub(lambda m: keep(self._link(m.group(1), m.group(2), slots)), text)
        text = _AUTOLINK.sub(lambda m: keep(self._link(m.group(1), m.group(1))), text)
        text = _BARE_URL.sub(lambda m: keep(self._link(m.group(1), m.group(1))), text)

        def html(m):
            tag = (m.group(1) + m.group(2)).lower()
            if tag in _HTML_KEEP:
                return keep(_HTML_KEEP[tag])
            return ""  # other HTML tags (details, summary, span, div ...) are dropped, text kept
        text = _HTML_TAG.sub(html, text)
        text = _esc(text)
        text = _BOLD.sub(lambda m: f"<b>{m.group(2)}</b>", text)
        text = _STRIKE.sub(lambda m: f"<strike>{m.group(1)}</strike>", text)
        text = _ITALIC.sub(lambda m: f"<i>{m.group(1) or m.group(2)}</i>", text)
        text = text.replace("\\|", "|")
        text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!~>])", r"\1", text)
        while "\x01" in text:
            text = re.sub(r"\x01(\d+)\x02", lambda m: slots[int(m.group(1))], text)
        text = text.replace("\x00CODE\x00", f'<font face="{mono}" backColor="{CODE_BG}">').replace(
            "\x00/CODE\x00", "</font>")
        return _balance(text)

    def _link(self, label: str, href: str, slots: list[str] | None = None) -> str:
        inner = _esc(label) if slots is None else self._render(label, slots)
        target = self.resolver(href)
        if not target:
            return inner
        self.links += 1
        return f'<a href="{_attr(target)}" color="{self.link_color}">{inner}</a>'


_TAGS = re.compile(r"<(/?)(b|i|u|strike|super|sub|font|a)\b[^>]*?>")


def _balance(markup: str) -> str:
    """Drop unbalanced inline tags (e.g. an unclosed <b> from a raw HTML fragment): ReportLab rejects them."""
    stack, out, pos = [], [], 0
    for m in _TAGS.finditer(markup):
        out.append(markup[pos:m.start()])
        pos = m.end()
        closing, tag = m.group(1), m.group(2)
        if not closing:
            stack.append(tag)
            out.append(m.group(0))
        elif tag in stack:
            while stack:
                top = stack.pop()
                out.append(f"</{top}>")
                if top == tag:
                    break
    out.append(markup[pos:])
    out.extend(f"</{t}>" for t in reversed(stack))
    return "".join(out)


# --------------------------------------------------------------------------- block parser
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```+|~~~+)\s*([\w+-]*)")
_HR = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
_LIST = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_BLOCK_IMAGE = re.compile(r"^\s*!\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)\s*$")
_COMMENT = re.compile(r"<!--.*?-->", re.S)


def _split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells, cur, i, code = [], [], 0, False
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur.append("\\|")
            i += 2
            continue
        if ch == "`":
            code = not code
        if ch == "|" and not code:
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def parse_blocks(markdown: str) -> list[dict]:
    """Markdown -> list of blocks: heading, paragraph, list, table, code, quote, hr, image."""
    # Comments become the same number of newlines so every block keeps its Markdown line number ("line"),
    # used to name the block in a LayoutError.
    text = _COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"),
                        (markdown or "").replace("\r\n", "\n").replace("\t", "    "))
    lines = text.split("\n")
    blocks: list[dict] = []
    para: list[str] = []
    para_start = 0
    tagged = 0
    i = 0

    def flush():
        if para:
            blocks.append({"type": "paragraph", "text": "\n".join(para), "line": para_start + 1})
            para.clear()

    start = 0
    while i < len(lines):
        for b in blocks[tagged:]:
            b.setdefault("line", start + 1)
        tagged, start = len(blocks), i
        line = lines[i]
        stripped = line.strip()
        fence = _FENCE.match(line)
        if fence:
            flush()
            marker, body = fence.group(1), []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(marker):
                body.append(lines[i])
                i += 1
            blocks.append({"type": "code", "text": "\n".join(body), "lang": fence.group(2)})
            i += 1
            continue
        if not stripped:
            flush()
            i += 1
            continue
        if re.fullmatch(r"</?(details|summary|div|p|span)[^>]*>", stripped, re.I):
            i += 1
            continue
        summary = re.fullmatch(r"<summary[^>]*>(.*)</summary>", stripped, re.I)
        if summary:
            flush()
            blocks.append({"type": "paragraph", "text": f"**{summary.group(1)}**"})
            i += 1
            continue
        h = _HEADING.match(line)
        if h:
            flush()
            blocks.append({"type": "heading", "level": len(h.group(1)), "text": h.group(2)})
            i += 1
            continue
        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]) and "-" in lines[i + 1]:
            flush()
            header = _split_row(line)
            aligns = []
            for cell in _split_row(lines[i + 1]):
                c = cell.strip()
                aligns.append("CENTER" if c.startswith(":") and c.endswith(":") else
                              "RIGHT" if c.endswith(":") else "LEFT")
            rows = []
            i += 2
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_row(lines[i]))
                i += 1
            # A row with more cells than the header (an unescaped "|" in a cell) used to add headerless
            # columns that took width from the real ones: its extra cells are joined into the last column.
            width = len(header) if any(h.strip() for h in header) else max([len(header)] + [len(r) for r in rows])
            pad = lambda r: (r[:width - 1] + [" | ".join(c for c in r[width - 1:] if c.strip())]  # noqa: E731
                             if len(r) > width else r + [""] * (width - len(r)))
            blocks.append({"type": "table", "header": pad(header), "rows": [pad(r) for r in rows],
                           "aligns": (aligns + ["LEFT"] * width)[:width]})
            continue
        if _HR.match(line) and not _LIST.match(line.replace("*", "-", 1) if False else "x"):
            flush()
            blocks.append({"type": "hr"})
            i += 1
            continue
        img = _BLOCK_IMAGE.match(line)
        if img:
            flush()
            blocks.append({"type": "image", "alt": img.group(1), "src": img.group(2)})
            i += 1
            continue
        if stripped.startswith(">"):
            flush()
            body = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                body.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            blocks.append({"type": "quote", "blocks": parse_blocks("\n".join(body))})
            continue
        m = _LIST.match(line)
        if m and not para:
            items = []
            while i < len(lines):
                m = _LIST.match(lines[i])
                if m:
                    items.append({"indent": len(m.group(1)), "marker": m.group(2), "text": m.group(3)})
                    i += 1
                    continue
                if lines[i].strip() and items and (lines[i].startswith("  ") or not _HEADING.match(lines[i])) \
                        and not lines[i].strip().startswith(("|", ">", "```", "~~~")) and lines[i][:1].isspace():
                    items[-1]["text"] += "\n" + lines[i].strip()
                    i += 1
                    continue
                if not lines[i].strip() and i + 1 < len(lines) and _LIST.match(lines[i + 1]) \
                        and _LIST.match(lines[i + 1]).group(1):
                    i += 1  # blank line inside a nested list
                    continue
                break
            levels: list[int] = []
            for item in items:
                while levels and item["indent"] < levels[-1]:
                    levels.pop()
                if not levels or item["indent"] > levels[-1]:
                    levels.append(item["indent"])
                item["level"] = len(levels) - 1
            blocks.append({"type": "list", "items": items})
            continue
        if not para:
            para_start = i
        para.append(line)
        i += 1
    flush()
    for b in blocks[tagged:]:
        b.setdefault("line", start + 1)
    return blocks


# --------------------------------------------------------------------------- flowables
class _Canvas(rl_canvas.Canvas if available() else object):
    """Canvas whose ``pdf:<file>#<dest>`` links open the named destination of the other PDF (GoToR), and
    which publishes every heading anchor in the document name tree (``/Names /Dests``) so that the other
    PDFs (and ``file.pdf#anchor`` URLs in viewers) can reach them by name."""

    def _bind_missing_destinations(self):
        """A link to an anchor that does not exist goes to the same title under another section number (sections
        are renumbered after the model wrote its links), else to the first page. ReportLab raises ValueError for
        an unbound destination, which lost the whole PDF."""
        from reportlab.pdfbase.pdfdoc import PDFDestinationXYZ
        def unnumbered(name):
            return re.sub(r"^\d+-", "", urllib.parse.unquote(str(name)))
        bound = {}
        for name, d in self._destinations.items():
            if d.fmt is not None and d.page is not None:
                bound.setdefault(unnumbered(name), d)
        missing = [(name, d) for name, d in self._destinations.items() if d.fmt is None or d.page is None]
        for name, d in missing:
            target = bound.get(unnumbered(name))
            if target is not None:
                d.fmt = PDFDestinationXYZ(None, target.fmt.left, target.fmt.top, target.fmt.zoom) \
                    if isinstance(target.fmt, PDFDestinationXYZ) else target.fmt
                d.page = target.page
            else:
                d.xyz(0, self._pagesize[1], 0)
                d.setPage(self._first_page)
        if missing:
            logger.info("PDF links to a missing anchor: %d (%s)", len(missing), ", ".join(str(n)[:60] for n, _ in missing[:5]))

    def showPage(self):
        if getattr(self, "_first_page", None) is None:
            self._first_page = self._doc.thisPageRef()
        super().showPage()

    def save(self):
        if len(self._code):
            self.showPage()
        from reportlab.pdfbase.pdfdoc import PDFArray, PDFDictionary, PDFString
        bound = sorted((name, d) for name, d in self._destinations.items()
                       if d.fmt is not None and d.page is not None)
        self._bind_missing_destinations()  # after ``bound``: only real headings are published by name
        if bound:
            pairs = []
            for name, dest in bound:
                pairs += [PDFString(name), dest]
            self._doc.Catalog.Names = PDFDictionary({"Dests": PDFDictionary({"Names": PDFArray(pairs)})})
        super().save()

    def linkURL(self, url, rect, relative=0, thickness=0, color=None, dashArray=None, kind="URI", **kw):
        if kind != "GoToR":
            return super().linkURL(url, rect, relative, thickness, color, dashArray, kind, **kw)
        from reportlab.pdfbase.pdfdoc import PDFArray, PDFDictionary, PDFName, PDFString
        from reportlab.pdfgen.canvas import _annFormat
        target, _, dest = url.partition("#")
        ann = PDFDictionary(dict=kw)
        ann["Type"], ann["Subtype"] = PDFName("Annot"), PDFName("Link")
        ann["Rect"] = PDFArray(self._absRect(rect, relative))
        action = PDFDictionary()
        action["S"] = PDFName("GoToR")
        action["F"] = PDFString(urllib.parse.unquote(target))
        action["D"] = PDFString(urllib.parse.unquote(dest)) if dest else "[ 0 /XYZ null null null ]"
        action["NewWindow"] = "false"
        ann["A"] = action
        _annFormat(ann, color, thickness, dashArray)
        self._addAnnotation(ann)


if available():
    class _Heading(Paragraph):
        def __init__(self, text, style, level, key, title):
            super().__init__(text, style)
            self.outline = (level, key, title)

    class _Doc(BaseDocTemplate):
        def __init__(self, *args, header_title="", footer_left="", total_pages=None, **kw):
            super().__init__(*args, **kw)
            self.header_title, self.footer_left, self.total_pages = header_title, footer_left, total_pages
            self._outline_level = -1
            self.outline_base = 0
            frame = Frame(self.leftMargin, self.bottomMargin, self.width, self.height, id="body",
                          leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
            self.addPageTemplates([PageTemplate(id="page", frames=[frame], onPage=self._decorate)])

        def handle_flowable(self, flowables):
            """Name the Markdown block of a LayoutError (``_md_source`` of the flowable or of the last tagged one:
            the parts of a split flowable are new objects without the tag)."""
            source = getattr(flowables[0], "_md_source", None) if flowables else None
            if source:
                self.md_source = source
            try:
                return super().handle_flowable(flowables)
            except LayoutError as exc:
                if getattr(exc, "md_source", None):
                    raise
                where = getattr(self, "md_source", None) or "unknown block"
                err = LayoutError(f"{exc} [markdown: {where}; page {self.page}]")
                err.md_source, err.page = where, self.page
                raise err from exc

        def afterFlowable(self, flowable):
            outline = getattr(flowable, "outline", None)
            if outline:
                level, key, title = outline
                level = max(0, min(level - self.outline_base, self._outline_level + 1))
                self.canv.addOutlineEntry(title, key, level=level, closed=level >= 1)
                self._outline_level = level

        def _decorate(self, canv, doc):
            f = fonts()
            w, h = doc.pagesize
            canv.saveState()
            canv.setFillColor(colors.HexColor(BRAND))
            canv.rect(0, h - 6 * mm, w, 6 * mm, stroke=0, fill=1)
            canv.setFont(f["bold"], 8)
            canv.setFillColor(colors.HexColor(BRAND_DARK))
            canv.drawString(doc.leftMargin, h - 12 * mm, clean_text(self.header_title)[:110])
            canv.setFont(f["regular"], 8)
            canv.setFillColor(colors.HexColor(GREY))
            canv.drawRightString(w - doc.rightMargin, h - 12 * mm, "MongoDB log diagnostic")
            canv.setStrokeColor(colors.HexColor(RULE))
            canv.setLineWidth(0.5)
            canv.line(doc.leftMargin, h - 13.5 * mm, w - doc.rightMargin, h - 13.5 * mm)
            canv.line(doc.leftMargin, 12 * mm, w - doc.rightMargin, 12 * mm)
            canv.drawString(doc.leftMargin, 8 * mm, clean_text(self.footer_left)[:120])
            total = f" of {self.total_pages}" if self.total_pages else ""
            canv.drawRightString(w - doc.rightMargin, 8 * mm, f"Page {doc.page}{total}")
            canv.restoreState()

    class _Banner(Flowable):
        """Title block of the first page."""

        def __init__(self, title, subtitle, meta):
            super().__init__()
            self.title, self.subtitle, self.meta = title, subtitle, meta

        def wrap(self, avail_width, avail_height):
            self.width = avail_width
            f = fonts()
            self._title = Paragraph(self.title, ParagraphStyle("bt", fontName=f["bold"], fontSize=18, leading=22,
                                                               textColor=colors.white))
            self._sub = Paragraph(self.subtitle, ParagraphStyle("bs", fontName=f["regular"], fontSize=9.5,
                                                                leading=12.5, textColor=colors.HexColor(BRAND_LIGHT)))
            inner = avail_width - 12 * mm
            self._th = self._title.wrap(inner, avail_height)[1]
            self._sh = self._sub.wrap(inner, avail_height)[1] if self.subtitle else 0
            self.height = self._th + self._sh + 13 * mm
            return self.width, self.height

        def draw(self):
            c = self.canv
            c.saveState()
            c.setFillColor(colors.HexColor(BRAND_DARK))
            c.roundRect(0, 0, self.width, self.height, 3 * mm, stroke=0, fill=1)
            c.setFillColor(colors.HexColor(BRAND))
            c.rect(0, 0, 2.2 * mm, self.height, stroke=0, fill=1)
            self._title.drawOn(c, 6 * mm, self.height - 5 * mm - self._th)
            if self.subtitle:
                self._sub.drawOn(c, 6 * mm, self.height - 7 * mm - self._th - self._sh)
            c.setFont(fonts()["regular"], 7.5)
            c.setFillColor(colors.HexColor("#B8C4C2"))
            c.drawString(6 * mm, 3.2 * mm, clean_text(self.meta)[:160])
            c.restoreState()


def _styles() -> dict:
    f = fonts()
    dark, grey = colors.HexColor(BRAND_DARK), colors.HexColor(GREY)
    s = {
        "body": ParagraphStyle("body", fontName=f["regular"], fontSize=9.5, leading=13.2, textColor=dark,
                               spaceAfter=5, alignment=TA_LEFT),
        "h1": ParagraphStyle("h1", fontName=f["bold"], fontSize=17, leading=21, textColor=colors.HexColor(BRAND),
                             spaceBefore=12, spaceAfter=7),
        "h2": ParagraphStyle("h2", fontName=f["bold"], fontSize=13.5, leading=17, textColor=dark, spaceBefore=12,
                             spaceAfter=3),
        "h3": ParagraphStyle("h3", fontName=f["bold"], fontSize=11.2, leading=14.5, textColor=colors.HexColor(BRAND),
                             spaceBefore=9, spaceAfter=4),
        "h4": ParagraphStyle("h4", fontName=f["bold"], fontSize=10, leading=13, textColor=dark, spaceBefore=7,
                             spaceAfter=3),
        "code": ParagraphStyle("code", fontName=f["mono"], fontSize=7.6, leading=9.6, textColor=dark),
        "quote": ParagraphStyle("quote", fontName=f["italic"], fontSize=9.3, leading=13, textColor=grey,
                                spaceAfter=3),
        "toc": ParagraphStyle("toc", fontName=f["regular"], fontSize=8.8, leading=12, textColor=dark),
        "caption": ParagraphStyle("caption", fontName=f["italic"], fontSize=8, leading=10, textColor=grey,
                                  spaceAfter=6),
    }
    for n in (5, 6):
        s[f"h{n}"] = s["h4"]
    return s


def _wrap_code(text: str, width_chars: int) -> str:
    out = []
    for line in text.split("\n"):
        while len(line) > width_chars:
            out.append(line[:width_chars])
            line = "  " + line[width_chars:]
        out.append(line)
    return "\n".join(out)


def _decode_image(src: str, image_loader=None) -> bytes | None:
    if src.startswith("data:"):
        head, _, data = src.partition(",")
        try:
            return base64.b64decode(data) if ";base64" in head else urllib.parse.unquote_to_bytes(data)
        except (ValueError, TypeError):
            return None
    if image_loader:
        try:
            return image_loader(src)
        except Exception:
            return None
    return None


def describe_block(b: dict, section: str | None = None) -> str:
    """Short human description of a parsed block: ``table at line 42 (3 cols x 18 rows) in section 'X': 'start'``."""
    kind = b.get("type", "block")
    size = ""
    if kind == "table":
        size = f" ({len(b.get('header') or [])} cols x {len(b.get('rows') or [])} rows)"
    elif kind == "code":
        size = f" ({len((b.get('text') or '').splitlines())} lines)"
    elif kind == "list":
        size = f" ({len(b.get('items') or [])} items)"
    elif kind == "image":
        size = f" ({(b.get('alt') or 'no alt')[:40]!r}, {len(b.get('src') or '') // 1024} KiB source)"
    text = b.get("text") or (b.get("header") and " | ".join(b["header"])) or \
        (b.get("items") and b["items"][0].get("text")) or ""
    text = re.sub(r"data:[^)\s]+", "data:\u2026", str(text))
    text = re.sub(r"\s+", " ", re.sub(r"\"[^\"]{12,}\"", '"\u2026"', text)).strip()  # long literals: not logged
    where = f" at line {b['line']}" if b.get("line") else ""
    return (f"{kind}{where}{size}" + (f" in section {section!r}" if section and kind != "heading" else "")
            + (f": {text[:70]!r}" if text else ""))


class Renderer:
    def __init__(self, width, height, resolver=None, image_loader=None, simple_tables=False, plain=False):
        self.width, self.height = width, height
        self.inline = Inline(resolver)
        self.image_loader = image_loader
        self.simple_tables = simple_tables or plain
        self.plain = plain  # last LayoutError fallback: no boxes (quotes, code) and smaller images
        self.s = _styles()
        self.used: dict[str, int] = {}
        self.images = 0
        self.headings: list[tuple[int, str, str]] = []

    def para(self, text, style="body"):
        try:
            return Paragraph(self.inline(text), self.s[style] if isinstance(style, str) else style)
        except ValueError:  # malformed markup: plain escaped text
            return Paragraph(_esc(clean_text(text)), self.s[style] if isinstance(style, str) else style)

    def story(self, blocks: list[dict], first_title_used: bool = False) -> list:
        out = []
        for b in blocks:
            if b["type"] == "heading":
                self.section = re.sub(r"\s+", " ", b["text"]).strip()[:80]
            source = describe_block(b, getattr(self, "section", None))
            try:
                made = getattr(self, "_" + b["type"])(b)
            except Exception as exc:  # name the block in the export log, whatever the error
                if not getattr(exc, "md_source", None):
                    exc.md_source = source
                raise
            for f in made:
                if not isinstance(f, (Spacer, CondPageBreak)):
                    f._md_source = source
            out.extend(made)
        return out

    def _heading(self, b):
        level = b["level"]
        title = b["text"]
        key = slugify(title, self.used) or f"section-{len(self.used)}"
        plain = re.sub(r"<[^>]+>", "", self.inline(title))
        plain = plain.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
        self.headings.append((level, key, plain))
        markup = f'<a name="{_attr(key)}"/>{self.inline(title)}'
        style = self.s[f"h{min(level, 6)}"]
        try:
            para = _Heading(markup, style, level - 1, key, plain)
        except ValueError:
            para = _Heading(f'<a name="{_attr(key)}"/>{_esc(clean_text(title))}', style, level - 1, key, plain)
        out = [CondPageBreak(3.2 * 72 / 2.54 if level <= 2 else 2.2 * 72 / 2.54), para]
        if level == 2:
            out.append(HRFlowable(width="100%", thickness=0.8, color=colors.HexColor(BRAND), spaceBefore=0,
                                  spaceAfter=5))
        return out

    def _paragraph(self, b):
        text = re.sub(r"(?<!\\)  +\n", "<br>", b["text"])  # Markdown hard line break
        text = re.sub(r"\\\n", "<br>", text)
        return [self.para(text.replace("\n", " "))]

    def _hr(self, b):
        return [HRFlowable(width="100%", thickness=0.6, color=colors.HexColor(RULE), spaceBefore=4, spaceAfter=6)]

    def _code(self, b):
        """Code block in a shaded box, cut into boxes of at most ~70% of a page.

        A table row cannot split across pages: one box taller than the frame raised LayoutError (1.0 boxed any
        block under 6000 characters, so ~100 short lines were enough). Each chunk now fits on a page whatever the
        font metrics of the platform."""
        style = self.s["code"]
        chars = max(40, int(self.width / (style.fontSize * 0.6)) - 4)
        lines = clean_text(_wrap_code(b["text"], chars)).split("\n")
        if self.plain:
            return [Preformatted("\n".join(lines), style), Spacer(1, 5)]
        per_box = max(5, int(self.height * 0.7 / (style.leading or style.fontSize * 1.2)))
        out = []
        for start in range(0, len(lines), per_box):
            t = Table([[Preformatted("\n".join(lines[start:start + per_box]), style)]], colWidths=[self.width])
            t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(CODE_BG)),
                                   ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor(RULE)),
                                   ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                                   ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
            out.append(t)
        return out + [Spacer(1, 5)]

    def _quote(self, b):
        """Block quote: one table row per inner flowable, so a long quote splits between rows across pages.

        1.0 put the whole quote in one cell: a quote taller than the page raised LayoutError. Plain mode (last
        fallback) drops the box and indents the inner blocks."""
        inner = Renderer(self.width - 18, self.height * 0.9, self.inline.resolver, self.image_loader,
                         self.simple_tables, self.plain)
        inner.used, inner.inline = self.used, self.inline
        flow = [f for f in inner.story(b["blocks"]) if not isinstance(f, CondPageBreak)] or [Spacer(1, 1)]
        self.images += inner.images
        if self.plain or any(_too_tall(f, self.width - 18, self.height * 0.85) for f in flow):
            # A cell cannot split across pages: a block taller than the page stays outside the box.
            return [Indenter(14), *flow, Indenter(-14), Spacer(1, 5)]
        t = Table([[f] for f in flow], colWidths=[self.width], splitByRow=1)
        t.setStyle(TableStyle([("LINEBEFORE", (0, 0), (0, -1), 2.2, colors.HexColor(BRAND)),
                               ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F2F8F6")),
                               ("LEFTPADDING", (0, 0), (-1, -1), 9), ("TOPPADDING", (0, 0), (-1, -1), 1),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                               ("TOPPADDING", (0, 0), (-1, 0), 4), ("BOTTOMPADDING", (0, -1), (-1, -1), 2)]))
        return [t, Spacer(1, 5)]

    def _list(self, b):
        out = []
        counters: dict[int, int] = {}
        for item in b["items"]:
            level = item["level"]
            for deeper in [k for k in counters if k > level]:
                del counters[deeper]
            ordered = item["marker"][0].isdigit()
            if ordered:
                counters[level] = counters.get(level, 0) + 1 if level in counters else int(
                    re.match(r"\d+", item["marker"]).group(0))
                bullet = f"{counters[level]}."
            else:
                bullet = ("\u2022", "\u2013", "\u25e6")[level % 3] if fonts()["unicode"] else ("\u2022", "-", "o")[level % 3]
            text = item["text"]
            task = re.match(r"^\[( |x|X)\]\s+", text)
            if task:
                bullet = "[x]" if task.group(1).lower() == "x" else "[ ]"
                text = text[task.end():]
            text = re.sub(r"(?<!\\)  +\n", "<br>", text).replace("\n", " ")
            style = ParagraphStyle(f"li{level}", parent=self.s["body"], leftIndent=14 + 14 * level,
                                   bulletIndent=3 + 14 * level, spaceAfter=2.2,
                                   bulletFontName=fonts()["bold"] if ordered else fonts()["regular"],
                                   bulletColor=colors.HexColor(BRAND))
            try:
                out.append(Paragraph(self.inline(text), style, bulletText=bullet))
            except ValueError:
                out.append(Paragraph(_esc(clean_text(text)), style, bulletText=bullet))
        out.append(Spacer(1, 4))
        return out

    def _image(self, b):
        data = _decode_image(b["src"], self.image_loader)
        if not data:
            return [self.para(f"_[image not embedded: {b['alt'] or b['src'][:80]}]_", "caption")]
        try:
            from reportlab.lib.utils import ImageReader
            reader = ImageReader(io.BytesIO(data))
            iw, ih = reader.getSize()
        except Exception:
            return [self.para(f"_[unreadable image: {b['alt'] or 'image'}]_", "caption")]
        scale = min(self.width / iw, (self.height * (0.6 if self.plain else 0.78)) / ih,
                    1.0 if iw < self.width * 0.6 else 99)
        img = Image(io.BytesIO(data), width=iw * scale, height=ih * scale)
        img.hAlign = "CENTER"
        self.images += 1
        out = [img]
        if b["alt"]:
            out.append(Paragraph(_esc(clean_text(b["alt"])), ParagraphStyle("cap", parent=self.s["caption"],
                                                                            alignment=1)))
        if self.plain:
            return out + [Spacer(1, 4)]
        return [KeepTogether(out), Spacer(1, 4)]

    # -- tables
    _LINK = re.compile(r"!?\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)")
    LONG_WORD_CHARS = 10  # a longer word (host name, kebab-case key, 64-hex hash) is split by ReportLab

    @classmethod
    def _plain_cell(cls, text):
        return re.sub(r"[*_`]", "", cls._LINK.sub(r"\1", text or "")).replace("<br>", " ")

    def _col_widths(self, header, rows, font_size):
        """Column widths that always fill the frame, shared in proportion to each column's text.

        Row height is set by the column whose text needs the most lines, so a column gets width in
        proportion to its average text length (``water-filling``): between a minimum (bold header words never
        split, words up to LONG_WORD_CHARS) and the width of its longest cell on one line. Until 1.2 long
        words set the minimum (up to 28 chars): with host names and keys the minimums alone filled the frame
        and the widths were split in proportion to them, leaving Evidence ~16% of the width.
        """
        n = len(header)
        f = fonts()
        pad = 8 + 1  # LEFT/RIGHTPADDING 4 + 4, and rounding
        char_w = pdfmetrics.stringWidth("abcdefghijklmnopqrstuvwxyz0123456789", f["regular"], font_size) / 36

        def word_w(word, bold=False):  # measured, so a bold header word never wraps mid-word
            return pdfmetrics.stringWidth(word, f["bold" if bold else "regular"], font_size)

        mins, caps, weights = [], [], []
        for c in range(n):
            cells = [self._plain_cell(r[c]) for r in rows] or [""]
            head_w = max((word_w(w, True) for w in self._plain_cell(header[c]).split()), default=0)
            words = [w[:self.LONG_WORD_CHARS] for t in cells for w in t.split()]
            body_w = max((word_w(w) for w in words), default=0)
            longest = max(len(t) for t in cells)
            mins.append(max(head_w + pad, body_w + pad, 24))
            caps.append(max(mins[-1], longest * char_w + pad + 2))
            weights.append(max(3.0, sum(len(t) for t in cells) / len(cells)))
        if sum(mins) >= self.width:
            return [self.width * m / sum(mins) for m in mins]
        if sum(caps) <= self.width:  # everything fits on one line: share the spare width by text length
            spare = self.width - sum(caps)
            return [c + spare * w / sum(weights) for c, w in zip(caps, weights)]
        widths = [None] * n
        for _ in range(n + 1):
            free = [i for i in range(n) if widths[i] is None]
            if not free:
                break
            room = self.width - sum(w for w in widths if w is not None)
            share = room / sum(weights[i] for i in free)
            want = {i: weights[i] * share for i in free}
            fit = {i: min(max(want[i], mins[i]), caps[i]) for i in free}
            # Fix only one side per pass: the columns at their minimum when the clamped widths overflow the
            # room, else those at their cap. Fixing both sides at once could leave no free column while the
            # widths did not fill the frame (ZeroDivisionError on the next pass).
            over = sum(fit.values()) - room
            if abs(over) < 1e-6:
                for i in free:
                    widths[i] = fit[i]
                break
            for i in free:
                if (fit[i] > want[i]) if over > 0 else (fit[i] < want[i]):
                    widths[i] = fit[i]
        widths = [w if w is not None else mins[i] for i, w in enumerate(widths)]
        scale = self.width / sum(widths)
        return [w * scale for w in widths]

    def _table(self, b):
        header, rows, aligns = b["header"], b["rows"], b["aligns"]
        n = len(header)
        size = 8.6 if n <= 4 else 7.8 if n <= 6 else 7.0
        f = fonts()
        if self.simple_tables:
            return self._table_as_list(header, rows)
        cell = ParagraphStyle("cell", parent=self.s["body"], fontSize=size, leading=size * 1.3, spaceAfter=0)
        head = ParagraphStyle("head", parent=cell, fontName=f["bold"], textColor=colors.white)
        styles = [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(BRAND_DARK)),
                  ("VALIGN", (0, 0), (-1, -1), "TOP"),
                  ("LINEBELOW", (0, 0), (-1, -1), 0.35, colors.HexColor(RULE)),
                  ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor(RULE)),
                  ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                  ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
        data = [[self._cell(h, head, aligns[i]) for i, h in enumerate(header)]]
        for r, row in enumerate(rows, start=1):
            if r % 2 == 0:
                styles.append(("BACKGROUND", (0, r), (-1, r), colors.HexColor(ZEBRA)))
            line = []
            for c, value in enumerate(row):
                priority = re.fullmatch(r"\**\s*(P[0-3])\s*\**", value.strip())
                if priority:
                    bg, fg = PRIORITY_COLORS[priority.group(1)]
                    styles.append(("BACKGROUND", (c, r), (c, r), colors.HexColor(bg)))
                    pst = ParagraphStyle("prio", parent=cell, fontName=f["bold"], textColor=colors.HexColor(fg),
                                         alignment=1)
                    line.append(Paragraph(priority.group(1), pst))
                else:
                    line.append(self._cell(value, cell, aligns[c]))
            data.append(line)
        table = Table(data, colWidths=self._col_widths(header, rows, size), repeatRows=1, hAlign="LEFT")
        table.setStyle(TableStyle(styles))
        return [table, Spacer(1, 7)]

    def _cell(self, text, style, align):
        st = ParagraphStyle("c", parent=style, alignment={"LEFT": 0, "CENTER": 1, "RIGHT": 2}[align])
        try:
            return Paragraph(self.inline(text.replace("<br>", "<br>")), st)
        except ValueError:
            return Paragraph(_esc(clean_text(text)), st)

    def _table_as_list(self, header, rows):
        """Fallback when a table row is taller than a page: one block per row."""
        out = []
        for row in rows:
            parts = [f"**{h}:** {v}" for h, v in zip(header, row) if v.strip()]
            out.append(self.para("<br>".join(parts)))
            out.append(HRFlowable(width="100%", thickness=0.3, color=colors.HexColor(RULE), spaceAfter=4))
        return out


# --------------------------------------------------------------------------- document
def _title_and_rest(blocks: list[dict]) -> tuple[str | None, list[dict]]:
    for i, b in enumerate(blocks):
        if b["type"] == "heading" and b["level"] == 1:
            return b["text"], blocks[:i] + blocks[i + 1:]
        if b["type"] == "heading":
            break
    return None, blocks


def markdown_to_pdf(markdown: str, pdf_path, *, title: str | None = None, subtitle: str | None = None,
                    source_name: str | None = None, link_resolver=None, image_loader=None,
                    contents: bool = True, landscape_tables: bool = False) -> dict:
    """Render one Markdown report to ``pdf_path``. Returns ``{"pages", "links", "images", "fonts"}``.

    ``link_resolver(href) -> str | None`` maps each Markdown link target (see :func:`resolve_link`);
    ``image_loader(src) -> bytes | None`` loads non-``data:`` images."""
    if not available():
        raise RuntimeError(unavailable_reason())
    blocks = parse_blocks(markdown)
    doc_title, rest = _title_and_rest(blocks)
    title = title or doc_title or (source_name or "Report")
    if len(title) > TITLE_MAX:  # the banner is one block: a title taller than the page raised LayoutError
        title = title[:TITLE_MAX].rstrip() + "\u2026"
    pagesize = landscape(A4) if landscape_tables else A4
    margins = dict(leftMargin=16 * mm, rightMargin=16 * mm, topMargin=19 * mm, bottomMargin=17 * mm)
    width = pagesize[0] - margins["leftMargin"] - margins["rightMargin"]
    height = pagesize[1] - margins["topMargin"] - margins["bottomMargin"]
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    plain_title = re.sub(r"[*_`]", "", re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", title))

    def build(target, total, mode):
        r = Renderer(width, height, link_resolver, image_loader, simple_tables=mode != "normal",
                     plain=mode == "plain")
        body = r.story(rest)
        head = [_Banner(r.inline(title), r.inline(subtitle) if subtitle else "",
                        f"Generated {stamp}" + (f" from {source_name}" if source_name else "")), Spacer(1, 8)]
        h2 = [h for h in r.headings if h[0] == 2]
        if contents and len(h2) >= 3:
            head += [*_contents_strip(h2, width, r.s["toc"]), Spacer(1, 8)]
        head[0]._md_source = f"title banner ({len(title)} chars): {plain_title[:70]!r}"
        doc = _Doc(target, pagesize=pagesize, title=plain_title, author="MongoDB log diagnostic agent",
                   subject=source_name or "", creator=f"report-pdf {RENDERER_VERSION}",
                   header_title=plain_title, footer_left=source_name or "", total_pages=total, **margins)
        doc.outline_base = min((h[0] for h in r.headings), default=1) - 1
        doc.build(head + body, canvasmaker=_Canvas)
        return doc.page, r

    # LayoutError = one flowable taller than the page frame. Retry with tables as lists, then without any boxed
    # block. Font metrics differ between platforms (DejaVu vs Helvetica), so a report can overflow on one only.
    # The second build (with the page total in the footer) is retried too: it writes the real file.
    modes = ("normal", "simple_tables", "plain")
    errors, blocks_at_fault = [], []
    for mode in modes:
        try:
            pages, _ = build(io.BytesIO(), None, mode)
            pages, r = build(str(pdf_path), pages, mode)
            break
        except LayoutError as exc:
            errors.append(f"{mode}: {_layout_error_summary(exc)}")
            blocks_at_fault.append(getattr(exc, "md_source", None) or "unknown block")
            logger.warning("PDF layout retry source=%s mode=%s error=%s", source_name, mode, errors[-1])
    else:
        culprit = blocks_at_fault[-1]
        per_mode = "; ".join(e.replace(f"{culprit} -> ", "") for e in errors)
        err = LayoutError(f"{source_name or 'report'}: {culprit} does not fit on a page in any layout mode "
                          f"({per_mode})")
        err.md_source = culprit
        raise err
    return {"pages": pages, "links": r.inline.links, "images": r.images,
            "fonts": fonts().get("family", "base14"), "simple_tables": mode != "normal", "layout_mode": mode,
            "layout_retries": errors}


TITLE_MAX = 240          # characters of the banner title (one unsplittable block)
CONTENTS_PER_ROW = 8     # H2 links per row of the contents strip (a row is the unit of a page split)
CONTENTS_MAX = 120       # H2 links listed; more are summarised as "+N more sections"


def _contents_strip(h2: list[tuple[int, str, str]], width: float, style) -> list:
    """Links to the H2 sections in a shaded box that splits between rows across pages.

    1.1 put every link in ONE table cell: a cell cannot split, so ~65 long H2 titles (one per finding) made
    a box taller than the page and every layout mode failed with LayoutError."""
    sep = " \u00a0\u00b7\u00a0 " if fonts()["unicode"] else " | "
    ellipsis = "\u2026"
    links = [f'<a href="#{_attr(k)}" color="{BRAND}">{_esc(t[:90] + (ellipsis if len(t) > 90 else ""))}</a>'
             for _, k, t in h2[:CONTENTS_MAX]]
    if len(h2) > CONTENTS_MAX:
        links.append(f"<i>+{len(h2) - CONTENTS_MAX} more sections (see the PDF outline)</i>")
    rows = []
    for n in range(0, len(links), CONTENTS_PER_ROW):
        text = sep.join(links[n:n + CONTENTS_PER_ROW])
        rows.append([Paragraph(("<b>Contents</b>\u00a0\u00a0 " if n == 0 else "") + text, style)])
    box = Table(rows, colWidths=[width], splitByRow=1)
    box.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(BRAND_LIGHT)),
                             ("LEFTPADDING", (0, 0), (-1, -1), 7), ("TOPPADDING", (0, 0), (-1, -1), 2),
                             ("BOTTOMPADDING", (0, 0), (-1, -1), 2), ("TOPPADDING", (0, 0), (-1, 0), 5),
                             ("BOTTOMPADDING", (0, -1), (-1, -1), 5)]))
    box._md_source = f"contents strip ({len(h2)} H2 links)"
    return [box]


def _too_tall(flowable, width: float, limit: float) -> bool:
    """True when ``flowable`` (wrapped at ``width``) is taller than ``limit`` points."""
    try:
        return flowable.wrap(width, limit * 4)[1] > limit
    except Exception:  # noqa: BLE001 - measuring is best effort; build() still has the fallbacks
        return False


def _layout_error_summary(exc: Exception) -> str:
    """Short LayoutError text: the Markdown block (type, line, section, start of its text), the ReportLab
    flowable and its size against the frame, and the page (no long dumps).

    1.1 took the start of the content from the first quote of ReportLab's message, which is often the NEXT
    flowable (e.g. ``_Banner ... starting 'body'``): the Markdown block now comes from ``_md_source``."""
    raw = re.sub(r"\s+", " ", str(exc).split(" [markdown: ")[0])
    text = re.sub(r"<(\w+) at 0x[0-9a-fA-F]+>", r"\1: ", raw)
    kind = re.search(r"Flowable <(?:[\w.]+\.)?(\w+)", text) or re.search(r"class '(?:[\w.]+\.)?(\w+)'", text) \
        or re.search(r"\b(\w+): ", text)
    size = re.search(r"\(([\d.]+) ?x ?([\d.]+)\)", text) or re.search(r"\(([\d.]+)x([\d.]+) points\)", text)
    frame = re.search(r"too large for frame \(([\d.]+)x([\d.]+) points\)", text) or \
        re.search(r"in frame '[^']*'\(([\d.]+) x ([\d.]+)\*?\)", text)
    detail = (kind.group(1) if kind else "flowable") + (
        f" {float(size.group(1)):.0f}x{float(size.group(2)):.0f}pt" if size else "")
    if frame and frame.lastindex == 2:
        detail += f" > frame {float(frame.group(1)):.0f}x{float(frame.group(2)):.0f}pt"
    if "Splitting error" in text:
        detail = "split part does not fit: " + detail
    source = getattr(exc, "md_source", None)
    page = getattr(exc, "page", None)
    if source:
        return f"{source} -> {detail}" + (f" on page {page}" if page else "")
    content = re.search(r"'([^']{0,80})", text)
    return detail + (f" starting {content.group(1)!r}" if content else "")


# --------------------------------------------------------------------------- batch export
def report_paths(paths: list[str], pdf_dir: str = f"cluster/reports/{PDF_DIR}") -> list[str]:
    """Markdown reports among day-relative paths: ``*/reports/**.md``, outside the PDF directory."""
    out = []
    for p in paths:
        parts = p.split("/")
        if p.endswith(".md") and len(parts) >= 3 and parts[1] == "reports" and not p.startswith(pdf_dir + "/"):
            out.append(p)
    return sorted(out)


def digest(markdown: str, names: dict[str, str]) -> str:
    """Change detector: the Markdown, the set of exported reports (links) and the renderer version."""
    h = hashlib.sha256()
    h.update(RENDERER_VERSION.encode())
    h.update(json.dumps(names, sort_keys=True).encode())
    h.update((markdown or "").encode("utf-8"))
    return h.hexdigest()


def subtitle_for(path: str, day: str | None = None, cluster: str | None = None) -> str:
    parts = path.split("/")
    what = ("Cluster summary" if parts[0] == "cluster" else f"Node {parts[0]} · log {parts[2]}"
            if len(parts) >= 3 else path)
    return " · ".join(x for x in (what, f"cluster {cluster}" if cluster else "", day or "") if x)


def export_folder(root, out_dir=None, force: bool = False) -> dict:
    """Export every report under a local day folder (``<root>/<node>/reports/<log>/report.md`` and
    ``<root>/cluster/reports/*.md``) to ``out_dir`` (default ``<root>/cluster/reports/pdf``)."""
    root = Path(root)
    out_dir = Path(out_dir) if out_dir else root / "cluster" / "reports" / PDF_DIR
    pdf_dir = posixpath.relpath(out_dir.resolve().as_posix(), root.resolve().as_posix())
    paths = report_paths([p.relative_to(root).as_posix() for p in root.rglob("*.md")], pdf_dir)
    names = pdf_names(paths)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / MANIFEST_FILE
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, ValueError):
        manifest = {}
    files, result = {}, {"written": [], "skipped": [], "failed": []}
    for path in paths:
        text = (root / path).read_text(encoding="utf-8")
        d = digest(text, names)
        target = out_dir / names[path]
        prev = (manifest.get("files") or {}).get(path) or {}
        if not force and prev.get("sha256") == d and target.is_file():
            files[path] = prev
            result["skipped"].append(names[path])
            continue

        def load(src, base=posixpath.dirname(path)):
            local = (root / posixpath.normpath(posixpath.join(base, urllib.parse.unquote(src)))).resolve()
            return local.read_bytes() if root.resolve() in local.parents and local.is_file() else None
        try:
            info = markdown_to_pdf(text, target, subtitle=subtitle_for(path, root.name), source_name=path,
                                   link_resolver=lambda href, p=path: resolve_link(href, p, names, pdf_dir),
                                   image_loader=load)
            files[path] = {"pdf": names[path], "sha256": d, **info}
            result["written"].append(names[path])
        except Exception as exc:
            result["failed"].append({"report": path, "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
    manifest = {"renderer_version": RENDERER_VERSION, "generated_at": datetime.now(timezone.utc).isoformat(
        timespec="seconds"), "files": files}
    manifest_path.write_text(json.dumps(manifest, indent=2))
    return {**result, "out_dir": str(out_dir), "files": files}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", help="day folder (<prefix>/<day>) to export every report of")
    ap.add_argument("--out", help="output directory (default <root>/cluster/reports/pdf)")
    ap.add_argument("--markdown", help="single Markdown file")
    ap.add_argument("--pdf", help="output PDF for --markdown")
    ap.add_argument("--force", action="store_true", help="re-render unchanged reports")
    args = ap.parse_args(argv)
    if not available():
        print(unavailable_reason(), file=sys.stderr)
        return 2
    if args.markdown:
        out = args.pdf or str(Path(args.markdown).with_suffix(".pdf"))
        info = markdown_to_pdf(Path(args.markdown).read_text(encoding="utf-8"), out,
                               source_name=Path(args.markdown).name)
        print(json.dumps({"pdf": out, **info}, indent=2))
        return 0
    if not args.root:
        ap.error("--root or --markdown is required")
    result = export_folder(args.root, args.out, args.force)
    print(json.dumps({k: v for k, v in result.items() if k != "files"}, indent=2))
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
