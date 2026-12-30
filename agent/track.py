"""Issues people already know about: ``in_progress`` (on the way) or ``ignored``.

People mark an issue with its Track ID (shown in the findings tables), in one of three ways:

* Jira (``JIRA_MODE=create``): ticket In Progress, or closed as Ignored;
* chat with the ADK agent: tool ``track_issue``;
* command line::

    python -m agent.track start  8A3F21BC --note "index planned"
    python -m agent.track ignore DuplicateKey
    python -m agent.track done   8A3F21BC
    python -m agent.track list

The marks live in one ``tracked-issues.json`` per cluster, beside the notification ledger; only this module
writes it. The reports are changed by plain code after the model has answered (no model call, no prompt
text): a tracked finding leaves the main findings and is listed in its own section. Its priority when it was
marked is kept, so a higher priority later is shown as *worsened*.

Track ID of a finding (``ids_of``): index key, else a fixed name (``high-cpu``...), else its query hash, else its
CVE, else the error name. A finding without any of them has no Track ID and always stays in the main list.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone

from . import notifications as n
from . import priority_rules
from .common import Layout, logger
from .resource_investigation import CACHE_KEYWORDS

IN_PROGRESS, IGNORED = "in_progress", "ignored"
ACTIONS = {"start": IN_PROGRESS, "ignore": IGNORED}
TITLES = {IN_PROGRESS: "Things that are already on the way", IGNORED: "Things already ignored"}
FILE = "tracked-issues.json"  # the marks (beside the ledger) and, per report, the tracked issues it contains
COLUMN = "Track ID"
NOTE_MARK = "<!-- mldiag:tracked-note -->"
EXPIRE_DAYS = 90   # a mark whose issue has not been seen for this long is removed (TRACK_EXPIRE_DAYS)
LOOKBACK_DAYS = 7  # an ID must be in a report of the last days to be marked
NOTE_CHARS = 200

_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_TITLE_RE = {status: re.compile(re.escape(title), re.I) for status, title in TITLES.items()}
_ACTION_SECTION = re.compile(r"executive summary|execution order|action plan|validation plan|next steps", re.I)
_LINK_TOKEN = re.compile(r"\s*\[R\d+(?:\s*,\s*R\d+)*\]")
_CVE = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.I)
_USAGE = re.compile(r"high|saturat|pressure|exhaust|usage|utili[sz]|peak|spike|\d{2,3}(?:\.\d+)? ?%", re.I)
# Findings of the priority rules that carry no identifier of their own: (Track ID, pattern, needs a usage word).
_FIXED = tuple((name, re.compile(pattern, re.I), usage) for name, pattern, usage in (
    ("high-cpu", r"\bCPU\b", True),
    ("high-memory", r"(?<!in-)\bmemory\b|\bRAM\b|\bswap\b|\bOOM\b", True),
    ("disk-pressure", r"\bdisk\b|\bIOPS\b|queue depth", True),
    ("write-contention", r"write[- ]contention|write[- ]conflicts?\b|\bWriteConflict|hot[- ]document", False),
    ("authentication-failures", r"authentication (?:failure|error)|AuthenticationFailed|fail\w* to authenticate", False),
    ("authorization-failures", r"authori[sz]ation (?:failure|error)|unauthori[sz]ed|not authori[sz]ed", False),
    ("DuplicateKey", r"duplicate[- ]?key|\bE11000\b", False),
))
_CACHE = re.compile(CACHE_KEYWORDS, re.I)
# "Cache pressure with disk reads" is about the cache; "High memory usage, WiredTiger cache 60%" is not.
_NOT_CACHE = re.compile("|".join(p.pattern for name, p, _ in _FIXED), re.I)


class TrackError(ValueError):
    """A request that cannot be applied; the message is meant for the user."""


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _rank(priority) -> int:
    return n.PRIORITIES.index(priority) if priority in n.PRIORITIES else len(n.PRIORITIES)


def _highest(*priorities):
    return min((p for p in priorities if p in n.PRIORITIES), key=_rank, default=None)


# --------------------------------------------------------------------------- identity
def _main_hashes(text: str, labelled_only: bool = False) -> list[str]:
    """Log query hashes (8 hex digits), else queryShapeHash values: both name the same query in one row."""
    found = [h.upper() for h in n._hashes(text, labelled_only)]
    return [h for h in found if len(h) == 8] or found


def ids_of(item: dict) -> list[str]:
    """Track ID(s) of a finding; several when one row is about several queries, errors or CVEs."""
    key = n._plain(item.get("key", "")).strip("` ")
    title = priority_rules._SLOW_METRIC_TEXT.sub(" ", _LINK_TOKEN.sub("", n._plain(item.get("finding", ""))))
    for text in (key, *re.findall(r"`([^`]+)`", title)):
        if text.lower().startswith(n.INDEX_KEY_PREFIXES):
            return [text]
    # A fixed name counts only when it is what the finding is about: "High CPU driven by a COLLSCAN" is,
    # "COLLSCAN causing high CPU" is a query finding.
    starts = [m.start() for m in (priority_rules._SLOW_QUERY_MARKER.search(title), n._HEX.search(title)) if m]
    if m := _CACHE.search(title):
        if m.start() < min([*starts, *(o.start() for o in [_NOT_CACHE.search(title)] if o)], default=len(title) + 1):
            return ["cache-pressure"]
    for name, pattern, needs_usage in _FIXED:
        m = pattern.search(title)
        if m and m.start() < min(starts, default=len(title) + 1) and (not needs_usage or _USAGE.search(title)):
            return [name]
    for text in (key, item.get("query_hash", ""), title):
        if hashes := _main_hashes(text):
            return hashes
    if priority_rules._SLOW_QUERY_MARKER.search(title) and (hashes := _main_hashes(item.get("evidence", ""), True)):
        return hashes
    for text in (key, title):
        if cves := sorted({c.upper() for c in _CVE.findall(text)}):
            return cves
        if codes := sorted({n._ERROR_ALIASES.get(c.lower(), c) for c in n._ERROR.findall(text)}):
            return codes
    return []


def _covering(ids: list[str], entries: dict[str, dict]) -> list[dict]:
    """The marks covering every ID, else nothing: a row about a second, unmarked query stays visible."""
    known = {k.lower(): e for k, e in entries.items()}
    found = [known.get(i.lower()) for i in ids]
    return found if found and all(found) else []


# --------------------------------------------------------------------------- storage
def _location(config: dict) -> tuple[Layout, str, str]:
    """(layout, key of the marks, key of the ledger)."""
    layout = Layout.from_config(config)
    ledger = n.ledger_key(layout, {"environment": n.environment_name(config),
                                   "cluster": str(config.get("cluster_name") or "MongoDB cluster")})
    return layout, ledger.rsplit("/", 1)[0] + "/" + FILE, ledger


def load(store, key: str) -> dict[str, dict]:
    """The marks; an unreadable file raises, so it is never overwritten by an empty list."""
    return dict(json.loads(store.get_text(key)).get("issues") or {}) if store.exists(key) else {}


def _save(store, key: str, entries: dict[str, dict]) -> None:
    store.put_text(key, json.dumps({"issues": entries}, indent=2, sort_keys=True), "application/json")


def _expire_days(config: dict) -> int:
    return max(1, n._int(config.get("track_expire_days"), EXPIRE_DAYS))


def _recent(entry: dict, days: int) -> bool:
    seen = max(str(entry.get(k) or "") for k in ("last_seen", "marked_at"))
    try:
        return (_today() - date.fromisoformat(seen[:10])).days <= days
    except ValueError:
        return True


def _prune(entries: dict[str, dict], days: int) -> dict[str, dict]:
    return {k: e for k, e in entries.items() if _recent(e, days)}


def _clean_note(text) -> str:
    """One plain line: a note is shown inside a Markdown report."""
    return re.sub(r"\s+", " ", re.sub(r"[<>|`\[\]]", " ", str(text or ""))).strip()[:NOTE_CHARS]


def sync(config: dict, store) -> dict[str, dict]:
    """The marks of the cluster, updated from the Jira tickets of the ledger. Never blocks a report."""
    try:
        _, key, _ = _location(config)
        entries = load(store, key)
        ledger, base_url = n.refresh_ticket_status(config, store)
        updated = _with_tickets(entries, (ledger or {}).get("jira") or {}, base_url, _expire_days(config)) \
            if ledger is not None else entries
        if updated != entries:
            _save(store, key, updated)
        return updated
    except Exception as exc:  # noqa: BLE001
        logger.warning("Tracked issues unavailable, reports show every finding error_type=%s", type(exc).__name__)
        return {}


def _with_tickets(entries: dict, book: dict, base_url: str, days: int) -> dict:
    """In Progress / Ignored tickets become marks; the marks of other tickets end. A mark made by hand wins."""
    out = {k: e for k, e in entries.items() if e.get("source") != "jira"}
    by_hand = {k.lower() for k in out}
    for ticket in book.values():
        if not ticket.get("key") or ticket.get("status") not in (IN_PROGRESS, IGNORED):
            continue
        identity = re.sub(r"^(?:query shape|error|index|issue) ", "", str(ticket.get("identity") or ""))
        for track_id in ids_of({"key": identity, "finding": ticket.get("finding", "")}):
            old = entries.get(track_id) or {}
            same = old.get("source") == "jira" and old.get("ticket") == ticket["key"]
            if track_id.lower() in by_hand or not (same or _recent(ticket, days)):
                continue
            entry = dict(old) if same else {
                "source": "jira", "ticket": ticket["key"], "finding": ticket.get("finding", ""),
                "priority": ticket.get("priority"), "marked_at": _today().isoformat(),
                "last_seen": ticket.get("last_seen")}
            out[track_id] = {**entry, "status": ticket["status"],
                             "url": f"{base_url}/browse/{ticket['key']}" if base_url else ""}
    return out


def record_seen(config: dict, store, log_date: str, items: list[dict]) -> None:
    """After the reports: last day each marked issue was seen, first priority of a ticket, old marks removed."""
    try:
        _, key, _ = _location(config)
        before = load(store, key)  # read again: somebody may have marked an issue during the run
        entries = {k: dict(e) for k, e in before.items()}
        for item in items:
            for track_id in item["ids"]:
                if entry := entries.get(track_id):
                    entry["last_seen"] = max(str(entry.get("last_seen") or ""), log_date)
                    entry["priority"] = entry.get("priority") or item.get("priority")
        entries = _prune(entries, _expire_days(config))
        if entries != before:
            _save(store, key, entries)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Tracked issues not updated error_type=%s", type(exc).__name__)


# --------------------------------------------------------------------------- reports
def worsened(item: dict) -> bool:
    return bool(item.get("baseline") and item.get("priority")) and _rank(item["priority"]) < _rank(item["baseline"])


def _item(row: dict, ids: list[str], marks: list[dict]) -> dict:
    first = next((m for m in marks if m.get("status") == IN_PROGRESS), marks[0])
    return {"ids": [i for i in ids], "status": first["status"], "priority": row.get("priority"),
            "baseline": _highest(*(m.get("priority") for m in marks)),
            "finding": _LINK_TOKEN.sub("", n._plain(row.get("finding", ""), 160)),
            "evidence": n._plain(row.get("evidence", ""), 300), "nodes": [row["nodes"]] if row.get("nodes") else [],
            "note": first.get("note", ""), "ticket": first.get("ticket", ""), "url": first.get("url", "")}


def merge(items: list[dict]) -> list[dict]:
    """One item per issue: the row with the highest priority, and every node."""
    out: dict[tuple, dict] = {}
    for item in items:
        key = tuple(i.lower() for i in item["ids"])
        old = out.get(key)
        nodes = list(dict.fromkeys([*(old or {}).get("nodes", []), *item.get("nodes", [])]))
        best = item if old is None or _rank(item.get("priority")) < _rank(old.get("priority")) else old
        out[key] = {**best, "nodes": nodes}
    return sorted(out.values(), key=lambda i: (not worsened(i), _rank(i.get("priority")), i["ids"]))


def _tables(lines: list[str]):
    """(header line, end, columns) of every findings table (Priority and Finding columns)."""
    i, fenced = 0, False
    while i < len(lines) - 1:
        if _FENCE.match(lines[i]):
            fenced = not fenced
        if fenced or "|" not in lines[i] or not n._TABLE_SEP.match(lines[i + 1]):
            i += 1
            continue
        end = i + 2
        while end < len(lines) and "|" in lines[end] and lines[end].strip():
            end += 1
        cols = n._column_map(n._cells(lines[i]))
        if "priority" in cols and "finding" in cols:
            yield i, end, cols
        i = end


def _row(line: str, cols: dict[str, int]) -> dict:
    cells = n._cells(line)
    row = {f: cells[c] if c < len(cells) else "" for f, c in cols.items()}
    m = n._P.search(row["priority"])
    return {**row, "priority": f"P{m.group(1)}" if m else None}


def _join(lines: list[str], like: str) -> str:
    return "\n".join(lines) + ("\n" if like.endswith("\n") else "")


def take_out(markdown: str, entries: dict[str, dict]) -> tuple[str, list[dict]]:
    """Remove the tracked findings from the findings tables, and the bullets/actions that are only about them."""
    if not entries:
        return markdown, []
    lines = markdown.splitlines()
    items, drop, empty = [], set(), {}
    in_tables: set[int] = set()
    for start, end, cols in _tables(lines):
        in_tables.update(range(start, end))
        for k in range(start + 2, end):
            row = _row(lines[k], cols)
            ids = ids_of(row)
            if row["priority"] and (marks := _covering(ids, entries)):
                items.append(_item(row, ids, marks))
                drop.add(k)
        if end > start + 2 and all(k in drop for k in range(start + 2, end)):
            empty[end - 1] = "| " + " | ".join(["-"] * len(n._cells(lines[start]))) + " |"
    fenced = action = skipping = False
    for k, line in enumerate(lines):
        if _FENCE.match(line):
            fenced = not fenced
        if fenced or k in in_tables:
            continue
        if h := _HEADING.match(line):
            action, skipping = bool(_ACTION_SECTION.search(h.group(2))), False
        elif action and (_LIST_ITEM.match(line) or line.lstrip().startswith("|")):
            text = line.replace("|", " ")
            skipping = bool(_covering(ids_of({"finding": text}), entries)) and \
                all(_covering([h], entries) for h in _main_hashes(text))
            if skipping:
                drop.add(k)
        elif skipping and line.strip() and line[:1].isspace():
            drop.add(k)  # continuation of a removed bullet
        else:
            skipping = False
    out = []
    for k, line in enumerate(lines):
        if k not in drop:
            out.append(line)
        if k in empty:
            out.append(empty[k])
    return _join(out, markdown), merge(items)


def add_column(markdown: str) -> str:
    """Last column ``Track ID`` in every findings table (idempotent)."""
    lines = markdown.splitlines()
    for start, end, cols in _tables(lines):
        header = n._cells(lines[start])
        if COLUMN in header:
            continue
        for k in range(start, end):
            cells = n._cells(lines[k])
            cells += [""] * (len(header) - len(cells))
            row = _row(lines[k], cols) if k > start + 1 else {}
            cells.append(COLUMN if k == start else "---" if k == start + 1 else
                         ", ".join(f"`{i}`" for i in ids_of(row)) if row["priority"] else "-")
            lines[k] = "| " + " | ".join(c or "-" if i == len(cells) - 1 else c for i, c in enumerate(cells)) + " |"
    return _join(lines, markdown)


def section(items: list[dict], status: str, nodes: bool = False) -> str:
    """Markdown section of the tracked issues with this status ('' without any)."""
    lines = []
    for item in items:
        if item["status"] != status:
            continue
        ids = ", ".join(f"`{i}`" for i in item["ids"])
        if worsened(item):
            text = f"- ⚠️ {ids}: {item['finding']}, **worsened {item['baseline']} → {item['priority']}**."
            if item.get("evidence") and not nodes:
                text += f" Evidence: {item['evidence'].rstrip('.')}."
        else:
            text = f"- {ids} ({item['priority']}): {item['finding']}."
        if nodes and item.get("nodes"):
            text += f" Nodes: {', '.join(item['nodes'])}."
        if item.get("ticket"):
            text += f" [{item['ticket']}]({item['url']})." if item.get("url") else f" {item['ticket']}."
        if item.get("note"):
            text += f" Note: {item['note']}"
        lines.append(text)
    return "\n".join([f"## {TITLES[status]}", "", *lines]) + "\n" if lines else ""


def worsened_note(items: list[dict]) -> str:
    """'1 item on the way and 1 ignored item have worsened (highest: P0). See the node reports.' or ''."""
    worse = [i for i in items if worsened(i)]
    if not worse:
        return ""
    counts = [(sum(i["status"] == IN_PROGRESS for i in worse), "{} item{} on the way"),
              (sum(i["status"] == IGNORED for i in worse), "{} ignored item{}")]
    who = " and ".join(text.format(c, "" if c == 1 else "s") for c, text in counts if c)
    return (f"⚠️ {who} {'has' if len(worse) == 1 else 'have'} worsened "
            f"(highest: {_highest(*(i['priority'] for i in worse))}). See the node reports.")


def without_sections(markdown: str, keep_lines: bool = False) -> str:
    """The report without the tracked-issue sections and note. ``keep_lines``: blank lines instead, so the
    line numbers of the other findings do not move."""
    out, level, fenced = [], 0, False
    for line in (markdown or "").splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        h = None if fenced else _HEADING.match(line)
        if h and (not level or len(h.group(1)) <= level):
            level = len(h.group(1)) if any(r.search(h.group(2)) for r in _TITLE_RE.values()) else 0
        if not level and not line.startswith(NOTE_MARK):
            out.append(line)
        elif keep_lines:
            out.append("")
    return _join(out, markdown or "")


def apply_node(markdown: str, entries: dict[str, dict], node: str = "") -> tuple[str, list[dict]]:
    """Node report: tracked findings in their sections (ordered later by report_order), and the Track ID column."""
    markdown, items = take_out(markdown, entries)
    for item in items:
        item["nodes"] = [node] if node else item["nodes"]
    markdown = add_column(markdown)
    for status in TITLES:
        if block := section(items, status):
            markdown = markdown.rstrip("\n") + "\n\n" + block
    return markdown, items


class Summary:
    """Tracked issues of a cluster summary: those of its node reports, then those the model still listed."""

    def __init__(self, entries: dict[str, dict], results: list[dict]):
        self.entries = entries
        self.items = merge([i for r in results for i in r.get("tracked") or []])

    def take_out(self, markdown: str, decisions: dict | None = None) -> str:
        markdown, found = take_out(markdown, self.entries)
        items = merge([*self.items, *found])
        summed = {str(d.get("query_hash")).upper(): d.get("priority")  # occurrences added up across the nodes
                  for d in (decisions or {}).get("slow_operations", []) if d.get("query_hash")}
        for item in items:
            item["priority"] = _highest(item["priority"], *(summed.get(i) for i in item["ids"]))
        self.items = merge(items)
        return markdown

    def add_section(self, markdown: str) -> str:
        """Section of the issues on the way after the findings; ignored issues only count in the small note."""
        markdown = add_column(markdown)
        note = worsened_note(self.items)
        block = section(self.items, IN_PROGRESS, nodes=True)
        if note:
            block += ("\n" if block else "") + f"{NOTE_MARK}<sub>{note}</sub>\n"
        if not block:
            return markdown
        lines = markdown.splitlines()
        heads = [(k, h.group(2)) for k, ln in enumerate(lines) if (h := _HEADING.match(ln)) and len(h.group(1)) <= 2]
        at = next((heads[p + 1][0] if p + 1 < len(heads) else len(lines) for p, (_, title) in enumerate(heads)
                   if re.search(r"prioriti[sz]ed findings", title, re.I)), len(lines))
        before, after = "\n".join(lines[:at]).rstrip(), "\n".join(lines[at:]).strip("\n")
        return before + "\n\n" + block + (f"\n{after}\n" if after else "")

    def without_known(self, alerts: dict | None) -> dict | None:
        """Trend alerts without the queries already tracked."""
        if not alerts or not self.entries:
            return alerts
        keep = lambda i: not (i.get("query_hash") and _covering([str(i["query_hash"])], self.entries))  # noqa: E731
        nodes = []
        for node in alerts.get("nodes", []):
            items = [i for i in node.get("items", []) if keep(i)]
            gone = len(node.get("items", [])) - len(items)
            nodes.append({**node, "items": items, "items_total": node.get("items_total", 0) - gone} if gone else node)
        return {**alerts, "nodes": nodes}


def save_items(store, key: str, items: list[dict]) -> None:
    """Tracked issues of one report, for the later stages (cluster summary, Slack)."""
    if items or store.exists(key):
        store.put_text(key, json.dumps({"items": items}, indent=2), "application/json")


def load_items(store, key: str) -> list[dict]:
    return list((n._read_json(store, key) or {}).get("items") or [])


# --------------------------------------------------------------------------- what people do
def _reported(store, layout: Layout, day: str) -> dict[str, dict] | None:
    """{track id (lower case): {id, priority, finding}} of the reports of one day; None without a report."""
    manifest = n._read_json(store, layout.cluster_report(day, "manifest.json"))
    if manifest is None:
        return None
    found: dict[str, dict] = {}

    def add(ids, priority, finding):
        for track_id in ids:
            old = found.get(track_id.lower())
            if old is None or _rank(priority) < _rank(old["priority"]):
                found[track_id.lower()] = {"id": track_id, "priority": priority, "finding": finding}
    reports = [(layout.report(day, r["node"], r["log_name"], "report.md"),
                layout.report(day, r["node"], r["log_name"], FILE))
               for r in manifest.get("reports") or [] if r.get("node") and r.get("log_name")]
    reports += [(layout.cluster_report(day, name), layout.cluster_report(day, FILE))
                for name in (n.SUMMARY_FILE, n.NODE_REPORTS_SUMMARY_FILE)]
    for report, tracked in reports:
        if not store.exists(report):
            continue
        for row in n.parse_findings(store.get_text(report), report):
            add(ids_of(row), row["priority"], _LINK_TOKEN.sub("", n._plain(row["finding"], 160)))
        for item in load_items(store, tracked):  # already marked: may be marked again, e.g. to accept a new priority
            add(item["ids"], item["priority"], item["finding"])
    return found


def _find(store, layout: Layout, wanted: list[str]) -> list[dict]:
    any_report = False
    for back in range(LOOKBACK_DAYS + 1):
        found = _reported(store, layout, (_today() - timedelta(days=back)).isoformat())
        any_report = any_report or found is not None
        if found and all(w.lower() in found for w in wanted):
            return [found[w.lower()] for w in wanted]
    if not any_report:
        raise TrackError(f"No report of the last {LOOKBACK_DAYS} days was found for this cluster. Check the cluster name.")
    raise TrackError(f"{', '.join(wanted)} is not in the reports of the last {LOOKBACK_DAYS} days. "
                     f"Copy the {COLUMN} shown in the findings table.")


def _cluster_config(config: dict, cluster: str | None) -> dict:
    from .handler import _all_clusters_mode, cluster_config
    selected = str(config.get("cluster_name") or "").strip()
    cluster = str(cluster or "").strip()
    if _all_clusters_mode(config):
        if not cluster:
            raise TrackError("This deployment covers several clusters: give the cluster name.")
        return cluster_config(config, cluster)
    if cluster and selected and cluster.lower() != selected.lower():
        raise TrackError(f"This deployment covers only the cluster {selected}.")
    return config


def track(action: str, issue_id: str | None = None, note: str | None = None, cluster: str | None = None,
          user: str | None = None, config: dict | None = None, store=None) -> dict:
    """``start`` / ``ignore`` / ``done`` an issue, or ``list`` the marks. Raises ``TrackError`` for the user."""
    if action not in (*ACTIONS, "done", "list"):
        raise TrackError("The action must be start, ignore, done or list.")
    if config is None:
        from .handler import _config
        config = _config()
    config = _cluster_config(config, cluster)
    if store is None:
        from .providers import get_store
        store = get_store(config)
    layout, key, _ = _location(config)
    try:
        entries = load(store, key)
    except (ValueError, AttributeError) as error:
        raise TrackError(f"The tracked issues cannot be read ({store.uri(key)}); nothing was changed.") from error
    receipt = {"action": action, "cluster": config.get("cluster_name") or ""}
    if action == "list":
        return {**receipt, "issues": [{"id": k, **e} for k, e in sorted(entries.items())]}
    wanted = [w.strip("`") for w in re.split(r"[,\s]+", str(issue_id or "").strip()) if w.strip("`")]
    if not wanted:
        raise TrackError(f"Give the {COLUMN} of the issue, as shown in the findings table.")
    known = {k.lower(): k for k in entries}
    if action == "done":
        if missing := [w for w in wanted if w.lower() not in known]:
            raise TrackError(f"{', '.join(missing)} is not tracked.")
        removed = [{"id": known[w.lower()], **entries.pop(known[w.lower()])} for w in dict.fromkeys(wanted)]
        tickets = sorted({e["ticket"] for e in removed if e.get("source") == "jira"})
        receipt.update(issues=removed, **({"warning": f"Update {', '.join(tickets)} in Jira too: while the ticket is "
                                                      "In Progress or Ignored, the next run tracks it again."}
                                          if tickets else {}))
    else:
        marked = []
        for found in _find(store, layout, wanted):
            old = entries.pop(known.get(found["id"].lower(), ""), {})
            entry = {"status": ACTIONS[action], "source": "manual", "priority": found["priority"],
                     "finding": found["finding"], "note": _clean_note(note) or old.get("note", ""),
                     "marked_at": _today().isoformat(), "marked_by": str(user or "")[:120],
                     "last_seen": old.get("last_seen"), "ticket": old.get("ticket", ""), "url": old.get("url", "")}
            entries[found["id"]] = {k: v for k, v in entry.items() if v}
            marked.append({"id": found["id"], **entries[found["id"]]})
        receipt["issues"] = marked
    _save(store, key, _prune(entries, _expire_days(config)))
    logger.info("Tracked issues action=%s cluster=%s ids=%s", action, receipt["cluster"],
                ",".join(i["id"] for i in receipt["issues"]))
    return {**receipt, "message": "Saved. It applies to the next report that is generated."}


CHAT_INSTRUCTION = (
    "\nTRACKED ISSUES: when the user says an issue is being worked on, should be ignored, is done, or asks what is "
    "tracked, call track_issue (action start, ignore, done or list) and run no stage. Pass the Track ID exactly as "
    "the user wrote it; ask for it when it is missing, and ask for the cluster name when the tool says it is needed. "
    "Ignore an issue only when the user asks for it. Then confirm in one line the ID, priority and finding "
    "returned by the tool, or report its error."
)


def track_for_chat(action: str, issue_id: str | None, note: str | None, cluster: str | None, tool_context) -> dict:
    """``track`` for the ADK agents: errors are returned for the model to explain, never raised."""
    user = getattr(tool_context, "user_id", None) or \
        getattr(getattr(tool_context, "_invocation_context", None), "user_id", None)
    try:
        return {"status": "completed", **track(action, issue_id, note, cluster, user=user)}
    except TrackError as error:
        return {"status": "failed", "error": str(error)}
    except Exception as error:  # noqa: BLE001
        logger.exception("track_issue failed action=%s", action)
        return {"status": "failed", "error": f"{type(error).__name__}: {str(error)[:300]}"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agent.track", description="Mark issues as on the way or ignored")
    commands = parser.add_subparsers(dest="action", required=True)
    for name, text in (("start", "somebody is working on it"), ("ignore", "accepted, only shown in node reports"),
                       ("done", "stop tracking it"), ("list", "show the tracked issues")):
        command = commands.add_parser(name, help=text)
        if name != "list":
            command.add_argument("issue_id", help=f"{COLUMN} of the findings table (several: comma-separated)")
        if name in ACTIONS:
            command.add_argument("--note", default="")
        command.add_argument("--cluster", default=None, help="needed when the deployment covers several clusters")
    args = parser.parse_args(argv)
    try:
        out = track(args.action, getattr(args, "issue_id", None), getattr(args, "note", None), args.cluster,
                    user=os.environ.get("USER") or os.environ.get("USERNAME"))
    except TrackError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    if not out["issues"]:
        print("No tracked issue.")
    for issue in out["issues"]:
        extra = " ".join(filter(None, (issue.get("ticket"), issue.get("note"))))
        label = "done" if args.action == "done" else issue["status"]
        print(f"{label:<12} {issue.get('priority') or '-':<3} {issue['id']}  {issue.get('finding', '')}"
              + (f"  ({extra})" if extra else ""))
    for text in (out.get("warning"), out.get("message")):
        if text:
            print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
