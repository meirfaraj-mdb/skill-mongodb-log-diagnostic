"""Index review of slow queries: existing indexes, ESR candidate, indexes it can replace, read preference.

Built for each node report from the FULL extract (before any prompt reduction) and supplied to the model as
``<document label="index_review">`` (rules: skills/mongodb-query-optimizer/references/log-diagnostic-pipeline.md).

Inputs
- Slow-operation groups of the extract: redacted ``sample_query_shape`` (field names kept, literals and sort
  directions replaced by ``?``), ``plan_summary``, ``sort_stage_count``, ``read_preferences`` / ``node_states``
  (parser >= 1.12).
- Index inventory of the node, every format the pipeline stores (first found per day, newest day first within
  ``index_review_lookback_days``, default 7):
  ``<day>/<node>/indexDefinitions/index-definitions.json`` (listIndexes),
  ``<day>/<node>/indexStats/index-stats.json`` ($indexStats: accesses + spec) and the index-health file
  ``reports/index-stats.json`` (``{"collections": [{"ns", "indexes": [{name, key, accesses, ...}]}]}``).

For each prioritized slow query: equality / sort / range fields, the Equality -> Sort -> Range candidate key,
every existing index of the namespace with its usage on this node and its relation to the candidate, and a
verdict: existing_index_matches, extend_existing_index (the candidate replaces prefix indexes),
new_index_candidate, no_indexable_predicate or no_index_inventory.
"""
from __future__ import annotations

import json
import re

from .common import logger, shift

DOC_LABEL = "index_review"
MAX_QUERIES = 15
MAX_INDEXES = 40
MAX_CANDIDATE_FIELDS = 8
INDEX_COUNT_WARN = 20
_EQ_OPS = {"$eq", "$in", "$elemMatch", "$all"}
_RANGE_OPS = {"$gt", "$gte", "$lt", "$lte", "$ne", "$nin", "$regex", "$exists", "$not", "$type", "$mod",
              "$size", "$bitsAllSet", "$bitsAnySet", "$bitsAllClear", "$bitsAnyClear", "$geoWithin",
              "$geoIntersects", "$near", "$nearSphere"}
_COMMANDS = ("find", "aggregate", "count", "distinct", "findAndModify", "findandmodify", "update", "delete",
             "getMore", "mapReduce")
_SCAN = re.compile(r"\b(IXSCAN|COUNT_SCAN|DISTINCT_SCAN|EXPRESS_IXSCAN|EXPRESS_CLUSTERED_IXSCAN)\s*\{([^{}]*)\}")
_PROTECTED_REASONS = ("_id index", "unique", "TTL", "partial filter", "collation", "special index type", "hidden")


# --------------------------------------------------------------------------- inventory
def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _key(raw) -> list[tuple[str, object]]:
    if isinstance(raw, dict):
        return [(str(f), d) for f, d in raw.items()]
    if isinstance(raw, list):  # [[field, dir], ...] or [{"field": dir}]
        out = []
        for item in raw:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                out.append((str(item[0]), item[1]))
            elif isinstance(item, dict) and len(item) == 1:
                out.extend((str(f), d) for f, d in item.items())
        return out
    return []


def _ops(raw: dict):
    acc = raw.get("accesses") if isinstance(raw.get("accesses"), dict) else {}
    ops = acc.get("ops")
    if isinstance(ops, dict):  # {"$numberLong": "12"}
        ops = next(iter(ops.values()), None)
    try:
        ops = int(ops) if ops is not None and not isinstance(ops, bool) else None
    except (TypeError, ValueError):
        ops = None
    since = acc.get("since")
    if isinstance(since, dict):
        since = since.get("$date", since)
    return ops, (str(since) if since is not None else None)


def _merge_index(store: dict, ns: str, raw: dict, source: str) -> None:
    spec = raw.get("spec") if isinstance(raw.get("spec"), dict) else {}
    name = str(raw.get("name") or spec.get("name") or "")
    key = _key(raw.get("key") or spec.get("key"))
    if not name or not key:
        return
    item = store.setdefault(ns, {}).setdefault(name, {"name": name, "key": key, "sources": []})
    item["key"] = item["key"] or key
    for src in (spec, raw):
        for field, out in (("unique", "unique"), ("sparse", "sparse"), ("hidden", "hidden")):
            if field in src:
                item[out] = bool(src[field])
        for field, out in (("partialFilterExpression", "partial"), ("collation", "collation"),
                           ("expireAfterSeconds", "ttl_seconds")):
            if src.get(field) not in (None, {}, ""):
                item[out] = src[field]
    ops, since = _ops(raw)
    if ops is not None:
        prev = item.get("ops")
        item["ops"] = ops if prev is None else max(prev, ops)
        item["since"] = since
    size = _num(raw.get("size_bytes"))
    if size is not None:
        item["size_bytes"] = size
    if source not in item["sources"]:
        item["sources"].append(source)


def load_inventory(payloads: list[tuple[str, object]]) -> dict[str, list[dict]]:
    """{namespace: [index]} from any mix of index-definitions / $indexStats / index-health payloads."""
    store: dict[str, dict[str, dict]] = {}

    def visit(obj, source, depth=0):
        if depth > 8:
            return
        if isinstance(obj, dict):
            ns = obj.get("namespace") if isinstance(obj.get("namespace"), str) else obj.get("ns")
            if isinstance(ns, str) and isinstance(obj.get("indexes"), list):
                for raw in obj["indexes"][:500]:
                    if isinstance(raw, dict):
                        _merge_index(store, ns, raw, source)
                return
            for value in obj.values():
                visit(value, source, depth + 1)
        elif isinstance(obj, list):
            for value in obj[:5000]:
                visit(value, source, depth + 1)

    for source, payload in payloads:
        visit(payload, source)
    return {ns: list(items.values()) for ns, items in store.items()}


def read_inventory(store, layout, log_date: str, host_dir: str, log_name: str | None, lookback_days: int = 7):
    """(inventory, {"date", "files"}) of the newest day within the lookback that has index files."""
    from .observability_contract import artifact_key
    for offset in range(0, max(int(lookback_days), 0) + 1):
        day = shift(log_date, -offset)
        keys = [("index_definitions", artifact_key(layout, day, host_dir, "index_definitions")),
                ("index_stats", layout.index_stats(day, host_dir))]
        if log_name:
            keys.append(("index_health", layout.report(day, host_dir, log_name, "index-stats.json")))
        payloads, files = [], []
        for source, key in keys:
            try:
                if store.exists(key):
                    payloads.append((source, json.loads(store.get_text(key))))
                    files.append(store.uri(key))
            except (ValueError, TypeError) as exc:
                logger.warning("Index review: %s unreadable (%s)", key, type(exc).__name__)
        if payloads:
            return load_inventory(payloads), {"date": day, "files": files}
    return {}, None


# --------------------------------------------------------------------------- query fields
def _command(shape: dict) -> str | None:
    for name in _COMMANDS:
        if name in shape:
            return name
    if "q" in shape:  # WRITE-component update/remove statement
        return "update" if "u" in shape else "delete"
    return None


def _predicates(filt, eq: list, rng: list, notes: set, depth: int = 0) -> None:
    if depth > 6 or not isinstance(filt, dict):
        return
    for key, value in filt.items():
        key = str(key)
        if key == "$and" and isinstance(value, list):
            for clause in value:
                _predicates(clause, eq, rng, notes, depth + 1)
        elif key in ("$or", "$nor"):
            notes.add(f"{key}: each clause needs its own index (fields of the clauses listed as range)")
            for clause in value if isinstance(value, list) else []:
                sub_eq: list = []
                _predicates(clause, sub_eq, rng, notes, depth + 1)
                rng.extend(f for f in sub_eq if f not in rng)
        elif key == "$expr":
            notes.add("$expr: only simple $eq comparisons can use an index")
        elif key in ("$text", "$where", "$jsonSchema", "$comment"):
            notes.add(f"{key}: not served by a regular index")
        elif key.startswith("$"):
            continue
        elif isinstance(value, dict) and any(str(k).startswith("$") for k in value):
            ops = {str(k) for k in value if str(k).startswith("$")}
            if ops & _RANGE_OPS:
                if key not in rng:
                    rng.append(key)
                if "$regex" in ops:
                    notes.add(f"{key} $regex: only a left-anchored, case-sensitive pattern uses the index as a range")
                if ops & {"$ne", "$nin", "$not"}:
                    notes.add(f"{key} {'/'.join(sorted(ops & {'$ne', '$nin', '$not'}))}: low selectivity, "
                              "scans most of the index")
                if "$exists" in ops:
                    notes.add(f"{key} $exists: a sparse or partial index answers $exists: true without fetching")
            else:
                if key not in eq:
                    eq.append(key)
                if "$in" in ops:
                    notes.add(f"{key} $in: equality while it has at most ~200 values, range beyond")
                if "$elemMatch" in ops:
                    notes.add(f"{key} $elemMatch: multikey index on the array field")
        elif key not in eq:
            eq.append(key)


def query_fields(shape) -> dict:
    """{"command", "equality", "sort", "range", "notes", "lookups"} of a redacted command shape."""
    out = {"command": None, "equality": [], "sort": [], "range": [], "notes": set(), "lookups": []}
    if not isinstance(shape, dict):
        out["notes"].add("no query shape in the log record")
        return _finish(out)
    cmd = _command(shape)
    out["command"] = cmd
    filt, sort = None, None
    if cmd in ("find", "count", "distinct", "findAndModify", "findandmodify"):
        filt = shape.get("filter", shape.get("query"))
        sort = shape.get("sort")
    elif cmd == "aggregate" and isinstance(shape.get("pipeline"), list):
        matches = []
        for stage in shape["pipeline"]:
            if not isinstance(stage, dict) or not stage:
                continue
            name = next(iter(stage))
            if name == "$match" and sort is None and not out["lookups"]:
                matches.append(stage[name])
            elif name == "$sort" and sort is None and not out["lookups"]:
                sort = stage[name]
            elif name == "$lookup" and isinstance(stage[name], dict):
                lk = stage[name]
                known = lambda v: v if isinstance(v, str) and v not in ("?", "") else None  # noqa: E731
                out["lookups"].append({"from": known(lk.get("from")), "foreign_field": known(lk.get("foreignField")),
                                       "pipeline_form": "pipeline" in lk})
                if known(lk.get("from")) and known(lk.get("foreignField")):
                    out["notes"].add(f"$lookup from {lk['from']}: index the foreign collection on {lk['foreignField']}")
                else:
                    out["notes"].add("$lookup: index the foreign collection on its foreignField (names redacted in "
                                     "the log: take them from the application)")
            elif name in ("$group", "$project", "$unwind", "$addFields", "$set") and not matches and sort is None:
                out["notes"].add(f"{name} before any $match/$sort: later stages cannot use an index")
                break
        filt = {"$and": matches} if matches else None
        if len(shape["pipeline"]) and isinstance(shape["pipeline"][0], dict) and "$changeStream" in shape["pipeline"][0]:
            out["notes"].add("change stream: oplog scan, not index-fixable")
    elif cmd in ("update", "delete"):
        stmts = shape.get("updates") or shape.get("deletes")
        stmt = stmts[0] if isinstance(stmts, list) and stmts and isinstance(stmts[0], dict) else shape
        filt = stmt.get("q")
    elif cmd == "getMore":
        out["notes"].add("getMore without originating command: fields unknown")
    if isinstance(filt, dict):
        _predicates(filt, out["equality"], out["range"], out["notes"])
    if isinstance(sort, dict):
        out["sort"] = [str(f) for f in sort if not str(f).startswith("$")]
        out["sort_direction"] = "unknown (redacted in the log shape): take it from the application"
    if "projection" in shape:
        out["notes"].add("projection present: a covered query needs every projected field in the index and _id: 0")
    return _finish(out)


def _finish(out: dict) -> dict:
    out["range"] = [f for f in out["range"] if f not in out["equality"]]
    out["sort"] = [f for f in out["sort"] if f not in out["equality"]]
    out["range"] = [f for f in out["range"] if f not in out["sort"]]
    out["notes"] = sorted(out["notes"])
    return out


def candidate_key(fields: dict) -> list[str]:
    """Equality -> Sort -> Range field order (directions unknown in a redacted shape)."""
    key: list[str] = []
    for f in fields["equality"] + fields["sort"] + fields["range"]:
        if f not in key:
            key.append(f)
    return key[:MAX_CANDIDATE_FIELDS]


def plan_keys(plan_summary) -> list[list[str]]:
    """Index key fields named by a planSummary ('IXSCAN { a: 1, b: -1 }' -> [['a', 'b']])."""
    out = []
    for _, body in _SCAN.findall(str(plan_summary or "")):
        fields = [part.split(":", 1)[0].strip().strip('"') for part in body.split(",") if ":" in part]
        if fields:
            out.append(fields)
    return out


# --------------------------------------------------------------------------- review
def _protected(idx: dict) -> str | None:
    if idx["name"] == "_id_":
        return "_id index"
    if idx.get("unique"):
        return "unique"
    if idx.get("ttl_seconds") is not None:
        return "TTL"
    if idx.get("partial") is not None:
        return "partial filter"
    if idx.get("collation") is not None:
        return "collation"
    if any(not isinstance(d, (int, float)) or isinstance(d, bool) for _, d in idx["key"]) \
            or any("$**" in f for f, _ in idx["key"]):
        return "special index type"
    if idx.get("hidden"):
        return "hidden"
    return None


def _relation(fields: list[str], cand: list[str]) -> str:
    if cand and fields[:len(cand)] == cand:
        return "matches_candidate"
    if cand and len(fields) < len(cand) and cand[:len(fields)] == fields:
        return "prefix_of_candidate"
    if cand and set(fields) == set(cand):
        return "same_fields_other_order"
    if cand and fields and fields[0] in cand:
        return "shares_leading_field"
    return "unrelated"


def _key_text(key) -> str:
    return "{ " + ", ".join(f"{f}: {json.dumps(d) if isinstance(d, str) else d}" for f, d in key) + " }"


def _cand_text(cand: list[str], fields: dict) -> str:
    parts = []
    for f in cand:
        role = "E" if f in fields["equality"] else "S" if f in fields["sort"] else "R"
        parts.append(f"{f}: 1  /* {role} */" if role != "S" else f"{f}: <sort direction>  /* S */")
    return "{ " + ", ".join(parts) + " }"


def review_query(op: dict, indexes: list[dict] | None, decision: dict | None = None) -> dict:
    fields = query_fields(op.get("sample_query_shape"))
    cand = candidate_key(fields)
    plans = plan_keys(op.get("plan_summary"))
    plan = {"summary": op.get("plan_summary"), "index_keys": plans,
            "collscan": "COLLSCAN" in str(op.get("plan_summary") or "").upper(),
            "in_memory_sort_ops": op.get("sort_stage_count") or 0}
    item = {"namespace": op.get("namespace"), "query_hash": op.get("query_hash"), "count": op.get("count"),
            "priority": (decision or {}).get("priority"), "rule": (decision or {}).get("rule"),
            "query": fields, "plan": plan,
            "candidate_key": _cand_text(cand, fields) if cand else None,
            "read_preference": op.get("read_preferences") or {}, "node_states": op.get("node_states") or {},
            "node_state_sources": op.get("node_state_sources") or []}
    if decision and decision.get("evidence_metrics"):
        rp = re.search(r"Read preference:[^;|]*", decision["evidence_metrics"])
        if rp:
            item["read_preference_text"] = rp.group(0).strip()
    if indexes is None:
        item.update(verdict="no_index_inventory", existing_indexes=[], index_count=None,
                    advice="Index definitions were not collected for this node: candidate from the query shape "
                           "only; the existing indexes were not checked.")
        return item
    rows, matching, replaceable, reorder = [], [], [], []
    for idx in indexes[:MAX_INDEXES]:
        fields_of = [f for f, _ in idx["key"]]
        relation = _relation(fields_of, cand)
        protected = _protected(idx)
        row = {"name": idx["name"], "key": _key_text(idx["key"]), "relation": relation,
               **({"used_by_plan": True} if fields_of in plans else {}),
               **{k: idx[k] for k in ("unique", "sparse", "hidden", "ttl_seconds", "ops", "since", "size_bytes")
                  if k in idx},
               **({"partial": True} if idx.get("partial") is not None else {}),
               **({"collation": True} if idx.get("collation") is not None else {})}
        if protected:
            row["protected"] = protected
        rows.append(row)
        if relation == "matches_candidate":
            matching.append(idx["name"])
        elif relation == "prefix_of_candidate" and not protected:
            replaceable.append(idx["name"])
        elif relation == "same_fields_other_order" and not protected:
            reorder.append(idx["name"])
    item["existing_indexes"] = rows
    item["index_count"] = len(indexes)
    item["unused_on_this_node"] = [r["name"] for r in rows if r.get("ops") == 0 and not r.get("protected")]
    if not cand:
        item["verdict"] = "no_indexable_predicate"
        item["advice"] = ("No filter or sort field in the query shape: an index cannot reduce the scan; reduce the "
                          "documents read (filter, limit) or the frequency.")
    elif matching:
        item["verdict"] = "existing_index_matches"
        item["advice"] = (f"Existing index {', '.join(matching)} already has the ESR key order: do not add an index; "
                          "check with explain('executionStats') why the plan used "
                          f"{plan['summary'] or 'another plan'} (plan cache, collation, type mismatch, $or, hint).")
    elif replaceable:
        item["verdict"] = "extend_existing_index"
        item["replaces"] = replaceable
        item["advice"] = (f"Create {item['candidate_key']} as a replacement of {', '.join(replaceable)} (its key is a "
                          "prefix of the candidate, so the candidate serves its queries): create, hide the old index, "
                          "check latency and $indexStats, then drop it. Net index count unchanged.")
    else:
        item["verdict"] = "new_index_candidate"
        item["advice"] = (f"Candidate {item['candidate_key']} for testing with explain('executionStats')."
                          + (f" Same fields as {', '.join(reorder)} in another order: replace it only if no other "
                             "query relies on its order." if reorder else ""))
    if item["index_count"] is not None and item["index_count"] >= INDEX_COUNT_WARN:
        item["advice"] += (f" The collection already has {item['index_count']} indexes (more than {INDEX_COUNT_WARN} "
                           "raises write cost and memory): replace one before adding.")
    return item


def build(extraction: dict, decisions: dict, inventory: dict, inventory_meta: dict | None,
          max_queries: int = MAX_QUERIES) -> dict:
    """The index_review document for one node."""
    ops = (extraction.get("slow") or {}).get("operations") or extraction.get("slow_operations") or []
    by_key = {}
    for d in decisions.get("slow_operations", []) or []:
        by_key[(d.get("namespace"), d.get("plan_summary"), d.get("query_hash"))] = d
    picked = []
    for op in ops:
        if not isinstance(op, dict):
            continue
        d = by_key.get((op.get("namespace"), op.get("plan_summary"), op.get("query_hash")))
        if d is not None and d.get("placement") in ("analysis_only", "appendix_only"):
            continue
        if "$changeStream" in json.dumps(op.get("sample_query_shape"), default=str):
            continue
        ns = str(op.get("namespace") or "")
        if not ns or ns.startswith(("admin.", "config.", "local.")) or ".system." in ns:
            continue
        dur = op.get("duration_ms") if isinstance(op.get("duration_ms"), dict) else {}
        work = (_num(dur.get("avg")) or 0) * (_num(op.get("count")) or 0)
        rank = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}.get((d or {}).get("priority"), 4)
        picked.append((rank, -work, op, d))
    picked.sort(key=lambda t: (t[0], t[1]))
    reviews = []
    have = bool(inventory)
    for _, _, op, d in picked[:max_queries]:
        idx = inventory.get(op.get("namespace")) if have else None
        if have and idx is None:
            idx = []  # inventory collected but the namespace has no secondary index listed
        reviews.append(review_query(op, idx, d))
    return {"inventory": inventory_meta or {"status": "not_collected"},
            "rules": "skills/mongodb-query-optimizer/references/log-diagnostic-pipeline.md",
            "index_stats_scope": "ops/since are $indexStats of THIS node since its last restart or index "
                                 "creation; an index used only on other members shows 0 here.",
            "queries": reviews, "queries_not_reviewed": max(0, len(picked) - max_queries)}


def document(store, layout, log_date, host_dir, log_name, extraction, decisions, config) -> dict | None:
    if not config.get("index_review_enabled", True):
        return None
    inventory, meta = read_inventory(store, layout, log_date, host_dir, log_name,
                                     int(config.get("index_review_lookback_days", 7)))
    doc = build(extraction, decisions, inventory, meta)
    verdicts: dict[str, int] = {}
    for q in doc["queries"]:
        verdicts[q["verdict"]] = verdicts.get(q["verdict"], 0) + 1
    logger.info("Index review node=%s inventory=%s namespaces=%d queries=%d verdicts=%s", host_dir,
                (meta or {}).get("date", "not_collected"), len(inventory), len(doc["queries"]), verdicts)
    return doc
