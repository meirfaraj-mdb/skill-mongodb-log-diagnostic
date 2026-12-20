"""Links from the cluster summary to the node reports and to the other generated documents.

* Inline: the model cites node report sections with ``[R<n>]`` tokens (ids from the
  ``node_report_sections`` document). They become small numbered links (``[¹](../../<node>/reports/<log>/
  report.md#<section> "<node> › <section>")``). A prioritized finding the model did not cite gets a link to
  the node report section that names the same query hash, error or namespace.
* End section ``## Related documents``: node reports, detail references, tickets and notification files,
  all relative to ``<prefix>/<day>/cluster/reports/`` (Jira tickets are absolute URLs). It is rewritten
  between markers after the notification step, so it always lists the tickets of the day.
"""
from __future__ import annotations

import json
import re
import urllib.parse

from . import query_shapes
from .common import Layout, browser_links, logger

RELATED_START = "<!-- mldiag:related-documents -->"
RELATED_END = "<!-- /mldiag:related-documents -->"
SUMMARY_FILES = ("cluster-summary.md", "cluster-summary.from-node-reports.md")
MAX_SECTIONS_PER_REPORT = 40
MAX_LINKS_PER_FINDING = 3
_SUP = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_TOKEN = re.compile(r"\s?\[(R\d+(?:\s*,\s*R\d+)*)\]")
_REF_LINK = re.compile(r"\[([⁰¹²³⁴⁵⁶⁷⁸⁹]+)\]\(([^)\s]+)(?:\s+\"([^\"]*)\")?\)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")

INSTRUCTIONS = (
    "NODE REPORT LINKS: the `node_report_sections` document lists the sections of the node reports with ids "
    "R1, R2, ... After each finding (the Finding cell of a table row, a priority item or an executive-summary "
    "bullet) cite the 1-3 node report sections that hold its detailed analysis as tokens such as [R4] or "
    "[R4, R9]. Use only listed ids; the pipeline turns them into small numbered links. Because the detail "
    "is one click away, do not repeat the node reports' explanations: state the issue and the proposed "
    "action briefly."
)


def enabled(config: dict) -> bool:
    """``CLUSTER_SUMMARY_LINKS``: the small numbered links to the node reports in the summary text.

    The ``Related documents`` end section of the cluster summaries does not depend on it (always written)."""
    value = config.get("cluster_summary_links", True)
    return value if isinstance(value, bool) else str(value).strip().lower() not in {"0", "false", "no", "off"}


def slugify(title: str, used: dict[str, int] | None = None) -> str:
    """GitHub-style heading anchor (lower case, punctuation dropped, spaces -> '-', duplicates -N)."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", title)
    text = re.sub(r"<[^>]+>", "", text).replace("`", "").replace("*", "").strip().lower()
    slug = re.sub(r"[^\w\- ]", "", text, flags=re.UNICODE).replace(" ", "-")
    if used is not None:
        count = used.get(slug, 0)
        used[slug] = count + 1
        if count:
            slug = f"{slug}-{count}"
    return slug


def _segment(value: str) -> str:
    return urllib.parse.quote(str(value), safe="-._~")


def node_report_path(node: str, log_name: str) -> str:
    """Path of a node report relative to ``<prefix>/<day>/cluster/reports/``."""
    return f"../../{_segment(node)}/reports/{_segment(log_name)}/report.md"


def _plain_title(title: str, limit: int = 90) -> str:
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", title)
    text = re.sub(r"[`*_\"()\[\]<>]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def headings(markdown: str) -> list[dict]:
    """Headings with their anchor and own body text (until the next heading), code fences skipped."""
    out, used, fenced, current = [], {}, False, None
    for line in (markdown or "").splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        h = None if fenced else _HEADING.match(line)
        if h:
            current = {"level": len(h.group(1)), "title": h.group(2), "slug": slugify(h.group(2), used), "body": []}
            out.append(current)
        elif current is not None:
            current["body"].append(line)
    for item in out:
        item["body"] = "\n".join(item["body"])
    return out


class SectionIndex:
    """Sections of the node reports (levels 2-4), addressable by ``R<n>`` ids."""

    def __init__(self, results):
        self.sections: list[dict] = []
        self.reports: list[dict] = []
        for r in results or []:
            node, log = r.get("node"), r.get("log_name")
            if not node or not log:
                continue
            path = node_report_path(node, log)
            self.reports.append({"node": node, "log_name": log, "path": path})
            kept = [h for h in headings(r.get("report_md") or "") if 2 <= h["level"] <= 4]
            for h in kept[:MAX_SECTIONS_PER_REPORT]:
                self.sections.append({"id": f"R{len(self.sections) + 1}", "node": node, "log_name": log,
                                      "level": h["level"], "title": _plain_title(h["title"]),
                                      "target": f"{path}#{h['slug']}", "body": h["body"].lower(),
                                      "title_lower": h["title"].lower()})
        self.by_id = {s["id"]: s for s in self.sections}

    def prompt_doc(self) -> str:
        lines = [f"{s['id']} | {s['node']}/{s['log_name']} | {'#' * s['level']} {s['title']}" for s in self.sections]
        return "\n".join(lines)


class _Numbers:
    def __init__(self):
        self.by_target: dict[str, int] = {}

    def link(self, section: dict) -> str:
        n = self.by_target.setdefault(section["target"], len(self.by_target) + 1)
        title = f"{section['node']} › {section['title']}"
        return f"[{str(n).translate(_SUP)}]({section['target']} \"{title}\")"


def _anchors(text: str) -> list[str]:
    from . import notifications as n
    found = set(n._hashes(text))
    found |= {c.lower() for c in n._ERROR.findall(text)}
    found |= {t.lower() for t in n._TICKED.findall(text) if n._NAMESPACE.match(t)}
    return sorted(found)


def _best_sections(index: SectionIndex, text: str) -> list[dict]:
    anchors = _anchors(text)
    if not anchors:
        return []
    best: dict[str, tuple[int, dict]] = {}
    for s in index.sections:
        score = sum(3 for a in anchors if a in s["title_lower"]) + sum(1 for a in anchors if a in s["body"])
        if not score:
            continue
        score += s["level"]  # deeper = more specific
        if "appendix" in s["title_lower"] or "executive summary" in s["title_lower"]:
            score -= 3
        key = f"{s['node']}/{s['log_name']}"
        if key not in best or score > best[key][0]:
            best[key] = (score, s)
    ranked = sorted(best.values(), key=lambda x: -x[0])
    return [s for _, s in ranked[:MAX_LINKS_PER_FINDING]]


def add_links(summary: str, index: SectionIndex | None) -> tuple[str, int]:
    """Turn ``[R<n>]`` tokens into numbered links and link uncited prioritized findings."""
    if not index or not index.sections:
        return _TOKEN.sub("", summary or ""), 0
    numbers = _Numbers()

    def token(m):
        links = [numbers.link(index.by_id[i]) for i in dict.fromkeys(re.findall(r"R\d+", m.group(1)))
                 if i in index.by_id]
        return (" " + " ".join(links[:MAX_LINKS_PER_FINDING])) if links else ""

    text = _TOKEN.sub(token, summary or "")
    from . import notifications as n
    lines = text.splitlines()
    for item in n.parse_findings(text, "cluster-summary"):
        start, end = item.get("lines") or (None, None)
        if start is None or any("](" in lines[i] and _REF_LINK.search(lines[i]) for i in range(start, end)):
            continue
        found = _best_sections(index, " ".join(item.get(k, "") for k in ("key", "finding", "evidence")))
        if not found:
            continue
        refs = " " + " ".join(numbers.link(s) for s in found)
        if "table" in item:
            header = n._cells(lines[item["table"][0]])
            col = n._column_map(header).get("finding")
            cells = n._cells(lines[start])
            if col is None or col >= len(cells):
                continue
            cells[col] = cells[col] + refs
            lines[start] = "| " + " | ".join(cells) + " |"
        else:
            lines[start] = lines[start].rstrip() + refs
    out = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    return out, len(numbers.by_target)


# --------------------------------------------------------------------------- end section
def _strip_related(markdown: str) -> str:
    pattern = re.compile(re.escape(RELATED_START) + r".*?" + re.escape(RELATED_END) + r"\n?", re.S)
    return pattern.sub("", markdown or "").rstrip() + "\n"


def render_related(body: str, reports: list[dict], notifications: dict | None, files: set[str]) -> str:
    lines = [RELATED_START, "## Related documents", "", "**Node reports**", ""]
    for r in reports:
        lines.append(f"- [{r['node']} · {r['log_name']}]({node_report_path(r['node'], r['log_name'])})")
    if not reports:
        lines.append("- No node report for this day.")
    refs = {}
    for num, target, title in _REF_LINK.findall(body):
        refs.setdefault(num, (target, title or target))
    if refs:
        lines += ["", "**Detail references** (numbers used above)", ""]
        for num, (target, title) in sorted(refs.items(), key=lambda x: int(x[0].translate(
                str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")))):
            lines.append(f"- {num} [{title}]({target})")
    lines += ["", "**Tickets**", ""]
    jira = (notifications or {}).get("jira") or {}
    tickets = []
    for state, entries in (("created", jira.get("created")), ("open", jira.get("existing")),
                           ("ignored", jira.get("ignored"))):
        for e in entries or []:
            if e.get("key"):
                label = f"[{e['key']}]({e['url']})" if e.get("url") else e["key"]
                finding = _plain_title(e.get("finding") or "", 90)
                tickets.append(f"- {label} — {state}" + (f" — {finding}" if finding else ""))
    lines += tickets
    if "jira-issues.json" in files:
        lines.append("- Jira import file (tickets not created yet): [jira-issues.json](jira-issues.json)")
    skipped = (notifications or {}).get("not_configured") or {}
    failed = (notifications or {}).get("status") == "failed"
    if not tickets and "jira-issues.json" not in files:
        if failed:
            lines.append("- Notification step failed, no Jira issue generated (see **Notifications**).")
        elif skipped.get("jira"):
            lines.append(f"- Jira skipped: {skipped['jira']}.")
        elif notifications and (notifications.get("jira") or {}).get("mode", notifications.get("jira_mode")) == "off":
            lines.append("- Jira notifications are turned off (`JIRA_MODE=off`).")
        else:
            lines.append("- No ticket for this day." if notifications else "- Jira notifications are not enabled.")
    lines += ["", "**Notifications**", ""]
    notes = []
    if "notifications.json" in files:
        status = (notifications or {}).get("status")
        notes.append("- [notifications.json](notifications.json)" + (f" — status {status}" if status else ""))
    if "slack-messages.json" in files:
        notes.append("- Slack import file: [slack-messages.json](slack-messages.json)")
    if "notification-previews.json" in files:
        notes.append("- Preview images: see **Notification previews** below "
                     "([notification-previews.json](notification-previews.json))")
    slack = (notifications or {}).get("slack") or {}
    slack_skip = slack.get("skipped") or {}
    if slack.get("sent") and slack.get("counts_only"):
        counts = slack.get("counts") or {}
        notes.append("- Slack message sent with the finding count of each priority only (no "
                     + "/".join(slack.get("priorities") or ["P1"]) + " finding): "
                     + ", ".join(f"{p} {c}" for p, c in counts.items()) + ".")
    elif slack.get("sent"):
        notes.append(f"- Slack message sent for {len(slack.get('items') or [])} finding(s).")
    if slack_skip.get("reason") in ("already_sent", "counts_message_already_sent", "send_failed", "error"):
        notes.append("- Slack not sent: " + _plain_title(str(slack_skip.get("message") or ""), 400))
    elif slack.get("sent") and slack.get("suppressed"):
        notes.append(f"- {len(slack['suppressed'])} Slack finding(s) not repeated (already sent; see "
                     "notifications.json → slack.suppressed).")
    if failed:
        notes.append("- Notification step failed: " + _plain_title(str(notifications.get("error") or "unknown error"), 200))
    if skipped.get("slack"):
        notes.append(f"- Slack skipped: {skipped['slack']}.")
    if not notes and notifications:
        notes.append("- No Slack item for this day." if notifications.get("slack_mode") != "off"
                     else "- Slack notifications are turned off (`SLACK_MODE=off`).")
    lines += notes or ["- Notifications are not enabled."]
    lines.append(RELATED_END)
    return "\n".join(lines)


def update_related_documents(store, layout: Layout, log_date: str, notifications: dict | None = None) -> list[str]:
    """(Re)write the ``Related documents`` end section of the cluster summaries of the day (idempotent)."""
    manifest_key = layout.cluster_report(log_date, "manifest.json")
    try:
        manifest = json.loads(store.get_text(manifest_key)) if store.exists(manifest_key) else {}
    except (TypeError, ValueError):
        manifest = {}
    reports = [{"node": r["node"], "log_name": r["log_name"]} for r in manifest.get("reports") or []
               if r.get("node") and r.get("log_name")]
    files = {name for name in ("notifications.json", "jira-issues.json", "slack-messages.json",
                               "notification-previews.json")
             if store.exists(layout.cluster_report(log_date, name))}
    if notifications is None and "notifications.json" in files:
        try:
            notifications = json.loads(store.get_text(layout.cluster_report(log_date, "notifications.json")))
        except (TypeError, ValueError):
            notifications = None
    from . import notification_previews
    try:
        previews = notification_previews.section(store, layout, log_date)
    except Exception as exc:  # missing skill/renderer must not drop the related documents
        logger.warning("Notification previews unavailable error_type=%s", type(exc).__name__)
        previews = ""
    updated = []
    for name in SUMMARY_FILES:
        key = layout.cluster_report(log_date, name)
        if not store.exists(key):
            continue
        text = store.get_text(key)
        body = _strip_related(notification_previews.strip(text))
        new = body.rstrip() + "\n\n" + render_related(body, reports, notifications, files) + "\n"
        if previews:  # the notification previews follow Related documents
            new = new.rstrip() + "\n\n" + previews.strip() + "\n"
        new = query_shapes.move_last(new)  # the query-shape appendix is always the last section
        new = browser_links(new)  # e.g. a ledger gs:// URI quoted in a "Slack not sent" note
        if new != text:
            store.put_text(key, new, "text/markdown; charset=utf-8")
            updated.append(name)
    if updated:
        logger.info("Related documents section written to %s", ", ".join(updated))
    return updated
