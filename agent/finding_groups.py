"""One cluster-summary row per issue: the same finding reported on several nodes is grouped.

The cluster summary is written by the model from per-node reports, which often list the same issue once
per node (the same query shape on two secondaries, authentication failures on every member, high CPU on
each node...). ``group_rows`` merges the rows of every prioritized-findings table that describe the same
issue into one row that lists all its nodes, so the summary, the Jira tickets and the Slack counts agree
(notifications already de-duplicate findings with the same identity).

Two rows are the same issue when they have the same ``notifications.issue_identity`` (query shape hash,
error code/name, index key, otherwise the ``Key``/``Finding`` text) once node names are removed from the
``Key`` and ``Finding`` (``high-cpu-shard-00-01`` and ``high-cpu-shard-00-02`` are one issue).

The merged row keeps the highest priority and the wording of the row that has it (the first one on a tie,
which is also the row notifications keep), lists the nodes of every row, and keeps each distinct Evidence
prefixed by its node(s). Node-report link tokens (``[R<n>]``) of every row are kept.
"""
from __future__ import annotations

import logging
import re

from . import notifications as n

logger = logging.getLogger(__name__)

_NODE_SPLIT = re.compile(r"\s*(?:,|;|<br\s*/?>|\band\b)\s*", re.I)
_ALL_NODES = re.compile(r"^(?:all(?: nodes| members)?|every node|cluster(?:-wide)?|all \d+ nodes)$", re.I)
_GENERIC_NODE = re.compile(r"(?i)(?<![a-z0-9])(?:shard|config|node)[-_]?\d+(?:[-_]\d+)*(?![a-z0-9])")
_TOKEN = re.compile(r"\[(R\d+(?:\s*,\s*R\d+)*)\]")
_PRIORITY = re.compile(r"P([0-3])")


def _nodes(cell: str) -> list[str]:
    text = re.sub(r"[*_`]", "", cell or "").strip()
    return [x.strip() for x in _NODE_SPLIT.split(text) if x and x.strip()]


def _node_names(rows: list[dict]) -> list[str]:
    """Node names and their first DNS label, longest first (``host.x.mongodb.net`` before ``host``)."""
    names: set[str] = set()
    for row in rows:
        for node in _nodes(row["cells"].get("nodes", "")):
            if _ALL_NODES.match(node) or len(node) < 3:
                continue
            names.add(node)
            names.add(node.split(".", 1)[0])
    return sorted(names, key=len, reverse=True)


def _without_nodes(text: str, names: list[str]) -> str:
    out = text or ""
    for name in names:
        out = re.sub(r"(?i)(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", " ", out)
    out = _GENERIC_NODE.sub(" ", out)
    out = re.sub(r"\b(?:on|for|at)\s*(?=[-:,;)]|$)", " ", out)  # "High CPU on node-1" -> "High CPU"
    return re.sub(r"[\s\-_:,;()]+", " ", out).strip().lower()


def _identity(row: dict, names: list[str]) -> str:
    cells = row["cells"]
    item = {"key": _without_nodes(cells.get("key", ""), names),
            "finding": _without_nodes(n._plain(_TOKEN.sub("", cells.get("finding", ""))), names),
            "evidence": n._plain(cells.get("evidence", "")), "query_hash": n._plain(cells.get("query_hash", ""))}
    kind, value = n.issue_identity(item)
    return f"{kind}:{str(value).lower()}"


def _rank(row: dict) -> int:
    m = _PRIORITY.search(row["cells"].get("priority", ""))
    return int(m.group(1)) if m else 9


def _merge_nodes(rows: list[dict]) -> str:
    seen: dict[str, str] = {}
    for row in rows:
        for node in _nodes(row["cells"].get("nodes", "")):
            if _ALL_NODES.match(node):
                return row["cells"]["nodes"].strip()
            seen.setdefault(node.lower(), node)
    return ", ".join(seen.values())


def _merge_evidence(rows: list[dict]) -> str:
    distinct: dict[str, list[str]] = {}
    for row in rows:
        text = row["cells"].get("evidence", "").strip()
        if text:
            distinct.setdefault(text, []).extend(_nodes(row["cells"].get("nodes", "")))
    if len(distinct) <= 1:
        return next(iter(distinct), "")
    parts = []
    for text, nodes in distinct.items():
        label = ", ".join(dict.fromkeys(nodes))
        parts.append(f"{label}: {text}" if label and not text.lower().startswith(label.lower()) else text)
    return "; ".join(parts)


def _merge_tokens(finding: str, rows: list[dict]) -> str:
    have = set(re.findall(r"R\d+", " ".join(m.group(1) for m in _TOKEN.finditer(finding))))
    extra = []
    for row in rows:
        for m in _TOKEN.finditer(row["cells"].get("finding", "")):
            extra += [t for t in re.findall(r"R\d+", m.group(1)) if t not in have and t not in extra]
    return finding + (f" [{', '.join(extra)}]" if extra else "")


def _merge(group: list[dict], cols: dict[str, int], width: int) -> tuple[list[str], list[str]]:
    """(merged cells, nodes of the group) for rows of one issue."""
    top = min(group, key=_rank)  # min() keeps the first row on a tie
    cells = list(top["raw"]) + [""] * max(0, width - len(top["raw"]))
    if "nodes" in cols:
        cells[cols["nodes"]] = _merge_nodes(group)
    if "evidence" in cols:
        cells[cols["evidence"]] = _merge_evidence(group)
    if "query_hash" in cols:  # same issue = same hash; keep every distinct hash cell once
        cells[cols["query_hash"]] = ", ".join(dict.fromkeys(
            r["raw"][cols["query_hash"]].strip() for r in group
            if cols["query_hash"] < len(r["raw"]) and r["raw"][cols["query_hash"]].strip() not in ("", "-")
        )) or cells[cols["query_hash"]]
    if "finding" in cols:
        cells[cols["finding"]] = _merge_tokens(cells[cols["finding"]], [r for r in group if r is not top])
    return cells, _nodes(cells[cols["nodes"]]) if "nodes" in cols else []


def _group_table(rows: list[dict], cols: dict[str, int], width: int) -> tuple[list[list[str]], list[dict]]:
    names = _node_names(rows)
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for row in rows:
        ident = _identity(row, names) if row["finding"] else f"row:{id(row)}"
        if ident not in groups:
            order.append(ident)
        groups.setdefault(ident, []).append(row)
    merged_rows, merges = [], []
    for ident in order:
        group = groups[ident]
        if len(group) == 1:
            merged_rows.append((_rank(group[0]), group[0]["raw"]))
            continue
        cells, nodes = _merge(group, cols, width)
        merged_rows.append((min(_rank(r) for r in group), cells))
        merges.append({"identity": ident[:120], "rows": len(group), "nodes": nodes,
                       "priority": f"P{min(_rank(r) for r in group)}"})
    ranks = [_rank(r) for r in rows]
    if ranks == sorted(ranks):  # the table was ordered by priority: keep it ordered after the merge
        merged_rows.sort(key=lambda x: x[0])
    return [cells for _, cells in merged_rows], merges


def group_rows(markdown: str) -> tuple[str, list[dict]]:
    """``(markdown, merges)``: duplicate rows of the same issue merged in every prioritized-findings table.

    Tables without a Priority and a Finding column, and all text outside the tables, are left unchanged.
    """
    lines = (markdown or "").splitlines()
    out: list[str] = []
    merges: list[dict] = []
    i = 0
    while i < len(lines):
        if i + 1 < len(lines) and "|" in lines[i] and n._TABLE_SEP.match(lines[i + 1]):
            header = n._cells(lines[i])
            cols = n._column_map(header)
            j = i + 2
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                j += 1
            body = lines[i + 2:j]
            if "priority" in cols and "finding" in cols and len(body) > 1:
                rows = []
                for line in body:
                    raw = n._cells(line)
                    cells = {f: raw[c] for f, c in cols.items() if c < len(raw)}
                    rows.append({"raw": raw, "cells": cells, "line": line,
                                 "finding": bool(_PRIORITY.search(cells.get("priority", "")))
                                 and bool(n._plain(cells.get("finding", "")))})
                grouped, found = _group_table(rows, cols, len(header))
                if found:
                    merges += found
                    out += lines[i:i + 2]
                    by_raw = {id(r["raw"]): r["line"] for r in rows}
                    out += [by_raw.get(id(cells)) or "| " + " | ".join(cells) + " |" for cells in grouped]
                    i = j
                    continue
            out += lines[i:j]
            i = j
            continue
        out.append(lines[i])
        i += 1
    text = "\n".join(out) + ("\n" if (markdown or "").endswith("\n") else "")
    return text, merges
