"""Index health: per-node *Redundant indexes* / *Unused indexes* sections and cluster-wide priorities.

Input, one file per node report (written by the collector below or by any job with ``clusterMonitor``):
``<prefix>/<day>/<node>/<log>/reports/index-stats.json`` (path from ``Layout.report(day, node, log, STATS_FILE)``)::

    {"node": "...", "collected_at": "2026-11-05T22:10:00Z", "error": null,
     "collections": [{"ns": "db.coll", "shard_key": {"a": 1} | null,
                      "indexes": [{"name": "a_1", "key": {"a": 1}, "unique": false, "sparse": false,
                                   "partialFilterExpression": null, "collation": null, "hidden": false,
                                   "expireAfterSeconds": null, "size_bytes": 1024,
                                   "accesses": {"ops": 0, "since": "2026-10-01T00:00:00Z"}}]}]}

``accesses`` is the ``$indexStats`` output of *that* node; ``key`` keeps the index field order.

Rules (thresholds configurable, see ``settings``):

* **Redundant** index: its key is a strict prefix of another index on the same namespace (same or fully
  reversed directions) with the same ``sparse``/``partialFilterExpression``/``collation``; the covering index
  is not hidden. ``_id_``, unique, TTL, shard-key, hashed/text/geo/wildcard indexes are never flagged.
  Cluster-wide: redundant on **every** node reporting the namespace for >= ``index_redundant_min_days`` (7)
  days -> **P2**.
* **Unused** index: ``accesses.ops == 0`` on the node. Same exclusions (unique/TTL indexes enforce
  constraints/expiry without being "used" by queries). Cluster-wide: unused on **every** node holding the
  index; the age is the minimum over those nodes. >= ``index_unused_p3_days`` (7) -> **P3**,
  > ``index_unused_p2_days`` (30) -> **P2**.

``$indexStats`` counters reset when a node restarts, so the unused age is carried across restarts by a
ledger (``<prefix>/index-health/<env>/<cluster>/state.json``); an age that relies on the ledger instead
of the live counters gets confidence Medium. The ledger also records when redundancy was first seen
(index creation time is not available). A cluster-wide priority is assigned only when every node of the
manifest has usable index statistics; otherwise the item stays in the cluster section as pending.

Outputs: the two sections in every node ``report.md`` (between ``NODE_BEGIN``/``NODE_END`` markers), rows
in the ``Prioritized findings`` table of the cluster summaries (Key ``unused-index-...`` /
``redundant-index-...``, consumed by ``notifications``), an ``Index health (cluster-wide)`` section, and
``index-health.json`` next to the cluster reports. Every rewrite is idempotent (same day can be re-run).
Run after the cluster summaries are written and before ``notifications.run``.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone

from . import summary_findings
from .common import Layout, logger

STATS_FILE = "index-stats.json"
RESULT_FILE = "index-health.json"
SUMMARY_FILES = ("cluster-summary.md", "cluster-summary.from-node-reports.md")
NODE_BEGIN, NODE_END = "<!-- mldiag:index-health:begin -->", "<!-- mldiag:index-health:end -->"
CLUSTER_BEGIN, CLUSTER_END = "<!-- mldiag:index-health-cluster:begin -->", "<!-- mldiag:index-health-cluster:end -->"
RULE_REDUNDANT, RULE_UNUSED = "[rule: redundant_index]", "[rule: unused_index]"
KEY_PREFIXES = ("redundant-index-", "unused-index-")
MODES = ("auto", "on", "off")
EXCLUDED_DBS = ("admin", "local", "config")
TABLE_HEADER = ["Priority", "Key", "Finding", "Nodes", "Query hash", "Evidence", "Impact", "Recommended action",
                "Confidence"]

# Appended to the cluster-summary prompt so the model does not prioritize index rows itself.
PROMPT_INSTRUCTIONS = (
    "INDEX HEALTH: the node reports contain `Redundant indexes` and `Unused indexes` sections. Do not create "
    "Prioritized findings rows for redundant or unused indexes; they are aggregated across nodes and "
    "prioritized after this summary is written."
)

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")


# --------------------------------------------------------------------------- configuration
def is_index_key(key: str) -> bool:
    return str(key or "").lower().startswith(KEY_PREFIXES)


def settings(config: dict) -> dict:
    from .notifications import _int, environment_name
    mode = str(config.get("index_health") or "auto").strip().lower()
    if mode in {"true", "1", "yes"}:
        mode = "on"
    if mode in {"false", "0", "no"}:
        mode = "off"
    s = {"mode": mode, "environment": environment_name(config),
         "cluster": str(config.get("cluster_name") or "MongoDB cluster"),
         "unused_p3_days": _int(config.get("index_unused_p3_days"), 7),
         "unused_p2_days": _int(config.get("index_unused_p2_days"), 30),
         "redundant_min_days": _int(config.get("index_redundant_min_days"), 7)}
    if mode not in MODES:
        raise ValueError(f"MONGODB_LOG_DIAG_INDEX_HEALTH must be one of {'|'.join(MODES)}")
    if not 0 < s["unused_p3_days"] <= s["unused_p2_days"]:
        raise ValueError("INDEX_UNUSED_P3_DAYS must be > 0 and <= INDEX_UNUSED_P2_DAYS")
    if s["redundant_min_days"] < 0:
        raise ValueError("INDEX_REDUNDANT_MIN_DAYS must be >= 0")
    return s


# --------------------------------------------------------------------------- normalisation
def _num(value):
    if isinstance(value, dict):  # Extended JSON {"$numberInt": "1"} / {"$numberLong": ...}
        for k in ("$numberInt", "$numberLong", "$numberDouble", "$numberDecimal"):
            if k in value:
                value = value[k]
                break
    try:
        f = float(value)
    except (TypeError, ValueError):
        return value
    return int(f) if f == int(f) else f


def _when(value) -> datetime | None:
    if isinstance(value, dict) and "$date" in value:
        value = value["$date"]
        if isinstance(value, dict):
            value = value.get("$numberLong")
        if isinstance(value, (int, str)) and str(value).lstrip("-").isdigit():
            return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        out = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if value else None


def _key(raw) -> list[tuple[str, object]]:
    items = raw.items() if isinstance(raw, dict) else (raw or [])
    return [(str(f), _num(d)) for f, d in items]


def _canon(value) -> str | None:
    return json.dumps(value, sort_keys=True, default=str) if value not in (None, {}, "") else None


def normalize_index(raw: dict) -> dict:
    acc = raw.get("accesses") or {}
    ops = _num(acc.get("ops")) if "ops" in acc else None
    return {"name": str(raw.get("name") or ""), "key": _key(raw.get("key")),
            "unique": bool(raw.get("unique")), "sparse": bool(raw.get("sparse")),
            "partial": _canon(raw.get("partialFilterExpression")), "collation": _canon(raw.get("collation")),
            "hidden": bool(raw.get("hidden")), "ttl": raw.get("expireAfterSeconds") is not None,
            "ops": ops if isinstance(ops, int) else None, "since": _when(acc.get("since")),
            "size": _num(raw.get("size_bytes")) if raw.get("size_bytes") is not None else None}


def key_text(key: list[tuple[str, object]]) -> str:
    return "{ " + ", ".join(f"{f}: {json.dumps(d) if isinstance(d, str) else d}" for f, d in key) + " }"


def _special(idx: dict) -> bool:
    return any(not isinstance(d, (int, float)) or "$**" in f for f, d in idx["key"])


def _shard_index(idx: dict, shard_key) -> bool:
    sk = _key(shard_key) if shard_key else []
    return bool(sk) and [f for f, _ in idx["key"][:len(sk)]] == [f for f, _ in sk]


def _excluded(idx: dict, shard_key) -> bool:
    return idx["name"] == "_id_" or idx["unique"] or idx["ttl"] or _special(idx) or _shard_index(idx, shard_key)


def covered_by(a: dict, b: dict) -> bool:
    """True when index ``b`` serves every query ``a`` can serve (``a`` is a redundant prefix of ``b``)."""
    if a["name"] == b["name"] or b["hidden"] or _special(b) or len(a["key"]) >= len(b["key"]):
        return False
    if (a["sparse"], a["partial"], a["collation"]) != (b["sparse"], b["partial"], b["collation"]):
        return False
    prefix = b["key"][:len(a["key"])]
    reverse = [(f, -d) for f, d in prefix]
    return a["key"] == prefix or a["key"] == reverse


def load_node(data: dict | None, node: str) -> dict:
    """Normalised node statistics: ``{"node", "ok", "error", "collected_at", "collections": {ns: {...}}}``."""
    if not data:
        return {"node": node, "ok": False, "error": f"{STATS_FILE} missing", "collections": {}}
    if data.get("error"):
        return {"node": node, "ok": False, "error": str(data["error"])[:300], "collections": {}}
    cols = {}
    for col in data.get("collections") or []:
        ns = str(col.get("ns") or "")
        if not ns or ns.split(".", 1)[0] in EXCLUDED_DBS or ".system." in ns:
            continue
        cols[ns] = {"shard_key": col.get("shard_key"), "error": col.get("error"),
                    "indexes": [normalize_index(i) for i in col.get("indexes") or [] if i.get("name")]}
    return {"node": node, "ok": True, "error": None, "collected_at": _when(data.get("collected_at")),
            "collections": cols}


# --------------------------------------------------------------------------- per-node analysis
def analyze_node(stats: dict, asof: datetime, ledger_unused: dict, s: dict) -> dict:
    """Redundant and unused indexes of one node; updates ``ledger_unused`` (``ident -> unused_since``)."""
    out = {"node": stats["node"], "ok": stats["ok"], "error": stats["error"], "redundant": [], "unused": [],
           "checked": {"collections": len(stats["collections"]),
                       "indexes": sum(len(c["indexes"]) for c in stats["collections"].values())}}
    if not stats["ok"]:
        return out
    asof = stats.get("collected_at") or asof
    seen = set()
    for ns, col in sorted(stats["collections"].items()):
        for a in col["indexes"]:
            ident = f"{ns}|{a['name']}"
            seen.add(ident)
            base = {"ns": ns, "name": a["name"], "key": a["key"], "ops": a["ops"], "size": a["size"],
                    "hidden": a["hidden"], "ident": ident}
            if _excluded(a, col["shard_key"]):
                ledger_unused.pop(ident, None)
                continue
            covers = sorted((b for b in col["indexes"] if covered_by(a, b)),
                            key=lambda b: (len(b["key"]), b["name"]))
            if covers:
                out["redundant"].append({**base, "covered_by": covers[0]["name"], "covered_key": covers[0]["key"]})
            if a["ops"] is None:
                continue
            if a["ops"] > 0:
                ledger_unused.pop(ident, None)
                continue
            since = a["since"] or asof
            prev = _when(ledger_unused.get(ident))
            start = min(since, prev) if prev else since
            ledger_unused[ident] = _iso(start)
            days = max(0, int((asof - start).total_seconds() // 86400))
            out["unused"].append({**base, "since": _iso(since), "unused_since": _iso(start), "days": days,
                                  "basis": "counters" if start >= since else "ledger"})
    for ident in [k for k in ledger_unused if k not in seen]:  # index dropped (or collection gone)
        ledger_unused.pop(ident)
    return out


# --------------------------------------------------------------------------- cluster aggregation
def _safe_key(prefix: str, ns: str, name: str) -> str:
    body = re.sub(r"[^a-z0-9.$_-]+", "-", f"{ns}-{name}".lower()).strip("-")
    key = prefix + body
    if len(key) > 110:
        key = key[:100].rstrip("-") + "-" + hashlib.sha1(f"{ns}|{name}".encode()).hexdigest()[:8]
    return key


def aggregate(nodes: list[dict], stats: dict[str, dict], state: dict, log_date: str, s: dict) -> dict:
    """Cluster-wide redundant/unused items with priority (or the reason they are still pending)."""
    complete = all(n["ok"] for n in nodes)
    missing = [n["node"] for n in nodes if not n["ok"]]
    holders: dict[str, list[str]] = {}  # ident -> nodes holding the index
    ns_nodes: dict[str, list[str]] = {}
    for n in nodes:
        for ns, col in stats[n["node"]]["collections"].items():
            ns_nodes.setdefault(ns, []).append(n["node"])
            for idx in col["indexes"]:
                holders.setdefault(f"{ns}|{idx['name']}", []).append(n["node"])
    day = date.fromisoformat(log_date)
    red_state = state.setdefault("redundant", {})
    items = []

    red: dict[str, list[dict]] = {}
    for n in nodes:
        for r in n["redundant"]:
            red.setdefault(r["ident"], []).append({**r, "node": n["node"]})
    for ident, rows in sorted(red.items()):
        ns = rows[0]["ns"]
        on, everywhere = [r["node"] for r in rows], len(rows) == len(ns_nodes.get(ns, []))
        if everywhere:
            first = min(day, date.fromisoformat(red_state.get(ident) or log_date))
            red_state[ident] = first.isoformat()
        else:
            red_state.pop(ident, None)
            first = None
        persisted = (day - first).days if first else 0
        item = {"type": "redundant", "ident": ident, "ns": ns, "name": rows[0]["name"], "key": rows[0]["key"],
                "covered_by": rows[0]["covered_by"], "covered_key": rows[0]["covered_key"], "nodes": on,
                "node_count": len(ns_nodes.get(ns, [])), "first_seen": first.isoformat() if first else None,
                "days": persisted, "ops": sum(r["ops"] or 0 for r in rows),
                "size": max((r["size"] or 0 for r in rows), default=0) or None, "priority": None}
        if not complete:
            item["pending"] = "index statistics missing for " + ", ".join(missing)
        elif not everywhere:
            item["pending"] = f"redundant on {len(on)}/{item['node_count']} nodes only"
        elif persisted < s["redundant_min_days"]:
            item["pending"] = f"seen for {persisted} of {s['redundant_min_days']} days"
        else:
            item["priority"], item["confidence"] = "P2", "High"
        item["key_id"] = _safe_key("redundant-index-", ns, item["name"])
        items.append(item)
    if complete:  # forget redundancy that disappeared (index dropped or covering index removed)
        for ident in [k for k in red_state if k not in red]:
            red_state.pop(ident)

    unused: dict[str, list[dict]] = {}
    used_somewhere = set()
    for n in nodes:
        for u in n["unused"]:
            unused.setdefault(u["ident"], []).append({**u, "node": n["node"]})
    for n in nodes:
        for ns, col in stats[n["node"]]["collections"].items():
            for idx in col["indexes"]:
                if (idx["ops"] or 0) > 0:
                    used_somewhere.add(f"{ns}|{idx['name']}")
    for ident, rows in sorted(unused.items()):
        on, held = [r["node"] for r in rows], holders.get(ident, [])
        days = min(r["days"] for r in rows)
        item = {"type": "unused", "ident": ident, "ns": rows[0]["ns"], "name": rows[0]["name"],
                "key": rows[0]["key"], "nodes": on, "node_count": len(held), "days": days,
                "unused_since": max(r["unused_since"] for r in rows), "hidden": all(r["hidden"] for r in rows),
                "size": max((r["size"] or 0 for r in rows), default=0) or None, "priority": None,
                "confidence": "High" if all(r["basis"] == "counters" for r in rows) else "Medium",
                "key_id": _safe_key("unused-index-", rows[0]["ns"], rows[0]["name"])}
        if ident in used_somewhere or len(on) < len(held):
            item["pending"] = f"unused on {len(on)}/{len(held)} nodes only"
        elif not complete:
            item["pending"] = "index statistics missing for " + ", ".join(missing)
        elif days > s["unused_p2_days"]:
            item["priority"] = "P2"
        elif days >= s["unused_p3_days"]:
            item["priority"] = "P3"
        else:
            item["pending"] = f"unused for {days} of {s['unused_p3_days']} days"
        items.append(item)
    order = {"P2": 0, "P3": 1, None: 2}
    items.sort(key=lambda i: (order[i["priority"]], i["type"], -i["days"], i["ident"]))
    return {"complete": complete, "missing": missing, "nodes": [n["node"] for n in nodes], "items": items}


# --------------------------------------------------------------------------- rendering
def _size(value) -> str:
    if not value:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return "—"


def _cell(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _rules(s: dict) -> str:
    return (f"redundant on every node for ≥ {s['redundant_min_days']} days → P2; unused on every node "
            f"≥ {s['unused_p3_days']} days → P3, > {s['unused_p2_days']} days → P2")


def _status(days: int, hidden: bool, s: dict) -> str:
    label = (f"> {s['unused_p2_days']} days" if days > s["unused_p2_days"] else
             f"≥ {s['unused_p3_days']} days" if days >= s["unused_p3_days"] else f"< {s['unused_p3_days']} days (watch)")
    return label + (", hidden" if hidden else "")


def node_sections(result: dict, s: dict) -> str:
    lines = [NODE_BEGIN, "## Redundant indexes", ""]
    if not result["ok"]:
        note = (f"_Index statistics are not available for this node ({result['error']}); redundant and unused "
                "indexes were not evaluated._")
        lines += [note, "", "## Unused indexes", "", note, "", NODE_END]
        return "\n".join(lines)
    chk = result["checked"]
    plural = lambda k, w: f"{k} {w}{'' if k == 1 else ('es' if w == 'index' else 's')}"  # noqa: E731
    scope = f"{plural(chk['indexes'], 'index')} in {plural(chk['collections'], 'collection')} checked"
    lines += [f"_Index key is a prefix of another index with the same options ({scope}). `_id_`, unique, TTL, "
              f"shard-key and special indexes are excluded. Cluster rule: {_rules(s)}._", ""]
    if result["redundant"]:
        lines += ["| Namespace | Redundant index | Key | Covered by | Ops on this node | Size |", "|---|---|---|---|---|---|"]
        lines += [f"| `{_cell(r['ns'])}` | `{_cell(r['name'])}` | `{_cell(key_text(r['key']))}` | `{_cell(r['covered_by'])}` "
                  f"`{_cell(key_text(r['covered_key']))}` | {r['ops'] if r['ops'] is not None else 'n/a'} | {_size(r['size'])} |"
                  for r in result["redundant"]]
    else:
        lines.append("No redundant index found on this node.")
    lines += ["", "## Unused indexes", "",
              "_`$indexStats` of this node (`accesses.ops = 0`); counters reset on restart, the ledger carries the "
              "age across restarts. A secondary-only or primary-only workload can make an index unused on one node "
              "only, so priority is assigned cluster-wide._", ""]
    if result["unused"]:
        lines += ["| Namespace | Index | Key | Counters since | Unused since | Days unused | Size | Status |",
                  "|---|---|---|---|---|---|---|---|"]
        lines += [f"| `{_cell(u['ns'])}` | `{_cell(u['name'])}` | `{_cell(key_text(u['key']))}` | {u['since'][:10]} | "
                  f"{u['unused_since'][:10]} | {u['days']} | {_size(u['size'])} | {_status(u['days'], u['hidden'], s)} |"
                  for u in sorted(result["unused"], key=lambda u: (-u["days"], u["ident"]))]
    else:
        lines.append("No unused index found on this node.")
    lines += ["", NODE_END]
    return "\n".join(lines)


def _finding_fields(item: dict, s: dict) -> dict:
    nodes = f"{len(item['nodes'])}/{item['node_count']} nodes"
    idx, ns = f"`{item['name']}`", f"`{item['ns']}`"
    if item["type"] == "redundant":
        return {"finding": f"Redundant index {idx} on {ns}, covered by `{item['covered_by']}`",
                "evidence": f"{key_text(item['key'])} is a prefix of {key_text(item['covered_key'])} on {nodes}; "
                            f"redundant since {item['first_seen']} ({item['days']} days); size {_size(item['size'])} "
                            f"{RULE_REDUNDANT}",
                "impact": "Extra write, cache and disk cost; the covering index serves the same queries.",
                "action": "Hide the index, confirm plans use the covering index, then drop it.",
                "confidence": item.get("confidence") or "High"}
    return {"finding": f"Unused index {idx} on {ns} for {item['days']} days",
            "evidence": f"0 ops on {nodes} since {item['unused_since'][:10]}; size {_size(item['size'])}"
                        f"{'; already hidden' if item['hidden'] else ''} {RULE_UNUSED}",
            "impact": "Write amplification and cache/disk use with no query benefit.",
            "action": "Confirm no periodic job needs it, hide it, then drop it.",
            "confidence": item["confidence"]}


def _summary_row(header: list[str], item: dict, s: dict) -> str:
    from .notifications import _column_map
    cols = _column_map(header)
    values = {"priority": item["priority"], "key": item["key_id"], "nodes": ", ".join(item["nodes"]), "query_hash": "-",
              **_finding_fields(item, s)}
    cells = [""] * len(header)
    for field, pos in cols.items():
        cells[pos] = _cell(values.get(field, ""))
    if "key" not in cols and "finding" in cols:  # keep the identity visible to the notification parser
        cells[cols["finding"]] += f" (`{item['key_id']}`)"
    return "| " + " | ".join(cells) + " |"


def cluster_section(agg: dict, s: dict) -> str:
    total = len(agg["nodes"])
    covered = total - len(agg["missing"])
    lines = [CLUSTER_BEGIN, "## Index health (cluster-wide)", "",
             f"Nodes with index statistics: {covered}/{total}"
             + (f" (missing: {', '.join(f'`{m}`' for m in agg['missing'])}; priorities withheld)" if agg["missing"] else "")
             + f". Rules: {_rules(s)}.", ""]
    if not agg["items"]:
        lines += ["No redundant or unused index found.", "", CLUSTER_END]
        return "\n".join(lines)
    lines += ["| Status | Type | Namespace | Index | Nodes | Age | Detail |", "|---|---|---|---|---|---|---|"]
    for it in agg["items"]:
        status = it["priority"] or f"Pending: {it['pending']}"
        detail = (f"covered by `{_cell(it['covered_by'])}` `{_cell(key_text(it['covered_key']))}`" if it["type"] == "redundant"
                  else f"0 ops since {it['unused_since'][:10]}, confidence {it['confidence']}"
                  + (", hidden" if it["hidden"] else ""))
        age = (f"{it['days']} days redundant" if it["type"] == "redundant" else f"{it['days']} days unused")
        lines.append(f"| {_cell(status)} | {it['type'].capitalize()} | `{_cell(it['ns'])}` | `{_cell(it['name'])}` "
                     f"`{_cell(key_text(it['key']))}` | {len(it['nodes'])}/{it['node_count']} | {age} | {detail} |")
    lines += ["", CLUSTER_END]
    return "\n".join(lines)


# --------------------------------------------------------------------------- markdown rewriting
def _strip_block(lines: list[str], begin: str, end: str, headings: tuple[str, ...] = ()) -> tuple[list[str], int | None]:
    """Remove the generated block; ``headings`` find it when an editor dropped the HTML comment markers."""
    if begin in lines:
        i = lines.index(begin)
        j = lines.index(end, i) if end in lines[i:] else len(lines) - 1
        return lines[:i] + lines[j + 1:], i
    at = None
    for title in headings:  # level-2 section with this title, up to the next level-1/2 heading
        i = next((k for k, ln in enumerate(lines) if (h := _HEADING.match(ln)) and len(h.group(1)) == 2
                  and h.group(2).strip().lower() == title.lower()), None)
        if i is None:
            continue
        j = next((k for k in range(i + 1, len(lines)) if (h := _HEADING.match(lines[k])) and len(h.group(1)) <= 2
                  and h.group(2).strip().lower() not in {t.lower() for t in headings}), len(lines))
        lines = lines[:i] + [ln for ln in lines[j:]]
        at = i if at is None else min(at, i)
    return lines, at


def _insert_at(lines: list[str], at: int, block: str) -> list[str]:
    before = lines[:at]
    while before and not before[-1].strip():
        before.pop()
    after = lines[at:]
    while after and not after[0].strip():
        after.pop(0)
    return before + ["", *block.splitlines(), *([""] if after else [])] + after


def apply_node_sections(markdown: str, block: str) -> str:
    """Replace (or insert before the appendix) the per-node index sections."""
    lines, at = _strip_block((markdown or "").splitlines(), NODE_BEGIN, NODE_END,
                             ("Redundant indexes", "Unused indexes"))
    if at is None:
        at = next((i for i, ln in enumerate(lines) if (h := _HEADING.match(ln)) and len(h.group(1)) == 2
                   and h.group(2).strip("# ").lower().startswith("appendix")), len(lines))
    return "\n".join(_insert_at(lines, at, block)).rstrip("\n") + "\n"


def _is_ours(line: str) -> bool:
    return RULE_REDUNDANT in line or RULE_UNUSED in line or any(f"`{p}" in line for p in KEY_PREFIXES) or \
        bool(re.search(r"\|\s*(?:redundant|unused)-index-[^|]*\|", line))


def apply_summary(markdown: str, agg: dict, s: dict) -> str:
    """Prioritized-findings rows for P2/P3 index items plus the cluster-wide section (idempotent)."""
    from .notifications import _P, _cells, _column_map
    slot = "\x00index-health-section\x00"  # placeholder survives the row insertions below
    lines = [ln for ln in (markdown or "").splitlines() if not ("|" in ln and _is_ours(ln))]
    lines, sec_at = _strip_block(lines, CLUSTER_BEGIN, CLUSTER_END, ("Index health (cluster-wide)",))
    if sec_at is None:  # before the sections the notification stage appends, else at the end
        sec_at = next((i for i, ln in enumerate(lines) if (h := _HEADING.match(ln)) and len(h.group(1)) == 2 and
                       re.search(r"related documents|notification preview", h.group(2), re.I)), len(lines))
    lines.insert(sec_at, slot)
    rows = [it for it in agg["items"] if it["priority"]]
    p3_collapsed = summary_findings.collapsed(markdown)
    if p3_collapsed:  # the summary shows P3 findings as a count (CLUSTER_SUMMARY_P3=count): count ours there
        p3_index = sum(1 for it in rows if it["priority"] == "P3")
        rows = [it for it in rows if it["priority"] != "P3"]
    if rows:
        heading = lambda ln, text: (h := _HEADING.match(ln)) and text in h.group(2).lower()  # noqa: E731
        head = next((i for i, ln in enumerate(lines) if heading(ln, "prioritized findings")), None)
        table = None
        if head is not None:
            j = head + 1
            while j < len(lines) - 1 and not _HEADING.match(lines[j]) and lines[j] != slot:
                if "|" in lines[j] and _TABLE_SEP.match(lines[j + 1]):
                    table = j
                    break
                j += 1
        if table is None:
            block = ["| " + " | ".join(TABLE_HEADER) + " |", "|" + "---|" * len(TABLE_HEADER)]
            if head is None:  # new section right after the executive summary
                ex = next((i for i, ln in enumerate(lines) if heading(ln, "executive summary")), None)
                first = ex + 1 if ex is not None else 1
                at = next((i for i in range(first, len(lines)) if lines[i] == slot or
                           ((h := _HEADING.match(lines[i])) and len(h.group(1)) <= 2)), len(lines))
                lines = _insert_at(lines, at, "\n".join(["## Prioritized findings", "", *block]))
                table = lines.index("## Prioritized findings", max(0, at - 1)) + 2
            else:
                lines = _insert_at(lines, head + 1, "\n".join(block))
                table = head + 2
        header = _cells(lines[table])
        pcol = _column_map(header).get("priority", 0)
        end = table + 2
        while end < len(lines) and "|" in lines[end] and lines[end].strip():
            end += 1

        def rank(line):
            cells = _cells(line)
            m = _P.search(cells[pcol]) if pcol < len(cells) else None
            return int(m.group(1)) if m else 9
        for it in rows:  # after the existing rows of the same or a higher priority
            r = int(it["priority"][1])
            pos = next((k for k in range(table + 2, end) if rank(lines[k]) > r), end)
            lines.insert(pos, _summary_row(header, it, s))
            end += 1
    at = lines.index(slot)
    lines = lines[:at] + lines[at + 1:]
    text = "\n".join(_insert_at(lines, at, cluster_section(agg, s))).rstrip("\n") + "\n"
    return summary_findings.set_index_count(text, p3_index) if p3_collapsed else text


# --------------------------------------------------------------------------- collector (optional)
def collect(client, node: str, *, exclude_dbs=EXCLUDED_DBS) -> dict:
    """``index-stats.json`` content for one node through a *direct* connection (``directConnection=True``).

    Needs ``listDatabases``, ``listCollections``, ``listIndexes``, ``indexStats`` and ``collStats``
    (``clusterMonitor`` + read on the user databases). One collection failing does not stop the others.
    """
    out = {"node": node, "collected_at": _iso(datetime.now(timezone.utc)), "error": None, "collections": []}
    try:
        names = [d for d in client.list_database_names() if d not in exclude_dbs]
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        return out
    shard_keys = {}
    try:  # shard members cache the routing table, including the shard key
        for doc in client["config"]["cache.collections"].find({}, {"key": 1}):
            shard_keys[doc["_id"]] = doc.get("key")
    except Exception:
        pass
    for db_name in names:
        db = client[db_name]
        try:
            colls = [c["name"] for c in db.list_collections(filter={"type": "collection"})
                     if not c["name"].startswith("system.")]
        except Exception as exc:
            out["collections"].append({"ns": f"{db_name}.*", "error": str(exc)[:200], "indexes": []})
            continue
        for name in colls:
            coll, ns = db[name], f"{db_name}.{name}"
            try:
                stats = {s["name"]: s.get("accesses") or {} for s in coll.aggregate([{"$indexStats": {}}])}
                sizes = {}
                try:
                    for doc in coll.aggregate([{"$collStats": {"storageStats": {}}}]):
                        sizes = (doc.get("storageStats") or {}).get("indexSizes") or {}
                except Exception:
                    pass
                indexes = []
                for spec in coll.list_indexes():
                    spec = dict(spec)
                    acc = stats.get(spec["name"])
                    indexes.append({
                        "name": spec["name"], "key": [[f, d] for f, d in dict(spec["key"]).items()],
                        **{k: spec.get(k) for k in ("unique", "sparse", "partialFilterExpression", "collation",
                                                     "hidden", "expireAfterSeconds")},
                        "size_bytes": sizes.get(spec["name"]),
                        **({"accesses": {"ops": int(acc.get("ops", 0)), "since": _iso(_when(acc.get("since")))}}
                           if acc is not None else {})})
                out["collections"].append({"ns": ns, "shard_key": shard_keys.get(ns), "indexes": indexes})
            except Exception as exc:
                out["collections"].append({"ns": ns, "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                                           "indexes": []})
    return json.loads(json.dumps(out, default=str))


# --------------------------------------------------------------------------- entry point
def state_key(layout: Layout, s: dict) -> str:
    cluster = re.sub(r"[^a-z0-9_-]+", "-", s["cluster"].lower()).strip("-") or "cluster"
    return f"{layout.prefix}/index-health/{s['environment']}/{cluster}/state.json"


def run(config: dict, log_date: str, store=None) -> dict:
    """Write the node sections, the cluster rows/section and ``index-health.json`` for one day."""
    from .notifications import _read_json
    s = settings(config)
    result = {"log_date": log_date, "mode": s["mode"], "environment": s["environment"], "cluster": s["cluster"]}
    if s["mode"] == "off":
        return {**result, "status": "disabled"}
    from .providers import get_store
    layout = Layout.from_config(config)
    store = store or get_store(config)
    manifest = _read_json(store, layout.cluster_report(log_date, "manifest.json")) or {}
    reports = [(r["node"], r["log_name"]) for r in manifest.get("reports") or [] if r.get("node") and r.get("log_name")]
    raw = {(node, log): _read_json(store, layout.report(log_date, node, log, STATS_FILE)) for node, log in reports}
    if s["mode"] == "auto" and not any(raw.values()):
        return {**result, "status": "skipped", "reason": f"no {STATS_FILE} for {log_date}"}
    skey = state_key(layout, s)
    state = _read_json(store, skey) or {}
    asof = datetime.combine(date.fromisoformat(log_date), datetime.max.time(), tzinfo=timezone.utc)
    by_node: dict[str, dict] = {}
    for (node, log), data in raw.items():  # several logs of one node: keep the newest usable statistics
        st = load_node(data, node)
        prev = by_node.get(node)
        if prev is None or (st["ok"] and (not prev["ok"] or (st.get("collected_at") or asof) > (prev.get("collected_at") or asof))):
            by_node[node] = st
    unused_state = state.setdefault("unused", {})
    analyses = {node: analyze_node(st, asof, unused_state.setdefault(node, {}), s) for node, st in by_node.items()}
    agg = aggregate(list(analyses.values()), by_node, state, log_date, s)
    written = []
    for node, log in reports:
        key = layout.report(log_date, node, log, "report.md")
        if store.exists(key):
            store.put_text(key, apply_node_sections(store.get_text(key), node_sections(analyses[node], s)), "text/markdown")
            written.append(key)
    for name in SUMMARY_FILES:
        key = layout.cluster_report(log_date, name)
        if store.exists(key):
            store.put_text(key, apply_summary(store.get_text(key), agg, s), "text/markdown")
            written.append(key)
    state.update({"updated_at": _iso(datetime.now(timezone.utc)), "last_log_date": max(log_date, state.get("last_log_date") or "")})
    store.put_text(skey, json.dumps(state, indent=2, sort_keys=True), "application/json")
    out = {**result, "status": "ok" if agg["complete"] else "partial", "missing_nodes": agg["missing"],
           "nodes": {n: {k: a[k] for k in ("ok", "error", "checked")} | {"redundant": len(a["redundant"]),
                                                                          "unused": len(a["unused"])}
                     for n, a in analyses.items()},
           "items": [{k: (key_text(v) if k in ("key", "covered_key") else v) for k, v in it.items()} for it in agg["items"]],
           "updated": written, "state": store.uri(skey)}
    out["uri"] = store.put_text(layout.cluster_report(log_date, RESULT_FILE), json.dumps(out, indent=2), "application/json")
    logger.info("Index health %s: %d P2, %d P3, %d pending, missing=%s", log_date,
                sum(i["priority"] == "P2" for i in agg["items"]), sum(i["priority"] == "P3" for i in agg["items"]),
                sum(i["priority"] is None for i in agg["items"]), agg["missing"])
    return out
