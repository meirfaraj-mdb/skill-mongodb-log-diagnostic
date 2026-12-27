"""Cluster-summary findings table: P3 rows shown as a count, and a clear action on every P0-P2 row.

The cluster summary is read by people who must act on it. A long tail of P3 (low urgency) rows made it many
pages long and hid the P0-P2 items, so by default the P3 rows are removed from the ``## Prioritized
findings`` table and replaced by one count line (the node reports keep every P3 row). Index-health rows
(``redundant-index-*`` / ``unused-index-*``) are left to ``index_health``, which counts its own P3 items in
the same line (``set_index_count``), so re-running either step never counts a row twice.

Every P0-P2 row must say what to do: an empty or placeholder action ('-', 'TBD', 'See node report') or a
bare verb ('Review', 'Monitor', 'Investigate index') is replaced by a concrete default action for the type
of finding.
"""
from __future__ import annotations

import re

from .common import logger

MARK = "<!-- mldiag:p3-count -->"
_MARK_RE = re.compile(r"^<!-- mldiag:p3-count(?: findings=(\d+))?(?: index=(\d+))? -->$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_SECTION = re.compile(r"prioriti[sz]ed findings", re.I)
MODES = ("count", "rows")

# The whole action (lower case, punctuation stripped) is a placeholder.
_PLACEHOLDER = re.compile(
    r"^(?:|-+|—|n ?a|none|tbd|todo|to be defined|unknown|see (?:the )?(?:node )?reports?(?: for details)?|"
    r"see above|see evidence|as above)$")
# A bare verb, optionally with one object word ('Review', 'Monitor cache', 'Investigate index').
_VAGUE = re.compile(r"^(?:review|monitor|watch|investigate|check|evaluate|assess|analy[sz]e|look into|follow up|"
                    r"follow-up|track|consider|verify|confirm)(?: \w+)?$")

# (finding type, pattern, default action); first match wins, on Key + Finding, then on Evidence (default_action).
DEFAULT_ACTIONS = (
    ("cve", r"\bcve-\d{4}-\d+|vulnerab",
     "Upgrade the affected driver or server to the fixed version; confirm the version in use first."),
    ("in-memory-sort", r"in-memory sort|blocking sort|hassortstage|sort stage",
     "Create an index matching the filter then the sort keys; validate with explain(\"executionStats\")."),
    ("collscan", r"collscan|collection scan|unindexed|scan ratio|docs examined|poorly indexed",
     "Run explain(\"executionStats\") on this query hash; create the index it shows is missing."),
    ("hot-document", r"write conflict|hot document|contention",
     "Spread writes off the hot document (bucket or shard the counter); retest write conflicts."),
    ("duplicate-key", r"duplicate[- ]key|e11000",
     "Fix the application insert/upsert logic that retries with an existing key."),
    ("auth", r"authenticat|authoriz|unauthori[sz]ed|scram|x\.509",
     "Identify the client application and user; fix its credentials or role grants."),
    ("tls", r"\btls\b|\bssl\b|certificate",
     "Fix the client TLS settings or certificate; confirm the handshake errors stop."),
    ("replication", r"replication|repl lag|oplog|election|rollback|step ?down",
     "Find the cause of the lag or election (member load, network); fix it and recheck the oplog window."),
    ("connection", r"connection|pool|socket|network|timeout",
     "Cap driver pool sizes and fix connection churn in the client application; recheck connection counts."),
    ("resource", r"\bcpu\b|memory|cache|eviction|disk|iops|i/o|storage|steal|swap",
     "Fix the top queries of the episode (see the node report); resize only if usage stays high after."),
    ("version", r"version|driver|end of life|eol|upgrade",
     "Plan the upgrade to a supported version; test it on a staging cluster first."),
    ("slow-query", r"slow|latency|query",
     "Optimize the query shape (index, filter or projection); validate with explain(\"executionStats\")."),
)
_METRICS = re.compile(r"(?:query targeting|storage|cpu|read preference):[^;|]*(?:;|$)", re.I)
FALLBACK_ACTION = "Apply the fix given for this finding in its node report; confirm the evidence is gone the next day."


def mode(config: dict | None) -> str:
    """``CLUSTER_SUMMARY_P3``: ``count`` (default, one count line) or ``rows`` (every P3 row listed)."""
    value = str((config or {}).get("cluster_summary_p3") or "count").strip().lower()
    if value in ("list", "all", "table"):
        return "rows"
    if value not in MODES:
        logger.warning("Unknown cluster_summary_p3=%r; using 'count'", value)
        return "count"
    return value


def keep_p3_rows(config: dict | None) -> str | None:
    """Why P3 rows stay listed in the cluster summary (None: they are shown as a count)."""
    if mode(config) == "rows":
        return "CLUSTER_SUMMARY_P3=rows"
    from . import notifications
    try:
        s = notifications.settings(config or {})
    except Exception:  # noqa: BLE001 - the notify step reports configuration errors
        return None
    for channel in ("jira", "slack"):
        if s.get(f"{channel}_mode") != "off" and "P3" in (s.get(f"{channel}_priorities") or []):
            # Notifications read the findings from the summary table: P3 rows must stay there.
            return f"{channel.capitalize()} notifications include P3"
    return None


def _table(lines: list[str]) -> tuple[int, int, int] | None:
    """(header, first row, end) of the first table of the Prioritized findings section."""
    from .notifications import _TABLE_SEP
    head = next((i for i, ln in enumerate(lines) if (h := _HEADING.match(ln)) and _SECTION.search(h.group(2))), None)
    if head is None:
        return None
    level = len(_HEADING.match(lines[head]).group(1))
    for j in range(head + 1, len(lines) - 1):
        h = _HEADING.match(lines[j])
        if h and len(h.group(1)) <= level:
            return None
        if "|" in lines[j] and _TABLE_SEP.match(lines[j + 1]):
            end = j + 2
            while end < len(lines) and "|" in lines[end] and lines[end].strip():
                end += 1
            return j, j + 2, end
    return None


def _priority(cells: list[str], pcol: int) -> int | None:
    from .notifications import _P
    found = [int(p) for p in _P.findall(cells[pcol])] if pcol < len(cells) else []
    return min(found) if found else None


def _index_row(cells: list[str], cols: dict) -> bool:
    from .notifications import INDEX_KEY_PREFIXES
    text = " ".join(cells).lower()
    key = cells[cols["key"]].strip("` ").lower() if "key" in cols and cols["key"] < len(cells) else ""
    return key.startswith(INDEX_KEY_PREFIXES) or any(f"`{p}" in text for p in INDEX_KEY_PREFIXES)


def _read_mark(lines: list[str]) -> tuple[int, int, int | None]:
    """(findings, index, line of the mark) of an existing count line."""
    for i, ln in enumerate(lines):
        m = _MARK_RE.match(ln.strip())
        if m:
            return int(m.group(1) or 0), int(m.group(2) or 0), i
    return 0, 0, None


def count_line(findings: int, index: int = 0) -> str:
    total = findings + index
    noun = "finding" if total == 1 else "findings"
    where = "Each one is in the Prioritized findings table of its node report (see Related documents)"
    detail = ""
    if index:
        detail = f" ({findings:,} from the node reports, {index:,} index-health item{'' if index == 1 else 's'})"
        where += "; index-health items are in Index health (cluster-wide)"
    return (f"**P3 (low urgency): {total:,} {noun}{detail}, not listed here.** {where}. P3 means low urgency "
            "under the priority rules: review them during routine maintenance.")


def _write_mark(lines: list[str], at: int, findings: int, index: int) -> list[str]:
    """Replace (or insert at ``at``) the count line; no line when there is nothing to count."""
    _, _, old = _read_mark(lines)
    if old is not None:
        stop = old + 2 if old + 1 < len(lines) and lines[old + 1].startswith("**P3") else old + 1
        start = old - 1 if old > 0 and not lines[old - 1].strip() else old
        del lines[start:stop]
        if start < at:
            at = max(start, at - (stop - start))
    if not findings and not index:
        return lines
    tag = f"<!-- mldiag:p3-count findings={findings} index={index} -->"
    return lines[:at] + ["", tag, count_line(findings, index)] + lines[at:]


def collapse_p3(markdown: str) -> tuple[str, int]:
    """Replace the P3 rows of the Prioritized findings table by one count line (idempotent).

    Returns the new Markdown and the number of rows removed by this call.
    """
    from .notifications import _cells, _column_map
    lines = (markdown or "").splitlines()
    span = _table(lines)
    if span is None:
        return markdown, 0
    header, first, end = span
    cols = _column_map(_cells(lines[header]))
    pcol = cols.get("priority", 0)
    keep, removed = [], 0
    for ln in lines[first:end]:
        cells = _cells(ln)
        if _priority(cells, pcol) == 3 and not _index_row(cells, cols):
            removed += 1
            continue
        keep.append(ln)
    if not removed:
        return markdown, 0
    findings, index, _ = _read_mark(lines)
    lines = lines[:first] + keep + lines[end:]
    end = first + len(keep)
    if not keep:
        lines.insert(end, "| " + " | ".join(["-"] * len(_cells(lines[header]))) + " |")
        end += 1
    lines = _write_mark(lines, end, findings + removed, index)
    text = "\n".join(lines)
    return (text + "\n" if markdown.endswith("\n") else text), removed


def hidden_count(markdown: str) -> int:
    """Number of P3 findings shown only as a count (0 without a count line)."""
    findings, index, at = _read_mark((markdown or "").splitlines())
    return findings + index if at is not None else 0


def collapsed(markdown: str) -> bool:
    return _read_mark((markdown or "").splitlines())[2] is not None


def set_index_count(markdown: str, index: int) -> str:
    """Set the number of P3 index-health items in an existing count line (index_health, idempotent)."""
    lines = (markdown or "").splitlines()
    findings, _, at = _read_mark(lines)
    if at is None:
        return markdown
    text = "\n".join(_write_mark(lines, at, findings, index))
    return text + "\n" if markdown.endswith("\n") else text


def _vague(action: str) -> bool:
    from .notifications import _plain
    text = re.sub(r"[*_`.;:!]+", "", _plain(action)).strip().lower()
    return bool(_PLACEHOLDER.match(text) or _VAGUE.match(text))


def default_action(title: str, evidence: str = "") -> tuple[str, str]:
    """(type, action) from the Key and Finding, else from the Evidence.

    Every slow-query row carries the Query targeting / Storage / CPU metrics in its Evidence: they are not
    the type of the finding, so they never choose the action."""
    evidence = _METRICS.sub(" ", evidence or "")
    for text in (title or "", evidence):
        for kind, pattern, action in DEFAULT_ACTIONS:
            if re.search(pattern, text.lower()):
                return kind, action
    return "other", FALLBACK_ACTION


def ensure_actions(markdown: str) -> tuple[str, list[dict]]:
    """Give every P0-P2 row of the Prioritized findings table a concrete Recommended action."""
    from .notifications import _cells, _column_map
    lines = (markdown or "").splitlines()
    span = _table(lines)
    if span is None:
        return markdown, []
    header, first, end = span
    head = _cells(lines[header])
    cols = _column_map(head)
    if "action" not in cols:
        return markdown, []
    pcol, acol = cols.get("priority", 0), cols["action"]
    fixes = []
    for i in range(first, end):
        cells = _cells(lines[i])
        prio = _priority(cells, pcol)
        if prio is None or prio > 2:
            continue
        cells += [""] * (len(head) - len(cells))
        if not _vague(cells[acol]):
            continue
        get = lambda f: cells[cols[f]] if f in cols and cols[f] < len(cells) else ""  # noqa: E731
        kind, action = default_action(f"{get('key')} {get('finding')}", get("evidence"))
        fixes.append({"line": i, "priority": f"P{prio}", "kind": kind, "was": cells[acol], "action": action})
        cells[acol] = action
        lines[i] = "| " + " | ".join(cells) + " |"
    if not fixes:
        return markdown, []
    text = "\n".join(lines)
    return (text + "\n" if markdown.endswith("\n") else text), fixes
