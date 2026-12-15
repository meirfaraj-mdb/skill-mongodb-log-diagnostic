#!/usr/bin/env python3
"""Render preview images of the Slack message and the Jira issues built by the notification step.

The input is the exact JSON the pipeline sends or exports:

* Slack: a ``chat.postMessage`` / incoming-webhook payload (``{"text", "blocks", "channel"?}``) or the
  ``slack-messages.json`` export (``{"messages": [payload, ...]}``);
* Jira: REST ``fields`` objects, ``{"key", "fields"}`` items (issues created through the API) or the
  ``jira-issues.json`` bulk-create export (``{"issueUpdates": [{"fields": ...}, ...]}``).

The images are approximations drawn with matplotlib (Agg, no display, no network): they show what the
reader will see, they are not screenshots. Only the standard library and matplotlib are required;
when matplotlib is missing the render functions return False and the Markdown section says so.

CLI::

    notification_preview.py --slack slack-messages.json --jira jira-issues.json --out-dir previews \
        [--markdown previews.md] [--append-to cluster-summary.md] [--jira-base-url https://org.atlassian.net]
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

START = "<!-- mldiag:notification-previews -->"
END = "<!-- /mldiag:notification-previews -->"
WIDTH = 760          # layout units (1 unit = 1 pt = 1 px at 72 dpi)
SCALE_DPI = 144      # saved at 2x for sharp text
MAX_JIRA_ISSUES = 3
MAX_DESCRIPTION_LINES = 40

SLACK = {"bg": "#FFFFFF", "bar": "#3F0E40", "bar_text": "#FFFFFF", "text": "#1D1C1D", "muted": "#616061",
         "link": "#1264A3", "code": "#E01E5A", "code_bg": "#F6F6F6", "mention_bg": "#E8F5FA",
         "rule": "#DDDDDD", "avatar": "#00684A", "badge_bg": "#E8E8E8", "dot_red": "#DD2E44",
         "dot_orange": "#F4900C"}
JIRA = {"bg": "#FFFFFF", "text": "#172B4D", "muted": "#5E6C84", "link": "#0052CC", "rule": "#DFE1E6",
        "panel": "#F4F5F7", "code": "#172B4D", "code_bg": "#F4F5F7", "bar": "#0052CC", "bar_text": "#FFFFFF"}
PRIORITY_COLORS = {"highest": "#CD1317", "high": "#E9494A", "medium": "#E97F33", "low": "#2D8738",
                   "lowest": "#57A55A", "p0": "#CD1317", "p1": "#E9494A", "p2": "#E97F33", "p3": "#2D8738"}


# --------------------------------------------------------------------------- input loading
def _load(obj):
    if isinstance(obj, (str, Path)):
        return json.loads(Path(obj).read_text(encoding="utf-8"))
    return obj


def load_slack_messages(obj) -> list[dict]:
    """Slack payloads from a payload dict, a list of payloads, ``{"messages": [...]}`` or a file path."""
    data = _load(obj)
    if isinstance(data, dict) and isinstance(data.get("messages"), list):
        data = data["messages"]
    if isinstance(data, dict):
        data = [data]
    return [m for m in data or [] if isinstance(m, dict) and (m.get("blocks") or m.get("attachments") or m.get("text"))]


def load_jira_issues(obj) -> list[dict]:
    """Normalised ``{"key", "fields"}`` items from fields, created items, a bulk body or a file path."""
    data = _load(obj)
    if isinstance(data, dict) and isinstance(data.get("issueUpdates"), list):
        data = data["issueUpdates"]
    if isinstance(data, dict):
        data = [data]
    out = []
    for item in data or []:
        if not isinstance(item, dict):
            continue
        fields = item.get("fields") if isinstance(item.get("fields"), dict) else item
        if isinstance(fields, dict) and fields.get("summary"):
            out.append({"key": item.get("key"), "fields": fields, "status": item.get("status")})
    return out


# --------------------------------------------------------------------------- inline markup -> styled runs
# Emoji shortcodes drawn as a colored dot (the preview font has no emoji glyphs); matched before _italic_.
SLACK_EMOJI_DOTS = {":red_circle:": ("●", "dot_red"), ":large_orange_circle:": ("●", "dot_orange")}
_SLACK_TOKEN = re.compile("(" + "|".join(re.escape(k) for k in SLACK_EMOJI_DOTS)
                          + r"|\*[^*\n]+\*|`[^`\n]+`|<[^>\n]+>|_[^_\n]+_)")
_JIRA_TOKEN = re.compile(r"(\*[^*\n]+\*|\{\{[^}\n]+\}\}|\[[^\]\n|]+\|[^\]\n]+\]|_[^_\n]+_)")


def _slack_link(inner: str) -> tuple[str, str]:
    target, _, label = inner.partition("|")
    if target.startswith("@"):
        return "@" + (label or target[1:]), "mention"
    if target.startswith("#"):
        return "#" + (label or target[1:]), "mention"
    if target.startswith("!subteam^"):
        return "@" + (label or "group-" + target.split("^", 1)[1][-4:]), "mention"
    if target.startswith("!"):
        return "@" + (label or target[1:]), "mention"
    return label or target, "link"


def slack_runs(text: str, base: str = "normal") -> list[tuple[str, str]]:
    """Slack mrkdwn -> [(text, style)] with style in normal|bold|italic|code|link|mention|dot_red|dot_orange."""
    runs = []
    for part in _SLACK_TOKEN.split(text or ""):
        if not part:
            continue
        if part in SLACK_EMOJI_DOTS:
            runs.append(SLACK_EMOJI_DOTS[part])
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            runs += [(t, "bold") for t, _ in slack_runs(part[1:-1])]
        elif part.startswith("`") and part.endswith("`"):
            runs.append((html.unescape(part[1:-1]), "code"))
        elif part.startswith("<") and part.endswith(">"):
            label, style = _slack_link(html.unescape(part[1:-1]))
            runs.append((label, style))
        elif part.startswith("_") and part.endswith("_") and len(part) > 2:
            runs.append((html.unescape(part[1:-1]), "italic"))
        else:
            runs.append((html.unescape(part), base))
    return runs


def jira_runs(text: str, base: str = "normal") -> list[tuple[str, str]]:
    """Jira wiki markup -> [(text, style)]: *bold*, _italic_, {{monospace}}, [label|url]."""
    runs = []
    for part in _JIRA_TOKEN.split(text or ""):
        if not part:
            continue
        if part.startswith("*") and part.endswith("*") and len(part) > 2:
            runs.append((part[1:-1], "bold"))
        elif part.startswith("{{"):
            runs.append((part[2:-2], "code"))
        elif part.startswith("[") and "|" in part:
            runs.append((part[1:-1].split("|", 1)[0], "link"))
        elif part.startswith("_") and part.endswith("_") and len(part) > 2:
            runs.append((part[1:-1], "italic"))
        else:
            runs.append((part, base))
    return runs


# --------------------------------------------------------------------------- tiny layout engine
class Canvas:
    """Collects draw operations in layout units, then paints them on one matplotlib figure."""

    def __init__(self, theme: dict):
        from matplotlib.font_manager import FontProperties
        from matplotlib.textpath import TextToPath
        self.theme, self.ops, self.y = theme, [], 0.0
        self._t2p, self._fp, self._cache = TextToPath(), FontProperties, {}

    def font(self, style: str, size: float):
        family = "DejaVu Sans Mono" if style == "code" else "DejaVu Sans"
        weight = "bold" if style in ("bold", "title") else "normal"
        slant = "italic" if style == "italic" else "normal"
        return self._fp(family=family, weight=weight, style=slant, size=size)

    def width(self, text: str, style: str, size: float) -> float:
        key = (text, style, size)
        if key not in self._cache:
            w, _, _ = self._t2p.get_text_width_height_descent(text.replace("$", "S"), self.font(style, size),
                                                              ismath=False)
            self._cache[key] = w
        return self._cache[key]

    # primitives ---------------------------------------------------------------------------
    def rect(self, x, y, w, h, color, radius=0.0, edge=None):
        self.ops.append(("rect", x, y, w, h, color, radius, edge))

    def text(self, x, y, s, style, size, color, ha="left"):
        self.ops.append(("text", x, y, s, style, size, color, ha))

    def rule(self, x0, x1, y, color):
        self.ops.append(("line", x0, x1, y, color))

    # flow ----------------------------------------------------------------------------------
    def flow(self, runs, x0, x1, size, color, line_gap=1.45, colors=None, max_lines=None) -> int:
        """Lay out styled runs between x0..x1 from self.y; wraps words, breaks long tokens. Returns lines."""
        colors = colors or {}
        line_h = size * line_gap
        words = []
        for text, style in runs:
            for piece in re.split(r"(\s+)", text.replace("\n", " ")):
                if piece:
                    words.append((piece, style))
        x, lines, line_started = x0, 1, False
        for piece, style in words:
            if piece.isspace():
                if line_started:
                    x += self.width(" ", style, size)
                continue
            w = self.width(piece, style, size)
            if x + w > x1 and line_started:
                if max_lines and lines >= max_lines:
                    self.text(x, self.y + size, "…", "normal", size, color)
                    break
                x, lines, line_started = x0, lines + 1, False
                self.y += line_h
            while w > x1 - x0:  # a single token wider than the column (URI, fingerprint)
                cut = max(1, int(len(piece) * (x1 - x) / w) - 1)
                self._run(x, piece[:cut], style, size, color, colors)
                piece = piece[cut:]
                w = self.width(piece, style, size)
                x, lines = x0, lines + 1
                self.y += line_h
            self._run(x, piece, style, size, color, colors)
            x += w
            line_started = True
        self.y += line_h
        return lines

    def _run(self, x, piece, style, size, color, colors):
        c = colors.get(style) or color
        w = self.width(piece, style, size)
        if style == "code":
            self.rect(x - 1.5, self.y + 1, w + 3, size * 1.3, self.theme["code_bg"], radius=2)
        if style == "mention":
            self.rect(x - 1.5, self.y + 1, w + 3, size * 1.3, self.theme.get("mention_bg", "#FFFFFF"), radius=2)
        self.text(x, self.y + size, piece, style, size, c)

    # paint ---------------------------------------------------------------------------------
    def save(self, path: str, height: float) -> None:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import FancyBboxPatch, Rectangle
        fig = plt.figure(figsize=(WIDTH / 72, height / 72), dpi=72)
        ax = fig.add_axes([0, 0, 1, 1])
        ax.set_xlim(0, WIDTH)
        ax.set_ylim(height, 0)
        ax.axis("off")
        fig.patch.set_facecolor(self.theme["bg"])
        for op in self.ops:
            if op[0] == "rect":
                _, x, y, w, h, color, radius, edge = op
                if radius:
                    patch = FancyBboxPatch((x + radius, y + radius), max(w - 2 * radius, 0.1),
                                           max(h - 2 * radius, 0.1), boxstyle=f"round,pad={radius}",
                                           facecolor=color, edgecolor=edge or color, linewidth=0.8)
                else:
                    patch = Rectangle((x, y), w, h, facecolor=color, edgecolor=edge or color, linewidth=0.8)
                ax.add_patch(patch)
            elif op[0] == "line":
                _, x0, x1, y, color = op
                ax.plot([x0, x1], [y, y], color=color, linewidth=0.8)
            else:
                _, x, y, s, style, size, color, ha = op
                ax.text(x, y, s, fontproperties=self.font(style, size), color=color, ha=ha, va="baseline")
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(path, dpi=SCALE_DPI, facecolor=self.theme["bg"])
        plt.close(fig)
        _shrink(path)


def _shrink(path: str, colors: int = 64) -> None:
    """Palette-quantise the PNG (about 4x smaller) so the base64 copy in the summary stays small."""
    try:
        from PIL import Image  # installed with matplotlib
        with Image.open(path) as im:
            # FASTOCTREE keeps small saturated areas (the red / orange priority bars) that MEDIANCUT merges
            small = im.convert("RGB").quantize(colors=colors, method=Image.Quantize.FASTOCTREE)
        small.save(path, "PNG", optimize=True)
    except Exception:  # keep the full-colour image
        pass


def _matplotlib_ok() -> bool:
    try:
        import matplotlib  # noqa: F401
        return True
    except ImportError:
        return False


def _initials(name: str) -> str:
    return "".join(w[0] for w in re.findall(r"[A-Za-z0-9]+", name)[:2]).upper() or "M"


# --------------------------------------------------------------------------- Slack
def _slack_blocks(c, blocks, left, right, colors) -> None:
    """Draw Slack header/section/context/divider blocks between left..right from c.y."""
    t = c.theme
    for block in blocks:
        kind = block.get("type")
        if kind == "header":
            c.y += 2
            c.flow([(block.get("text", {}).get("text", ""), "bold")], left, right, 15, t["text"])
            c.y += 2
        elif kind == "section":
            for line in str((block.get("text") or {}).get("text", "")).split("\n"):
                c.flow(slack_runs(line), left, right, 12.5, t["text"], colors=colors)
            for f in block.get("fields") or []:
                c.flow(slack_runs(str(f.get("text", ""))), left, right, 12.5, t["text"], colors=colors)
            c.y += 6
        elif kind == "context":
            for el in block.get("elements") or []:
                c.flow(slack_runs(str(el.get("text", ""))), left, right, 10.5, t["muted"], colors=colors)
            c.y += 4
        elif kind == "divider":
            c.rule(left, right, c.y + 6, t["rule"])
            c.y += 14


def render_slack_preview(payload, png_path: str, *, channel: str | None = None,
                         bot_name: str = "MongoDB Log Diagnostic", timestamp: datetime | None = None,
                         mode_note: str | None = None) -> bool:
    """Draw the Slack message (header/section/context/divider blocks, then attachments with their color bar).

    Returns False without matplotlib."""
    messages = load_slack_messages(payload)
    if not messages or not _matplotlib_ok():
        return False
    msg = messages[0]
    t = SLACK
    c = Canvas(t)
    pad, left = 20, 76
    right = WIDTH - pad
    name = channel or msg.get("channel") or "channel bound to the webhook"
    c.rect(0, 0, WIDTH, 44, t["bar"])
    c.text(pad, 28, ("# " + name.lstrip("#")) if not name.startswith("channel ") else name, "bold", 14, t["bar_text"])
    if mode_note:
        c.text(right, 28, mode_note, "normal", 10.5, "#D8C6D9", ha="right")
    c.y = 60
    c.rect(pad, c.y, 40, 40, t["avatar"], radius=6)
    c.text(pad + 20, c.y + 26, _initials(bot_name), "bold", 15, "#FFFFFF", ha="center")
    c.text(left, c.y + 14, bot_name, "bold", 13.5, t["text"])
    bx = left + c.width(bot_name, "bold", 13.5) + 8
    c.rect(bx, c.y + 2, 30, 15, t["badge_bg"], radius=2)
    c.text(bx + 15, c.y + 13.5, "APP", "bold", 8.5, t["muted"], ha="center")
    when = (timestamp or datetime.now(timezone.utc)).strftime("%H:%M UTC")
    c.text(bx + 38, c.y + 14, when, "normal", 10.5, t["muted"])
    c.y += 24
    colors = {"link": t["link"], "mention": t["link"], "code": t["code"], "dot_red": t["dot_red"],
              "dot_orange": t["dot_orange"]}
    blocks = msg.get("blocks")
    if not blocks and not msg.get("attachments"):
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": msg.get("text", "")}}]
    _slack_blocks(c, blocks or [], left, right, colors)
    for attachment in msg.get("attachments") or []:  # secondary content, after the blocks, with its color bar
        top = c.y + 2
        c.y += 2
        _slack_blocks(c, attachment.get("blocks") or [], left + 12, right, colors)
        if attachment.get("blocks"):
            c.y -= 4  # no gap below the last block inside the bar
            c.rect(left, top, 4, max(c.y - top, 4), attachment.get("color") or t["rule"], radius=1.5)
            c.y += 8
    c.y += 10
    c.rule(0, WIDTH, c.y, t["rule"])
    c.text(pad, c.y + 18, "Preview rendered from the Slack payload — not a screenshot; the Slack client may wrap "
           "lines differently.", "italic", 9.5, t["muted"])
    c.save(png_path, c.y + 30)
    return True


# --------------------------------------------------------------------------- Jira
def _jira_description_lines(description: str) -> list[str]:
    lines = [ln.rstrip() for ln in str(description or "").splitlines()]
    return lines[:MAX_DESCRIPTION_LINES] + (["…"] if len(lines) > MAX_DESCRIPTION_LINES else [])


def _issue_block(c: Canvas, issue: dict, project: str, base_url: str | None, status: str) -> None:
    t = JIRA
    pad = 24
    right = WIDTH - pad
    f = issue["fields"]
    key = issue.get("key") or f"{project}-new"
    issue_type = (f.get("issuetype") or {}).get("name", "Issue")
    priority = (f.get("priority") or {}).get("name", "")
    c.text(pad, c.y + 12, f"Projects / {project} / {key}", "normal", 10.5, t["muted"])
    if base_url and issue.get("key"):
        c.text(right, c.y + 12, f"{base_url.rstrip('/')}/browse/{issue['key']}", "normal", 10, t["link"], ha="right")
    c.y += 22
    c.flow([(f.get("summary", ""), "bold")], pad, right, 17, t["text"], line_gap=1.35)
    c.y += 4
    # chips: type, priority, status
    x = pad
    for label, color in ((issue_type, "#6554C0"), (f"Priority: {priority}" if priority else "", PRIORITY_COLORS.get(
            priority.lower(), "#5E6C84")), (status, "#42526E")):
        if not label:
            continue
        w = c.width(label, "bold", 10) + 16
        c.rect(x, c.y, w, 20, color, radius=3)
        c.text(x + 8, c.y + 14, label, "bold", 10, "#FFFFFF")
        x += w + 8
    c.y += 32
    # details panel
    details = []
    assignee = f.get("assignee") or {}
    details.append(("Assignee", next(iter(assignee.values()), "") if assignee else "Unassigned"))
    if f.get("labels"):
        details.append(("Labels", ", ".join(f["labels"])))
    if f.get("components"):
        details.append(("Components", ", ".join(x.get("name", "") for x in f["components"])))
    if (f.get("parent") or {}).get("key"):
        details.append(("Parent", f["parent"]["key"]))
    for k, v in f.items():
        if k.startswith("customfield_") and isinstance(v, str):
            details.append(("Epic link" if re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", v) else k, v))
    top = c.y
    ops_before = len(c.ops)
    c.y += 10
    for label, value in details:
        c.text(pad + 12, c.y + 11, label, "bold", 10.5, t["muted"])
        c.flow([(str(value), "normal")], pad + 120, right - 12, 10.5, t["text"], line_gap=1.5)
    c.y += 4
    c.ops.insert(ops_before, ("rect", pad, top, right - pad, c.y - top, t["panel"], 4, t["rule"]))
    c.y += 14
    c.text(pad, c.y + 12, "Description", "bold", 12, t["text"])
    c.y += 22
    colors = {"link": t["link"], "code": t["code"]}
    for line in _jira_description_lines(f.get("description", "")):
        if not line.strip():
            c.y += 6
        elif line.strip() == "----":
            c.rule(pad, right, c.y + 6, t["rule"])
            c.y += 12
        elif m := re.match(r"^h([1-6])\.\s*(.*)$", line):
            c.y += 4
            c.flow([(m.group(2), "bold")], pad, right, 13 if m.group(1) in "123" else 12, t["text"])
        elif m := re.match(r"^\s*([*#-])\s+(.*)$", line):
            c.text(pad + 4, c.y + 11, "•", "normal", 11, t["text"])
            c.flow(jira_runs(m.group(2)), pad + 18, right, 11, t["text"], colors=colors)
        else:
            c.flow(jira_runs(line), pad, right, 11, t["text"], colors=colors)


def render_jira_preview(issues, png_path: str, *, base_url: str | None = None, mode_note: str | None = None,
                        max_issues: int = MAX_JIRA_ISSUES) -> bool:
    """Draw up to ``max_issues`` Jira issues as issue cards. Returns False without matplotlib."""
    items = load_jira_issues(issues)
    if not items or not _matplotlib_ok():
        return False
    t = JIRA
    c = Canvas(t)
    c.rect(0, 0, WIDTH, 44, t["bar"])
    project = ((items[0]["fields"].get("project") or {}).get("key")) or "PROJECT"
    c.text(24, 28, f"Jira · {project} · {len(items)} issue(s)", "bold", 14, t["bar_text"])
    if mode_note:
        c.text(WIDTH - 24, 28, mode_note, "normal", 10.5, "#DEEBFF", ha="right")
    c.y = 58
    shown = items[:max_issues]
    for i, issue in enumerate(shown):
        if i:
            c.y += 8
            c.rect(0, c.y, WIDTH, 6, t["panel"])
            c.y += 18
        status = issue.get("status") or ("To Do" if issue.get("key") else "Not created yet (import file)")
        _issue_block(c, issue, project, base_url, status)
    if len(items) > len(shown):
        c.y += 6
        c.text(24, c.y + 12, f"+{len(items) - len(shown)} more issue(s) in the same payload", "italic", 11, t["muted"])
        c.y += 20
    c.y += 10
    c.rule(0, WIDTH, c.y, t["rule"])
    c.text(24, c.y + 18, "Preview rendered from the Jira REST fields — not a screenshot; Jira renders the wiki "
           "markup with its own theme.", "italic", 9.5, t["muted"])
    c.save(png_path, c.y + 30)
    return True


# --------------------------------------------------------------------------- Markdown
def data_uri(png_path: str) -> str:
    return "data:image/png;base64," + base64.b64encode(Path(png_path).read_bytes()).decode("ascii")


def section_markdown(previews: list[dict], heading: str = "## Notification previews") -> str:
    """Markdown section between markers. Each preview: {title, image (path or data URI) | None, caption, reason}.

    Headings and captions deliberately avoid priority tokens (P0..P3) so the section is never parsed as a
    prioritized finding by the notification step.
    """
    lines = [START, heading, "",
             "Approximate renderings of the notifications generated from this summary (not screenshots).", ""]
    for p in previews:
        lines += [f"### {p['title']}", ""]
        image = p.get("image")
        if image:
            src = image if str(image).startswith("data:") else data_uri(str(image))
            lines.append(f"![{p['title']}]({src})")
        else:
            lines.append(f"_Preview not available: {p.get('reason') or 'nothing to render'}._")
        if image and p.get("file"):
            lines += ["", f"[Open the image file]({p['file']}) (if your viewer hides embedded images)"]
        if p.get("caption"):
            lines += ["", p["caption"]]
        lines.append("")
    lines.append(END)
    return "\n".join(lines)


def strip_section(markdown: str) -> str:
    pattern = re.compile(re.escape(START) + r".*?" + re.escape(END) + r"\n?", re.S)
    return pattern.sub("", markdown or "").rstrip() + "\n"


def append_section(markdown: str, section: str) -> str:
    """Replace any previous preview section and append ``section`` at the very end (idempotent)."""
    body = strip_section(markdown)
    return body.rstrip() + "\n\n" + section.strip() + "\n" if section else body


# --------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--slack", help="slack-messages.json or a single Slack payload JSON")
    ap.add_argument("--jira", help="jira-issues.json (bulk body), a fields object or a list of {key, fields}")
    ap.add_argument("--out-dir", default=".", help="where slack-preview.png / jira-preview.png are written")
    ap.add_argument("--jira-base-url", default=None)
    ap.add_argument("--max-issues", type=int, default=MAX_JIRA_ISSUES)
    ap.add_argument("--markdown", help="write the preview Markdown section (embedded base64 images) here")
    ap.add_argument("--append-to", help="append/replace the preview section at the end of this Markdown file")
    args = ap.parse_args(argv)
    if not (args.slack or args.jira):
        ap.error("give --slack and/or --jira")
    out = Path(args.out_dir)
    previews = []
    if args.slack:
        png = out / "slack-preview.png"
        ok = render_slack_preview(args.slack, str(png))
        previews.append({"title": "Slack message", "image": str(png) if ok else None,
                         "reason": "matplotlib is not installed" if not _matplotlib_ok() else "empty payload"})
        print(f"slack: {'written ' + str(png) if ok else 'skipped'}")
    if args.jira:
        png = out / "jira-preview.png"
        ok = render_jira_preview(args.jira, str(png), base_url=args.jira_base_url, max_issues=args.max_issues)
        previews.append({"title": "Jira issues", "image": str(png) if ok else None,
                         "reason": "matplotlib is not installed" if not _matplotlib_ok() else "no issue"})
        print(f"jira: {'written ' + str(png) if ok else 'skipped'}")
    section = section_markdown(previews)
    if args.markdown:
        Path(args.markdown).write_text(section + "\n", encoding="utf-8")
        print(f"markdown: {args.markdown}")
    if args.append_to:
        target = Path(args.append_to)
        target.write_text(append_section(target.read_text(encoding="utf-8"), section), encoding="utf-8")
        print(f"appended to: {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
