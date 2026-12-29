"""Fixed section order of a node report, applied after the model wrote it.

The model does not always follow the section order of ``references/node-report-structure.md``
(analysis-prompt.md still describes ``Recommended execution order`` before the CVE sections, the
concurrency instructions ask for the write-contention section "right after the executive summary", and
the pipeline appends deterministic sections such as ``Index analysis`` or ``Observability evidence and
coverage`` at the end). ``apply`` makes every node report use the same order:

 1. Executive summary
 2. Scope, inputs, data quality and historical comparison
 3. Prioritized findings          (with a ``Query hash`` column linked to the APPENDIX query forms)
   then "Things that are already on the way" and "Things already ignored" when there are any (agent/track.py)
 4. Confirmed error findings
 5. Query and latency analysis
 6. Causal assessment
 7. High resource usage investigation
 8. Write contention (hot document)   (only when the node logged >= 1,000 write conflicts)
 9. MongoDB server version and CVE review
10. Driver compatibility and CVE review
11. Recommended execution order
12. Validation plan
13. Limitations
14. APPENDIX                          (always last, unnumbered)

Rules:

* A level-2 section is matched to its slot by its title (numbers removed). Sections the pipeline or the
  model add under another title (``Historical comparison``, ``Index analysis``, ``Top 10 workload queries``,
  ``Observability evidence and coverage``...) join the slot they belong to and become level-3 subsections
  of that slot's main section when it exists. A section with an unknown title stays after the section it
  followed. The preamble (title and metadata before the first ``##``) stays first.
* Main sections are renumbered ``1.``, ``2.``, ... in their final order (missing sections leave no gap).
* ``strip_numbers`` removes the numbers again: ``finish_node_report`` calls it before its own section
  checks (``SECTION_RE`` / ``CONTENTION_SECTION_RE`` do not accept a number), ``apply`` renumbers last.
* Idempotent: ``apply(apply(x)) == apply(x)``. No I/O.
"""

from __future__ import annotations

import re

from . import notifications as _n
from . import summary_links

APPENDIX_SLOT = 14
CONTENTION_SLOT = 8
FINDINGS_SLOT = 3
DEFAULT_MIN_WRITE_CONFLICTS = 1000

# (slot, canonical title, main-section pattern)
SLOTS = (
    (1, "Executive summary", r"^executive summary\b"),
    (2, "Scope, inputs, data quality and historical comparison", r"^scope\b"),
    (3, "Prioritized findings", r"^prioriti[sz]ed findings\b"),
    (3.1, "Things that are already on the way", r"^things that are already on the way\b"),
    (3.2, "Things already ignored", r"^things already ignored\b"),
    (4, "Confirmed error findings", r"^confirmed error"),
    (5, "Query and latency analysis", r"^query and latency\b"),
    (6, "Causal assessment", r"^causal assessment\b"),
    (7, "High resource usage investigation", r"^high resource usage investigation\b"),
    (8, "Write contention (hot document)", r"^write contention\b"),
    (9, "MongoDB server version and CVE review", r"^mongodb server version\b"),
    (10, "Driver compatibility and CVE review", r"^driver compatibility\b"),
    (11, "Recommended execution order", r"^recommended execution order\b"),
    (12, "Validation plan", r"^validation plan\b"),
    (13, "Limitations", r"^(?:important\s+)?limitations?\b"),
    (14, "APPENDIX", r"^appendix\b"),
)
CANONICAL = {slot: title for slot, title, _ in SLOTS}
_MAIN = [(slot, re.compile(p, re.I)) for slot, _, p in SLOTS]

# Other titles -> slot (checked in this order, after the main patterns).
_AUX = [(slot, re.compile(p, re.I)) for slot, p in (
    (13, r"limitation|observability evidence|caveat|data gaps"),
    (12, r"validation"),
    (11, r"execution order|action plan|next steps|remediation plan"),
    (9, r"server version|server cve"),
    (10, r"driver|\bcve\b"),
    (8, r"write contention|hot document|write conflict"),
    (7, r"high resource|resource usage"),
    (6, r"causal|root cause|correlation"),
    (4, r"\berrors?\b"),
    (2, r"historical comparison|data quality|\binputs?\b|\bscope\b|baseline"),
    (5, r"quer(?:y|ies)|latency|slow|index|workload|collection storage|trends?\b|plan summary"),
)]

_FENCE = re.compile(r"^\s*(```|~~~)")
_H2 = re.compile(r"^##(?!#)[ \t]+(.*?)[ \t#]*$")
_HEADING_ANY = re.compile(r"^(#{1,6})([ \t]+.*)$")
_NUMBER = re.compile(r"^(?:\d+(?:\.\d+)*[.)]?|[IVX]+\.)\s+")
_CLEAN = re.compile(r"[*_`]")
# Appendix headings of report_shape_mapping (APPENDIX 3); the separator between hash and namespace is
# not matched literally, so a change of that character keeps working.
_SHAPE_HEADING = re.compile(r"^(?:Log query hash|Query Shape Insights `queryShapeHash`)\s+`([0-9A-Fa-f]{8}|[0-9A-Fa-f]{64})`")
_HASH = re.compile(r"(?<![0-9A-Za-z])([0-9A-Fa-f]{64}|[0-9A-Fa-f]{8})(?![0-9A-Za-z])")


# --------------------------------------------------------------------------- headings

def _plain_title(raw: str) -> str:
    """Title without Markdown emphasis, leading number and leading emoji/punctuation."""
    text = _NUMBER.sub("", _CLEAN.sub("", raw).strip())
    return re.sub(r"^[^\w(]+", "", _NUMBER.sub("", re.sub(r"^[^\w(]+", "", text))).strip()


def strip_numbers(markdown: str) -> str:
    """``## 7. High resource usage investigation`` -> ``## High resource usage investigation`` (level 2 only)."""
    out, fenced = [], False
    for line in (markdown or "").splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        m = None if fenced else _H2.match(line)
        if m:
            title = _NUMBER.sub("", m.group(1).strip())
            line = "## " + title
        out.append(line)
    text = "\n".join(out)
    return text + "\n" if (markdown or "").endswith("\n") else text


def classify(title: str) -> tuple[int | None, bool]:
    """``(slot, is_main)`` of a level-2 title; ``(None, False)`` when unknown."""
    plain = _plain_title(title)
    for slot, pattern in _MAIN:
        if pattern.search(plain):
            return slot, True
    for slot, pattern in _AUX:
        if pattern.search(plain):
            return slot, False
    return None, False


def _split(markdown: str) -> tuple[list[str], list[dict]]:
    """``(preamble lines, sections)``; a section is a level-2 heading and its lines (code fences respected)."""
    preamble: list[str] = []
    sections: list[dict] = []
    fenced = False
    for line in (markdown or "").splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        m = None if fenced else _H2.match(line)
        if m:
            sections.append({"title": m.group(1).strip(), "lines": []})
            continue
        (sections[-1]["lines"] if sections else preamble).append(line)
    return preamble, sections


def _demote(lines: list[str]) -> list[str]:
    """One heading level deeper (outside code fences); level 6 stays 6."""
    out, fenced = [], False
    for line in lines:
        if _FENCE.match(line):
            fenced = not fenced
        m = None if fenced else _HEADING_ANY.match(line)
        out.append(("#" * min(6, len(m.group(1)) + 1) + m.group(2)) if m else line)
    return out


# --------------------------------------------------------------------------- write contention

def write_conflicts_total(findings) -> float | None:
    """Write conflicts logged on the node for the day (``concurrency_findings.summarize``), None if unknown."""
    if not isinstance(findings, dict):
        return None
    totals = findings.get("totals") or {}
    value = totals.get("write_conflicts")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def keep_contention(findings, min_conflicts: float = DEFAULT_MIN_WRITE_CONFLICTS) -> bool:
    total = write_conflicts_total(findings)
    return total is not None and total >= min_conflicts


# --------------------------------------------------------------------------- query hash column

def shape_anchors(markdown: str) -> dict[str, str]:
    """``{HASH: slug}`` of the APPENDIX query-form headings (GitHub-style anchors, as summary_links)."""
    anchors: dict[str, str] = {}
    for h in summary_links.headings(markdown):
        m = _SHAPE_HEADING.match(h["title"].strip())
        if m:
            anchors.setdefault(m.group(1).upper(), h["slug"])
    return anchors


def _link_hashes(cell: str, anchors: dict[str, str]) -> str:
    if "](#" in cell:
        return cell  # already linked

    def repl(m):
        h = m.group(1).upper()
        if h not in anchors:
            return m.group(0)
        return f"[`{h}`](#{anchors[h]})"

    # `HASH` or a bare HASH; an 8-digit number is a count, never a hash.
    return re.sub(r"`?(?<![0-9A-Za-z])([0-9A-Fa-f]{64}|[0-9A-Fa-f]{8})(?![0-9A-Za-z])`?",
                  lambda m: m.group(0) if m.group(1).isdigit() else repl(m), cell)


def _row_hashes(cells: list[str], anchors: dict[str, str]) -> list[str]:
    """Hashes of one findings row: every APPENDIX hash it names, then labelled/backticked hex tokens."""
    text = " ".join(cells)
    found: list[str] = []
    for m in _HASH.finditer(text):
        h = m.group(1).upper()
        if h.isdigit() or h in found:
            continue
        ticked = f"`{m.group(1)}`" in text
        if h in anchors or (ticked and re.search(r"[A-Fa-f]", h) and re.search(r"\d", h)):
            found.append(h)
    return found[:3]


def _row(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def query_hash_column(section_lines: list[str], anchors: dict[str, str]) -> tuple[list[str], int]:
    """Give every Priority/Finding table of the section a ``Query hash`` column (after ``Finding``) whose
    hashes link to their APPENDIX query form. Returns ``(lines, rows changed)``."""
    lines = list(section_lines)
    changed, i = 0, 0
    while i + 1 < len(lines):
        if not ("|" in lines[i] and _n._TABLE_SEP.match(lines[i + 1])):
            i += 1
            continue
        header = _n._cells(lines[i])
        cols = _n._column_map(header)
        j = i + 2
        while j < len(lines) and "|" in lines[j] and lines[j].strip():
            j += 1
        if "priority" not in cols or "finding" not in cols:
            i = j
            continue
        col = cols.get("query_hash")
        if col is None:
            col = cols["finding"] + 1
            header.insert(col, "Query hash")
            sep = _n._cells(lines[i + 1])
            sep.insert(min(col, len(sep)), "---")
            lines[i], lines[i + 1] = _row(header), _row(sep)
            for k in range(i + 2, j):
                cells = _n._cells(lines[k])
                hashes = _row_hashes(cells, anchors)
                idx = min(col, len(cells))
                cells.insert(idx, _link_hashes(", ".join(f"`{h}`" for h in hashes) if hashes else "-", anchors))
                lines[k] = _row(cells)
                changed += 1
        else:
            for k in range(i + 2, j):
                cells = _n._cells(lines[k])
                if col >= len(cells):
                    continue
                cell = cells[col]
                if not cell.strip() or cell.strip() == "-":
                    hashes = _row_hashes(cells[:col] + cells[col + 1:], anchors)
                    cell = ", ".join(f"`{h}`" for h in hashes) if hashes else "-"
                linked = _link_hashes(cell, anchors)
                if linked != cells[col]:
                    cells[col] = linked
                    lines[k] = _row(cells)
                    changed += 1
        i = j
    return lines, changed


# --------------------------------------------------------------------------- main entry point

def reorder(markdown: str, keep_write_contention: bool = True) -> tuple[str, dict]:
    """Sections in the fixed order, renumbered; the write-contention section dropped when not kept."""
    preamble, sections = _split(strip_numbers(markdown))
    if not sections:
        return markdown, {"moved": False, "dropped": []}
    previous_slot = 2
    for s in sections:
        slot, main = classify(s["title"])
        s["main"], s["known"] = main, slot is not None
        s["slot"] = slot if slot is not None else previous_slot
        previous_slot = s["slot"]
    dropped = [s["title"] for s in sections if s["slot"] == CONTENTION_SLOT and not keep_write_contention]
    sections = [s for s in sections if not (s["slot"] == CONTENTION_SLOT and not keep_write_contention)]
    original = [id(s) for s in sections]
    # Stable sort: main section first inside its slot, then the other sections in their original order.
    ordered = sorted(sections, key=lambda s: (s["slot"], not s["main"]))
    mains = {s["slot"] for s in ordered if s["main"]}
    out = [line for line in preamble]
    while out and not out[-1].strip():
        out.pop()
    number = 0
    for s in ordered:
        body = list(s["lines"])
        while body and not body[0].strip():
            body.pop(0)
        while body and not body[-1].strip():
            body.pop()
        title = _NUMBER.sub("", s["title"])
        if s["slot"] == APPENDIX_SLOT:
            block = ["## " + title] if s["main"] else ["### " + title]
            if not s["main"] and APPENDIX_SLOT not in mains:
                block = ["## " + title]
        elif not s["main"] and s["known"] and s["slot"] in mains:
            block, body = ["### " + title], _demote(body)  # a subsection of its slot's main section
        else:
            number += 1
            block = [f"## {number}. {title}"]
        if out:
            out.append("")
        out += block + ([""] + body if body else [])
    text = "\n".join(out).rstrip() + "\n"
    return text, {"moved": [id(s) for s in ordered] != original, "dropped": dropped}


def apply(markdown: str, findings=None, config: dict | None = None) -> tuple[str, dict]:
    """Final node-report layout: fixed section order and numbering, write-contention section only when the
    node logged at least ``write_contention_section_min_conflicts`` (default 1,000) write conflicts, and a
    ``Query hash`` column in the prioritized findings linked to the APPENDIX query forms."""
    config = config or {}
    try:
        threshold = float(config.get("write_contention_section_min_conflicts", DEFAULT_MIN_WRITE_CONFLICTS))
    except (TypeError, ValueError):
        threshold = DEFAULT_MIN_WRITE_CONFLICTS
    text, info = reorder(markdown, keep_write_contention=keep_contention(findings, threshold))
    info["write_conflicts_total"] = write_conflicts_total(findings)
    anchors = shape_anchors(text)
    preamble, sections = _split(text)
    rebuilt, linked = None, 0
    for s in sections:
        slot, main = classify(s["title"])
        if slot == FINDINGS_SLOT and main:
            new_lines, linked = query_hash_column(s["lines"], anchors)
            if linked:
                s["lines"] = new_lines
                rebuilt = True
            break
    if rebuilt:
        out = list(preamble)
        for s in sections:
            out += ["## " + s["title"]] + s["lines"]
        text = "\n".join(out).rstrip() + "\n"
    info["query_hash_rows"] = linked
    return text, info
