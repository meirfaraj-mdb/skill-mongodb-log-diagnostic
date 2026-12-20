"""Query shapes of the findings: the redacted query forms of the node reports, reused by the cluster summary
and the Jira issues.

The node reports already resolve each cited hash to a literal-free form in APPENDIX 3
(``report_shape_mapping.append_reported_shapes``: every value replaced by ``?``, command options on one
**Options** line). This module never builds a form itself: it only copies those blocks.

* ``collect(reports)`` parses APPENDIX 3 of each node report -> ``{HASH: entry}`` (nodes merged);
* ``apply(summary_md, shapes)`` (re)writes the ``## APPENDIX — Query shapes of the findings`` section of a
  cluster summary between markers, for the hashes the summary cites, in order of first citation; it is
  always the LAST section (after ``Related documents`` and ``Notification previews``: ``move_last`` puts it
  back there whenever an end section is rewritten);
* ``for_item(item, shapes)`` returns the shapes of one notification finding (Jira description).

A log ``query_hash`` (8 hex, or the 64-hex ``queryShapeHash`` MongoDB 8.0+ logs) and a Query Shape Insights
``queryShapeHash`` are different identifiers; both are kept under their own kind and never relabelled.
The section reuses the APPENDIX 3 heading format, so ``parse`` reads it back from a stored summary.
No I/O.
"""
from __future__ import annotations

import re

START = "<!-- mldiag:query-shapes -->"
END = "<!-- /mldiag:query-shapes -->"
HEADING = "## APPENDIX — Query shapes of the findings"
MAX_SHAPES = 25            # shapes listed in a cluster summary
MAX_SHAPE_CHARS = 4000     # rendered form per shape (longer: replaced by a notice)
MAX_ITEM_SHAPES = 3        # shapes per Jira issue

_HASH = re.compile(r"(?<![a-fA-F0-9])(?:[a-fA-F0-9]{64}|[a-fA-F0-9]{8})(?![a-fA-F0-9])")
_DATA_URI = re.compile(r"data:[a-z]+/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]+")
_LOG = re.compile(r"^####\s+Log query hash `([0-9A-Fa-f]{8}|[0-9A-Fa-f]{64})`(?:\s+—\s+`([^`]*)`)?\s*$")
_QSI = re.compile(r"^####\s+Query Shape Insights `queryShapeHash` `([0-9A-Fa-f]{64})`(.*)$")
_NODES = re.compile(r"^\*Nodes:\*\s*(.+)$")
_OPTIONS = re.compile(r"^\*\*Options:\*\*\s*(.+)$")
_SECTION = re.compile(re.escape(START) + r".*?" + re.escape(END) + r"\n?", re.S)


def _strip_section(markdown: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", _SECTION.sub("", markdown or ""))


def parse(markdown: str, node: str | None = None) -> dict[str, dict]:
    """``{HASH: {"kind", "hash", "namespace", "options", "form", "nodes", "scope"}}`` from the shape blocks
    (``#### Log query hash ...`` / ``#### Query Shape Insights `queryShapeHash` ...``) of a Markdown text."""
    out: dict[str, dict] = {}
    lines = (markdown or "").splitlines()
    i = 0
    while i < len(lines):
        log, qsi = _LOG.match(lines[i]), _QSI.match(lines[i])
        if not (log or qsi):
            i += 1
            continue
        h = (log or qsi).group(1).upper()
        entry = {"kind": "log" if log else "qsi", "hash": h,
                 "namespace": (log.group(2) or "").strip() if log else "", "options": None, "form": None,
                 "nodes": [node] if node else [],
                 "scope": "cluster" if qsi and "cluster-wide" in qsi.group(2) else ""}
        i += 1
        while i < len(lines) and not lines[i].startswith("#"):
            line = lines[i].strip()
            if m := _NODES.match(line):
                entry["nodes"] = [x.strip() for x in m.group(1).split(",") if x.strip()]
            elif m := _OPTIONS.match(line):
                entry["options"] = m.group(1).strip()
            elif line.startswith("```") and entry["form"] is None:
                body = []
                i += 1
                while i < len(lines) and not lines[i].strip().startswith("```"):
                    body.append(lines[i])
                    i += 1
                entry["form"] = "\n".join(body).strip() or None
            i += 1
        prev = out.get(h)
        if prev is None:
            out[h] = entry
        else:  # same hash twice in one text: keep the first form, merge the nodes
            prev["nodes"] += [n for n in entry["nodes"] if n not in prev["nodes"]]
            prev["form"] = prev["form"] or entry["form"]
    return out


def collect(reports) -> dict[str, dict]:
    """Shapes of every node report (``[{"node", "report_md"}]``); one entry per hash with all its nodes."""
    merged: dict[str, dict] = {}
    for report in reports or []:
        node, text = report.get("node"), report.get("report_md") or ""
        if "#### " not in text:
            continue
        for h, entry in parse(text, node).items():
            prev = merged.get(h)
            if prev is None:
                merged[h] = entry
                continue
            prev["nodes"] += [n for n in entry["nodes"] if n not in prev["nodes"]]
            if not prev["form"] and entry["form"]:
                prev.update({k: entry[k] for k in ("form", "options", "namespace")})
            elif entry["form"] and entry["form"] != prev["form"]:
                prev["variants"] = prev.get("variants", 0) + 1  # another node logged a different form
    return merged


def cited(markdown: str, shapes: dict[str, dict]) -> list[str]:
    """Hashes of ``shapes`` cited in ``markdown`` (outside the section and embedded images), first first.

    Only hashes found in a node report count, so an 8-digit number is never taken for a hash."""
    text = _DATA_URI.sub("", _strip_section(markdown))
    order: list[str] = []
    for m in _HASH.finditer(text):
        h = m.group(0).upper()
        if h in shapes and h not in order:
            order.append(h)
    return order


def _block(entry: dict) -> list[str]:
    if entry["kind"] == "log":
        ns = entry["namespace"].replace("`", "")[:120]
        lines = [f"#### Log query hash `{entry['hash']}`" + (f" — `{ns}`" if ns else ""), ""]
    else:
        scope = " (cluster-wide, not node-attributed)" if entry.get("scope") == "cluster" else ""
        lines = [f"#### Query Shape Insights `queryShapeHash` `{entry['hash']}`{scope}", ""]
    if entry["nodes"]:
        lines += [f"*Nodes:* {', '.join(entry['nodes'])}", ""]
    if entry.get("options"):
        lines += [f"**Options:** {entry['options']}", ""]
    form = entry.get("form")
    if form and len(form) <= MAX_SHAPE_CHARS:
        lines += ["```json", form, "```", ""]
    elif form:
        lines += ["Redacted form longer than the display limit: see APPENDIX 3 of the node report.", ""]
    else:
        lines += ["Redacted form unavailable in the node reports.", ""]
    if entry.get("variants"):
        lines += [f"_{entry['variants']} other node(s) logged a different form for this hash; "
                  "see APPENDIX 3 of each node report._", ""]
    return lines


def render(order: list[str], shapes: dict[str, dict]) -> str:
    lines = [START, HEADING, "",
             "Redacted query forms of the query hashes cited above, copied from APPENDIX 3 of the node reports "
             "(literal values replaced by `?`). Log `query_hash` and Query Shape Insights `queryShapeHash` are "
             "different identifiers. Validate any index candidate with `explain(\"executionStats\")` and "
             "representative parameters.", ""]
    for h in order[:MAX_SHAPES]:
        lines += _block(shapes[h])
    if len(order) > MAX_SHAPES:
        lines += [f"_{len(order) - MAX_SHAPES} more cited hashes: see APPENDIX 3 of the node reports._", ""]
    return "\n".join(lines).rstrip() + "\n" + END + "\n"


def apply(summary_md: str, shapes: dict[str, dict], exclude=None) -> tuple[str, int]:
    """(Re)write the section for the hashes the summary cites; ``(markdown, shapes listed)``. Idempotent.

    Always appended as the last section. ``exclude(entry) -> bool`` drops entries (e.g. internal namespaces)."""
    body = _strip_section(summary_md).rstrip() + "\n"
    usable = {h: e for h, e in (shapes or {}).items() if not (exclude and exclude(e))}
    order = cited(body, usable)
    if not order:
        return body, 0
    return body + "\n" + render(order, usable), min(len(order), MAX_SHAPES)


def move_last(markdown: str) -> str:
    """Put the existing section (if any) back at the end, e.g. after ``Related documents`` and
    ``Notification previews`` were (re)written behind it. Unchanged text when there is no section."""
    m = _SECTION.search(markdown or "")
    if not m:
        return markdown
    section = m.group(0).rstrip() + "\n"
    rest = _strip_section(markdown).rstrip() + "\n"
    return rest + "\n" + section


def for_item(item: dict, shapes: dict[str, dict]) -> list[dict]:
    """Shapes of the hashes cited in one finding (key, finding, evidence, identity), first first."""
    text = " ".join(str(item.get(k) or "") for k in ("query_hash", "key", "finding", "evidence", "identity"))
    return [shapes[h] for h in cited(text, shapes)][:MAX_ITEM_SHAPES]


def jira_markup(entries: list[dict]) -> str:
    """Jira wiki markup of the shapes of one issue (``{code:json}`` blocks); empty when none."""
    if not entries:
        return ""
    out = ["h3. Query shape"]
    for e in entries:
        label = "Log query hash" if e["kind"] == "log" else "Query Shape Insights queryShapeHash"
        head = [f"*{label}:* {{{{{e['hash']}}}}}"]
        if e.get("namespace"):
            head.append(f"*Namespace:* {{{{{e['namespace'].replace('}', '')}}}}}")
        if e.get("nodes"):
            head.append(f"*Nodes:* {', '.join(e['nodes'])}")
        out.append(" · ".join(head))
        if e.get("options"):
            out.append("*Options:* " + re.sub(r"`([^`]*)`", lambda m: "{{" + m.group(1) + "}}", e["options"]))
        form = e.get("form")
        if form and len(form) <= MAX_SHAPE_CHARS:
            out.append("{code:json}\n" + form + "\n{code}")
        else:
            out.append("_Redacted form unavailable or too long: see APPENDIX 3 of the node report._")
    out.append("_Literal values are replaced by ?. Validate with explain(\"executionStats\") and representative "
               "parameters._")
    return "\n".join(out)
