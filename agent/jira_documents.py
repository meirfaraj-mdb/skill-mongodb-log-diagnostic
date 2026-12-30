"""Per-ticket document links and high-resource-usage cause analysis for the Jira issues.

``attach`` runs in ``notifications.run`` before the Jira step and adds to each Jira candidate:

* ``item["documents"]``: the documents the ticket links, never a directory. Each is the PDF when the PDF
  export has written (or will write in this run) it, else the Markdown file, and points at the section that
  matters for the finding (PDF named destination ``#nameddest=<anchor>``, Markdown ``#<anchor>``):

  - cluster summary -> ``Prioritized findings``;
  - each node report of the finding's nodes -> the query form of the finding's query hash in the APPENDIX
    (query findings), ``High resource usage investigation`` (CPU / memory / disk / cache findings), else the
    node's ``Prioritized findings``.

  Anchors are computed from the stored Markdown with the same algorithms as the renderers (GitHub-style for
  Markdown, ``report_pdf.slugify`` for the PDF named destinations), so numbered titles
  (``## 3. Prioritized findings``) and duplicate titles resolve to the real anchor.

* ``item["resource_analysis"]``: for a high resource usage finding, a Jira wiki section that lists every
  triggered episode of the affected nodes (``resource-investigation.json`` of each node report) with its
  probable cause, then the probable cause common to the episodes and the next step it calls for.

``description_sections`` renders both for ``notifications._jira_description``. No network; never raises
(a failure leaves the ticket with the generic links).
"""

from __future__ import annotations

import json
import re
import urllib.parse
from collections import Counter

from .common import Layout, browser_url, logger
from .resource_investigation import CACHE_KEYWORDS

RESOURCE_FILE = "resource-investigation.json"
MAX_NODE_DOCUMENTS = 6
MAX_EPISODE_ROWS = 20

_RESOURCE = re.compile(r"\b(?:cpu|memory|ram|disk|iops|queue depth|resource|swap|high load|saturat\w*)\b|" + CACHE_KEYWORDS, re.I)
_FINDINGS = re.compile(r"prioriti[sz]ed findings", re.I)
_RESOURCE_SECTION = re.compile(r"high resource usage investigation", re.I)
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


# --------------------------------------------------------------------------- anchors

def _md_slug(title: str, used: dict) -> str:
    from . import summary_links
    return summary_links.slugify(title, used)


def _pdf_slug(title: str, used: dict) -> str:
    """Named destination of a heading in the PDF (identical to report_pdf.slugify)."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", title)
    text = re.sub(r"[`*_~]", "", text).strip().lower()
    slug = re.sub(r"[^\w\- ]", "", text, flags=re.UNICODE).replace(" ", "-")
    count = used.get(slug, 0)
    used[slug] = count + 1
    return f"{slug}-{count}" if count else slug


def headings(markdown: str, pdf: bool) -> list[tuple[str, str]]:
    """``[(title, anchor)]`` in document order. For the PDF, the first H1 before any other heading is the
    title banner (no destination), as in ``report_pdf.markdown_to_pdf``."""
    out, used, fenced, seen = [], {}, False, False
    for line in (markdown or "").splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        m = None if fenced else _HEADING.match(line)
        if not m:
            continue
        title = m.group(2)
        if pdf and not seen and len(m.group(1)) == 1:
            seen = True
            continue
        seen = True
        out.append((title, (_pdf_slug if pdf else _md_slug)(title, used)))
    return out


def find_anchor(markdown: str, pattern, pdf: bool) -> str | None:
    rx = pattern if hasattr(pattern, "search") else re.compile(pattern, re.I)
    for title, anchor in headings(markdown, pdf):
        if rx.search(re.sub(r"[`*_]", "", title)):
            return anchor
    return None


def with_anchor(url: str, anchor: str | None, pdf: bool) -> str:
    if not anchor:
        return url
    frag = urllib.parse.quote(anchor, safe="-_.~")
    return f"{url}#nameddest={frag}" if pdf else f"{url}#{frag}"


# --------------------------------------------------------------------------- item classification

def is_resource_item(item: dict) -> bool:
    """CPU / memory / disk / cache finding (title or key; the Evidence column carries a CPU metric for every slow query)."""
    return bool(_RESOURCE.search(" ".join(str(item.get(k) or "") for k in ("finding", "key"))))


def item_hashes(item: dict) -> list[str]:
    raw = str(item.get("query_hash") or "")
    if not raw and str(item.get("identity", "")).startswith("query shape"):
        raw = item["identity"].split(" ", 2)[-1]
    return [h.strip().upper() for h in re.split(r"[,\s]+", raw) if re.fullmatch(r"[0-9A-Fa-f]{8}|[0-9A-Fa-f]{64}", h.strip())]


def _node_names(node: str) -> set[str]:
    base = {node, node.split(":")[0], node.split("_")[0], node.split(".")[0]}
    return {n.lower() for n in base if len(n) >= 4}


def item_nodes(item: dict, reports: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Node reports of the finding: its origin node report, else every report whose node it names."""
    origin = str(item.get("origin") or "")
    if origin.endswith("/report.md"):
        parts = origin.split("/")
        hit = [r for r in reports if r == (parts[0], parts[1])]
        if hit:
            return hit
    text = str(item.get("nodes") or "").lower()
    return [r for r in reports if any(name in text for name in _node_names(r[0]))]


# --------------------------------------------------------------------------- documents

class _Docs:
    def __init__(self, config, store, layout: Layout, log_date: str, used: list[str] | None):
        self.store, self.layout, self.log_date = store, layout, log_date
        self.day = layout.day(log_date)
        self.summary = used[0] if used and not used[0].endswith("report.md") else None
        manifest = _read_json(store, layout.cluster_report(log_date, "manifest.json")) or {}
        self.reports = [(r["node"], r["log_name"]) for r in manifest.get("reports") or []
                        if r.get("node") and r.get("log_name")]
        paths = ([f"cluster/reports/{self.summary}"] if self.summary else []) + \
            [f"{node}/reports/{log}/report.md" for node, log in self.reports]
        try:
            from . import report_pdf_export
            self.keys = report_pdf_export.link_keys(config, store, layout, log_date, paths)
        except Exception as exc:  # noqa: BLE001 - Markdown links instead
            logger.warning("Jira document links: PDF lookup failed error_type=%s", type(exc).__name__)
            self.keys = {}
        self._texts: dict[str, str] = {}

    def text(self, path: str) -> str:
        if path not in self._texts:
            key = f"{self.day}/{path}"
            try:
                self._texts[path] = self.store.get_text(key) if self.store.exists(key) else ""
            except Exception:  # noqa: BLE001
                self._texts[path] = ""
        return self._texts[path]

    def doc(self, path: str, label: str, patterns: list, section: str) -> dict:
        key = self.keys.get(path) or f"{self.day}/{path}"
        pdf = key.endswith(".pdf")
        anchor, found = None, ""
        for pattern, name in zip(patterns, section.split("|")):
            anchor = find_anchor(self.text(path), pattern, pdf)
            if anchor:
                found = name
                break
        url = with_anchor(browser_url(self.store.uri(key)), anchor, pdf)
        title = f"{label} - {found}" if found else label
        return {"label": f"{title} ({'PDF' if pdf else 'Markdown'})", "url": url, "pdf": pdf,
                "anchor": anchor, "path": path}

    def for_item(self, item: dict) -> tuple[list[dict], list[tuple[str, str]]]:
        resource, hashes = is_resource_item(item), item_hashes(item)
        out = []
        if self.summary:
            out.append(self.doc(f"cluster/reports/{self.summary}", "Cluster summary", [_FINDINGS],
                                "Prioritized findings"))
        nodes = item_nodes(item, self.reports)
        if resource and not nodes:
            nodes = [r for r in self.reports if _triggered(self.resource_analysis(*r))]
        if not nodes and not self.summary:
            nodes = list(self.reports)
        for node, log in nodes[:MAX_NODE_DOCUMENTS]:
            path = f"{node}/reports/{log}/report.md"
            if resource:
                patterns, section = [_RESOURCE_SECTION, _FINDINGS], "High resource usage investigation|Prioritized findings"
            elif hashes:
                shape = re.compile(r"(?:log query hash|queryshapehash)\W+" + re.escape(hashes[0]), re.I)
                patterns, section = [shape, _FINDINGS], f"query hash {hashes[0]}|Prioritized findings"
            else:
                patterns, section = [_FINDINGS], "Prioritized findings"
            out.append(self.doc(path, f"Node report {node} / {log}", patterns, section))
        return out, nodes

    def resource_analysis(self, node: str, log: str) -> dict | None:
        return _read_json(self.store, self.layout.report(self.log_date, node, log, RESOURCE_FILE))


def _read_json(store, key):
    try:
        return json.loads(store.get_text(key)) if store.exists(key) else None
    except Exception:  # noqa: BLE001
        return None


def _triggered(analysis) -> bool:
    return bool(isinstance(analysis, dict) and analysis.get("triggered"))


# --------------------------------------------------------------------------- resource episodes

_CACHE_RESOURCE = {"fill": "Cache fill", "dirty": "Cache dirty", "updates": "Cache updates"}
_CACHE_WRITES = ("Cache dirty", "Cache updates")  # only writes fill these: a slow read is a victim, not the cause
_WRITE_METRIC = re.compile(r"INSERT|UPDATE|DELETE", re.I)


def episodes(analysis: dict) -> list[tuple[str, dict]]:
    """Triggered episodes ``[(resource, episode)]``; overlapping CPU peak/sustained windows count once."""
    raw: list[tuple[str, dict]] = []
    cpu = analysis.get("cpu") or {}
    for key, value in cpu.items():
        if isinstance(value, list) and key.startswith(("peak_episodes", "sustained_episodes")):
            raw += [("CPU", ep) for ep in value if isinstance(ep, dict)]
    mem = analysis.get("memory") or {}
    for key, value in mem.items():
        if isinstance(value, list) and key.startswith("episodes_over"):
            raw += [("Memory", ep) for ep in value if isinstance(ep, dict)]
    for part in (analysis.get("disk") or {}).get("partitions") or []:
        raw += [(f"Disk {part.get('partition') or ''}".strip(), ep) for ep in part.get("episodes") or []
                if isinstance(ep, dict)]
    for name, limit in ((analysis.get("cache") or {}).get("limits") or {}).items():
        raw += [(_CACHE_RESOURCE[name], ep) for ep in limit.get("episodes") or [] if isinstance(ep, dict)]
    kept: list[tuple[str, dict]] = []
    for res, ep in sorted(raw, key=lambda r: -(r[1].get("duration_minutes") or 0)):
        s, e = str(ep.get("start_utc") or ""), str(ep.get("end_utc") or "")
        if any(r == res and s < str(k.get("end_utc") or "") and str(k.get("start_utc") or "") < e for r, k in kept):
            continue
        kept.append((res, ep))
    return sorted(kept, key=lambda r: str(r[1].get("start_utc") or ""))


def _mono(text) -> str:
    text = re.sub(r"[{}|\[\]]", " ", str(text)).strip()
    return "{{" + text + "}}" if text else ""


def _num(value) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, (int, float)):
        return f"{value:,.0f}" if abs(value) >= 100 else f"{value:g}"
    return str(value)


def probable_cause(resource: str, ep: dict) -> dict:
    """``{"key", "kind", "cause", "evidence", "contributing"}`` of one episode (deterministic, correlation only)."""
    corr = ep.get("correlated") or {}
    slow = corr.get("slow_operations") or []
    work = ep.get("workload") or {}
    cont = ep.get("contention") or {}
    at = ep.get("at_peak") or {}
    contributing: list[str] = []
    writes = resource in _CACHE_WRITES
    if writes:
        slow = [s for s in slow if s.get("docs_written_total") or s.get("index_keys_written_total")]
        up = [r for r in work.get("increased") or [] if _WRITE_METRIC.search(str(r.get("metric")))]
        if work.get("increased"):
            work = {**work, "increased": up, "verdict": "volume_increase" if up else None}  # more reads only

    def query(s, kind, what):
        h = str(s.get("query_hash") or "?").upper()
        ev = (f"{_num(s.get('occurrences_in_window'))} op(s) in the window, total {_num(s.get('duration_ms_total'))} ms, "
              f"docs examined {_num(s.get('docs_examined_total'))}")
        if writes:
            ev += f", docs written {_num(s.get('docs_written_total') or 0)}"
        elif resource.startswith(("Disk", "Cache")) and s.get("storage_bytes_read_total"):
            ev += f", {s['storage_bytes_read_total'] / 1e6:,.0f} MB read from disk"
        return {"key": f"query:{h}", "kind": kind, "hash": h, "namespace": s.get("namespace"),
                "cause": f"{what} on {_mono(s.get('namespace'))} (query hash {_mono(h)}, {s.get('plan_summary') or 'plan n/a'})",
                "evidence": ev}

    conn_share = at.get("connection_memory_share_percent")
    if cont.get("verdict") == "hot_document_contention_likely":
        primary = {"key": "contention", "kind": "contention", "cause": "Write contention on a hot document "
                   "(write-conflict retries burn CPU)" if not writes else "Write contention on a hot document", "evidence": str(cont.get("reason") or "")}
    elif slow and writes:
        primary = query(slow[0], "write", "Write-heavy operation")
    elif slow and slow[0].get("collscan_group"):
        primary = query(slow[0], "query", "Unindexed scan (COLLSCAN)")
    elif resource == "Memory" and conn_share is not None and conn_share >= 10:
        primary = {"key": "connections", "kind": "connections",
                   "cause": f"Connection count: {_num(at.get('connections'))} connections ~ "
                            f"{_num(at.get('connection_memory_estimate_mb'))} MB outside the WiredTiger cache "
                            f"({conn_share:g}% of RAM)",
                   "evidence": f"{_num(at.get('cursors_open'))} open cursors, global lock queue "
                               f"{_num(at.get('global_lock_queue_total'))}"}
    elif work.get("verdict") == "volume_increase":
        rows = work.get("increased") or []
        detail = ", ".join(f"{str(r.get('metric', '')).replace('OPCOUNTER_', 'op ').lower()} x{r['ratio']:g}"
                           for r in rows[:3] if r.get("ratio"))
        primary = {"key": "traffic", "kind": "traffic", "cause": "Workload volume increase (more operations, not "
                   "more expensive ones)", "evidence": detail or "operation counters above the day median"}
    elif slow:
        primary = query(slow[0], "query", "Expensive query")
    elif corr.get("unsampled_active_groups") and not writes:
        g = corr["unsampled_active_groups"][0]
        primary = {"key": f"possible:{str(g.get('query_hash') or '?').upper()}", "kind": "possible",
                   "cause": f"Possibly {_mono(g.get('namespace'))} (query hash {_mono(str(g.get('query_hash') or '?').upper())}): "
                            "active around the window, no retained sample inside it",
                   "evidence": f"{_num(g.get('count'))} records in the group"}
    elif writes:
        primary = {"key": "unknown", "kind": "unknown", "cause": "Not identified from the logs: no slow write in the "
                   "window", "evidence": "check bulk loads, TTL deletes, long transactions and index builds at that time"}
    else:
        primary = {"key": "unknown", "kind": "unknown", "cause": "Not identified from the logs: no slow operation or "
                   "error in the window", "evidence": "check scheduled jobs, backups, index builds and Atlas "
                   "maintenance at that time"}

    if work.get("verdict") == "no_volume_change" and primary["kind"] != "traffic":
        contributing.append("no traffic increase: higher per-operation cost or contention")
    elif work.get("verdict") == "volume_increase" and primary["kind"] != "traffic":
        contributing.append("traffic above the day median")
    if cont.get("verdict") == "hot_document_possible" and primary["kind"] != "contention":
        contributing.append("possible hot document")
    if len(slow) > 1:
        contributing.append(f"{len(slow) - 1} other slow query group(s) in the window")
    errors = corr.get("errors") or []
    if errors:
        contributing.append(f"{_num(errors[0].get('occurrences_in_window'))} x {_mono(str(errors[0].get('fingerprint'))[:60])}")
    primary["contributing"] = contributing
    return primary


_NEXT_STEP = {
    "query": "Fix query hash {hash} on {ns} first (index candidate in the node report), then validate with "
             "explain(\"executionStats\"); re-check the resource metrics on the next day.",
    "write": "Split the writes of query hash {hash} on {ns} into smaller batches or spread them over time, and check "
             "for long transactions; re-check the cache limits on the next day.",
    "contention": "Review the application write pattern on the hot document (counters, status flags) before adding "
                  "CPU or tuning individual queries.",
    "connections": "Reduce the client connection count (driver maxPoolSize, idle connection reuse) before adding RAM.",
    "traffic": "Confirm the traffic increase with the application owners; scale the tier only if the per-operation "
               "cost stays normal.",
    "possible": "Re-run the extraction with a larger occurrence cap to confirm the capped query group, then treat it "
                "as a query issue.",
    "unknown": "Correlate the episode windows with the Atlas activity feed (backups, maintenance, index builds) and "
               "the application's scheduled jobs.",
}


def resource_section(nodes: list[tuple[str, str]], analyses: dict) -> str:
    """Jira wiki section: one row per episode with its probable cause, then the common cause and next step."""
    rows, causes, missing = [], [], []
    for node, log in nodes:
        analysis = analyses.get((node, log))
        if not isinstance(analysis, dict):
            missing.append(node)
            continue
        for res, ep in episodes(analysis):
            c = probable_cause(res, ep)
            causes.append((node, c))
            unit = "" if res.startswith("Disk") else "%"
            window = (f"{str(ep.get('start_utc'))[:16].replace('T', ' ')} - {str(ep.get('end_utc'))[11:16]} "
                      f"({_num(ep.get('duration_minutes'))} min)")
            evidence = "; ".join(x for x in [c["evidence"], *c["contributing"]] if x)
            rows.append(f"|{node}|{res}|{window}|{_num(ep.get('peak'))}{unit}|{c['cause']}|{evidence}|")
    out = ["", "", "h3. High resource usage: probable cause of each episode"]
    if not rows:
        out.append("No triggered CPU / memory / disk / cache episode in the per-node analysis"
                   + (f" (resource analysis missing for {', '.join(missing)}: metrics not collected)" if missing else "")
                   + ". See the node reports for the evidence behind this finding.")
        return "\n".join(out)
    tally = Counter(c["key"] for _, c in causes if c["kind"] != "unknown")
    total = len(causes)
    if tally:
        key, count = tally.most_common(1)[0]
        top = next(c for _, c in causes if c["key"] == key)
        on_nodes = sorted({n for n, c in causes if c["key"] == key})
        if count > 1 or total == 1:
            out.append(f"*Probable common cause:* {top['cause']} - correlates with {count} of {total} episode(s) "
                       f"on {', '.join(on_nodes)}.")
        else:
            out.append(f"*No single common cause:* the {total} episodes have different probable causes (table below); "
                       f"the first to address is {top['cause']}.")
        out.append("*Next step:* " + _NEXT_STEP[top["kind"]].format(hash=_mono(top.get("hash", "")),
                                                                    ns=_mono(top.get("namespace", ""))))
    else:
        out.append(f"*Probable common cause:* not identified - none of the {total} episode(s) has correlated log "
                   "activity.")
        out.append("*Next step:* " + _NEXT_STEP["unknown"])
    others = [k for k, _ in tally.most_common()[1:3]]
    if others:
        out.append("*Other causes seen:* " + "; ".join(
            f"{next(c['cause'] for _, c in causes if c['key'] == k)} ({tally[k]} episode(s))" for k in others))
    out += ["", "||Node||Resource||Window (UTC)||Peak||Probable cause||Supporting evidence||"]
    out += rows[:MAX_EPISODE_ROWS]
    if len(rows) > MAX_EPISODE_ROWS:
        out.append(f"_+{len(rows) - MAX_EPISODE_ROWS} more episode(s) in the node reports._")
    if missing:
        out.append(f"_Resource analysis missing for {', '.join(missing)} (metrics not collected)._")
    out.append("_Causes are correlations with the log activity in the same window, not confirmed root causes._")
    return "\n".join(out)


# --------------------------------------------------------------------------- entry points

def attach(config: dict, store, layout: Layout, log_date: str, items: list[dict], used: list[str] | None) -> None:
    """Fill ``documents`` (and ``resource_analysis`` for resource findings) on each item. Never raises."""
    if not items:
        return
    try:
        docs = _Docs(config, store, layout, log_date, used)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Jira document links unavailable error_type=%s", type(exc).__name__)
        return
    for item in items:
        try:
            item["documents"], nodes = docs.for_item(item)
            if is_resource_item(item):
                analyses = {r: docs.resource_analysis(*r) for r in nodes}
                item["resource_analysis"] = resource_section(nodes, analyses)
        except Exception as exc:  # noqa: BLE001 - this ticket keeps the generic links
            logger.warning("Jira documents skipped fingerprint=%s error_type=%s", item.get("fingerprint"),
                           type(exc).__name__)


def description_sections(item: dict, links: dict, ref) -> str:
    """Resource analysis (when any) and the ``Reports`` list: the item's documents, then the other day files
    of ``links`` (trend alerts); never a directory. ``ref(label, url)`` renders one Jira link."""
    text = item.get("resource_analysis") or ""
    entries = [(d["label"], d["url"]) for d in item.get("documents") or []]
    skip = {"cluster reports"} | ({"cluster summary"} if entries else set())
    entries += [(k, v) for k, v in (links or {}).items() if v and k not in skip and not str(v).endswith("/")]
    if entries:
        text += "\n\nh3. Reports (links open the relevant section)\n" + "\n".join(f"* {ref(k, v)}" for k, v in entries)
    return text
