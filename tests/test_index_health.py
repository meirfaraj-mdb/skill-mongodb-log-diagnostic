"""Index health: per-node redundant/unused sections, cluster-wide aggregation and P2/P3 rules."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent import index_health as ih  # noqa: E402
from agent import notifications as n  # noqa: E402
from agent.common import Layout  # noqa: E402

LAYOUT = Layout("atlas-logs")
NODES = ["shard-00-00", "shard-00-01", "shard-00-02"]
NS = "appdb.orders"
NODE_REPORT = """# MongoDB Log Diagnostic — Issues and Resolution

## 1. Executive summary

CPU saturation.

## 3. Prioritized findings

| Priority | Finding | Evidence | Impact | Recommended resolution | Confidence |
|---|---|---|---|---|---|
| **P0** | CPU saturation | 100% | latency | batch updates | High |

## 9. Important limitations

None.

## APPENDIX

### APPENDIX 1 — graphs
"""
SUMMARY = """# Cluster summary

## Executive summary

- CPU risk.

## Prioritized findings

| Priority | Key | Finding | Nodes | Evidence | Impact | Recommended action | Confidence |
|---|---|---|---|---|---|---|---|
| P0 | cpu-saturation | CPU saturation on primary | shard-00-00 | 100% | latency | Batch updates | High |
| P3 | slow-a1b2c3d4 | Slow query hash A1B2C3D4 | shard-00-00 | 426 ops | minor | Review index order | High |

## Recommended execution order

1. Batch updates.
"""


class Store:
    def __init__(self, items=None):
        self.items = dict(items or {})

    def exists(self, key): return key in self.items
    def get_text(self, key): return self.items[key]
    def uri(self, key): return "mock://" + key
    def put_text(self, key, value, content_type):
        self.items[key] = value
        return self.uri(key)


def idx(name, key, ops=0, since="2026-10-01T00:00:00Z", **kw):
    out = {"name": name, "key": key, "size_bytes": 4 * 1024 ** 2, **kw}
    if ops is not None:
        out["accesses"] = {"ops": ops, "since": since}
    return out


def stats(node, ops_a=0, since="2026-10-01T00:00:00Z", extra=None, error=None, day="2026-11-05"):
    if error:
        return {"node": node, "error": error}
    return {"node": node, "collected_at": f"{day}T22:00:00Z", "collections": [{
        "ns": NS, "shard_key": None, "indexes": [
            idx("_id_", {"_id": 1}, ops=0),
            idx("refId_1", {"refId": 1}, ops=ops_a, since=since),            # redundant (+ unused)
            idx("refId_1_tenantId_1", {"refId": 1, "tenantId": 1}, ops=900),  # covering
            idx("tags_1", {"tags": 1}, ops=0, since=since),                # unused only
            idx("externalRef_1", {"externalRef": 1}, ops=0, unique=True),             # unique: excluded
            idx("CreatedAt_1", {"CreatedAt": 1}, ops=0, expireAfterSeconds=86400),  # TTL: excluded
        ] + (extra or [])}]}


def store_for(day, per_node, summary=SUMMARY, state=None):
    items = {LAYOUT.cluster_report(day, "manifest.json"): json.dumps(
        {"reports": [{"node": node, "log_name": "mongod"} for node in NODES]}),
        LAYOUT.cluster_report(day, "cluster-summary.md"): summary}
    for node in NODES:
        items[LAYOUT.report(day, node, "mongod", "report.md")] = NODE_REPORT
        if per_node.get(node) is not None:
            items[LAYOUT.report(day, node, "mongod", ih.STATS_FILE)] = json.dumps(per_node[node])
    store = Store(items)
    if state is not None:
        store.items.update(state)
    return store


CFG = {"prefix": "atlas-logs", "cluster_name": "Cluster0", "environment": "production"}


def items_of(result, kind):
    return {i["name"]: i for i in result["items"] if i["type"] == kind}


class RuleTest(unittest.TestCase):
    def test_prefix_rules(self):
        a = ih.normalize_index(idx("a", {"a": 1}))
        ab = ih.normalize_index(idx("ab", {"a": 1, "b": 1}))
        rev = ih.normalize_index(idx("ab_rev", {"a": -1, "b": -1}))
        mixed = ih.normalize_index(idx("a_desc", {"a": -1}))
        self.assertTrue(ih.covered_by(a, ab))
        self.assertTrue(ih.covered_by(mixed, ab))  # a single-field index scans either direction
        self.assertTrue(ih.covered_by(a, rev))
        self.assertFalse(ih.covered_by(ab, a))
        self.assertFalse(ih.covered_by(ih.normalize_index(idx("ba", {"b": 1})), ab))
        self.assertFalse(ih.covered_by(a, ih.normalize_index(idx("ab_p", {"a": 1, "b": 1},
                                                                  partialFilterExpression={"b": {"$gt": 0}}))))
        self.assertFalse(ih.covered_by(a, ih.normalize_index(idx("ab_h", {"a": 1, "b": 1}, hidden=True))))
        self.assertFalse(ih.covered_by(ih.normalize_index(idx("ab2", {"a": 1, "b": -1})),
                                       ih.normalize_index(idx("abc", {"a": 1, "b": 1, "c": 1}))))

    def test_extended_json_and_key_order(self):
        i = ih.normalize_index({"name": "x", "key": [["b", {"$numberInt": "1"}], ["a", -1]],
                                "accesses": {"ops": {"$numberLong": "0"}, "since": {"$date": "2026-10-01T00:00:00Z"}}})
        self.assertEqual(i["key"], [("b", 1), ("a", -1)])
        self.assertEqual(i["ops"], 0)
        self.assertEqual(ih._iso(i["since"]), "2026-10-01T00:00:00Z")


class ClusterTest(unittest.TestCase):
    def test_unused_age_drives_p3_then_p2(self):
        day = "2026-11-05"
        cases = {"2026-10-30T00:00:00Z": None,  # 6 d 22 h at collection time: not yet a week
                 "2026-10-29T00:00:00Z": "P3", "2026-10-05T00:00:00Z": "P2", "2026-10-06T00:00:00Z": "P3"}
        for since, expected in cases.items():
            store = store_for(day, {nd: stats(nd, since=since) for nd in NODES})
            res = ih.run(CFG, day, store=store)
            self.assertEqual(items_of(res, "unused")["tags_1"]["priority"], expected, since)

    def test_boundaries_seven_and_thirty_days(self):
        s = ih.settings(CFG)
        for days, expected in ((6, None), (7, "P3"), (30, "P3"), (31, "P2")):
            node = {"node": "x", "ok": True, "redundant": [], "unused": [
                {"ident": "a|b", "ns": "a.c", "name": "b", "key": [("b", 1)], "days": days, "hidden": False,
                 "size": None, "unused_since": "2026-01-01T00:00:00Z", "basis": "counters", "node": "x"}]}
            col = {"a.c": {"indexes": [{"name": "b", "ops": 0}]}}
            agg = ih.aggregate([node], {"x": {"collections": col}}, {}, "2026-11-05", s)
            self.assertEqual(agg["items"][0]["priority"], expected, days)

    def test_index_used_on_one_node_is_not_cluster_unused(self):
        day = "2026-11-05"
        per = {nd: stats(nd) for nd in NODES}
        per["shard-00-02"]["collections"][0]["indexes"][3]["accesses"]["ops"] = 12  # tags_1 used on a secondary
        res = ih.run(CFG, day, store=(store := store_for(day, per)))
        item = items_of(res, "unused")["tags_1"]
        self.assertIsNone(item["priority"])
        self.assertIn("2/3 nodes only", item["pending"])
        node2 = store.items[LAYOUT.report(day, "shard-00-02", "mongod", "report.md")]
        node0 = store.items[LAYOUT.report(day, "shard-00-00", "mongod", "report.md")]
        self.assertNotIn("`tags_1`", node2.split("## Unused indexes")[1])
        self.assertIn("`tags_1`", node0.split("## Unused indexes")[1])

    def test_redundant_needs_one_week_on_all_nodes(self):
        store = None
        prios = {}
        for offset in range(0, 9):
            day = f"2026-11-{1 + offset:02d}"
            per = {nd: stats(nd, ops_a=50, day=day) for nd in NODES}  # used, but covered by a compound index
            prev = {k: v for k, v in (store.items.items() if store else []) if "/index-health/" in k}
            store = store_for(day, per, state=prev)
            prios[day] = items_of(ih.run(CFG, day, store=store), "redundant")["refId_1"]["priority"]
        self.assertIsNone(prios["2026-11-07"])
        self.assertEqual(prios["2026-11-08"], "P2")  # first seen 11-01, 7 days later
        self.assertEqual(prios["2026-11-09"], "P2")

    def test_missing_node_withholds_priorities(self):
        day = "2026-11-05"
        per = {nd: stats(nd) for nd in NODES[:2]}
        per[NODES[2]] = stats(NODES[2], error="OperationFailure: not authorized on admin to execute indexStats")
        store = store_for(day, per)
        res = ih.run(CFG, day, store=store)
        self.assertEqual(res["status"], "partial")
        self.assertTrue(all(i["priority"] is None for i in res["items"]))
        report = store.items[LAYOUT.report(day, NODES[2], "mongod", "report.md")]
        self.assertIn("not authorized", report)
        summary = store.items[LAYOUT.cluster_report(day, "cluster-summary.md")]
        self.assertIn("priorities withheld", summary)
        self.assertNotIn("unused-index-", summary)

    def test_ledger_keeps_age_across_restart(self):
        old = store_for("2026-11-01", {nd: stats(nd, since="2026-09-01T00:00:00Z", day="2026-11-01") for nd in NODES})
        ih.run(CFG, "2026-11-01", store=old)
        state = {k: v for k, v in old.items.items() if "/index-health/" in k}
        restarted = {nd: stats(nd, since="2026-11-04T00:00:00Z") for nd in NODES}  # counters reset 11-04
        res = ih.run(CFG, "2026-11-05", store=store_for("2026-11-05", restarted, state=state))
        item = items_of(res, "unused")["tags_1"]
        self.assertEqual(item["priority"], "P2")
        self.assertEqual(item["confidence"], "Medium")
        fresh = ih.run(CFG, "2026-11-05", store=store_for("2026-11-05", restarted))
        self.assertIsNone(items_of(fresh, "unused")["tags_1"]["priority"])

    def test_exclusions(self):
        res = ih.run(CFG, "2026-11-05", store=store_for("2026-11-05", {nd: stats(nd) for nd in NODES}))
        names = {i["name"] for i in res["items"]}
        self.assertNotIn("_id_", names)
        self.assertNotIn("externalRef_1", names)
        self.assertNotIn("CreatedAt_1", names)
        self.assertNotIn("refId_1_tenantId_1", names)


class RenderTest(unittest.TestCase):
    def run_day(self, summary=SUMMARY):
        day = "2026-11-05"
        store = store_for(day, {nd: stats(nd) for nd in NODES}, summary=summary)
        ih.run(CFG, day, store=store)
        return store, day

    def test_node_sections_before_appendix_and_idempotent(self):
        store, day = self.run_day()
        key = LAYOUT.report(day, NODES[0], "mongod", "report.md")
        text = store.items[key]
        self.assertLess(text.index("## Redundant indexes"), text.index("## Unused indexes"))
        self.assertLess(text.index("## Unused indexes"), text.index("## APPENDIX"))
        self.assertIn("| `appdb.orders` | `refId_1` | `{ refId: 1 }` | `refId_1_tenantId_1`", text)
        again = ih.apply_node_sections(text, ih.node_sections(
            ih.analyze_node(ih.load_node(stats(NODES[0]), NODES[0]), ih._when("2026-11-05T23:00:00Z"), {},
                            ih.settings(CFG)), ih.settings(CFG)))
        self.assertEqual(again, text)
        self.assertEqual(n.parse_findings(text, "r")[0]["finding"], "CPU saturation")  # node table untouched
        self.assertEqual(len(n.parse_findings(text, "r")), 1)

    def test_sections_replaced_when_editor_dropped_markers(self):
        store, day = self.run_day()
        key = LAYOUT.report(day, NODES[0], "mongod", "report.md")
        edited = store.items[key].replace(ih.NODE_BEGIN + "\n", "").replace(ih.NODE_END + "\n", "")
        edited = edited.replace("- **", "* **")  # reformatted by a Markdown editor
        store.items[key] = edited
        ih.run(CFG, day, store=store)
        text = store.items[key]
        self.assertEqual((text.count("## Redundant indexes"), text.count("## Unused indexes")), (1, 1))
        self.assertEqual(text.count(ih.NODE_BEGIN), 1)
        self.assertIn("## APPENDIX", text)
        skey = LAYOUT.cluster_report(day, "cluster-summary.md")
        store.items[skey] = store.items[skey].replace(ih.CLUSTER_BEGIN + "\n", "").replace(ih.CLUSTER_END + "\n", "")
        ih.run(CFG, day, store=store)
        self.assertEqual(store.items[skey].count("## Index health (cluster-wide)"), 1)

    def test_summary_rows_sorted_and_rerun_safe(self):
        store, day = self.run_day()
        key = LAYOUT.cluster_report(day, "cluster-summary.md")
        text = store.items[key]
        found = n.parse_findings(text, "cluster-summary.md")
        self.assertEqual([f["priority"] for f in found], ["P0", "P2", "P2", "P3"])  # P2 rows before the P3 row
        self.assertEqual({f["key"] for f in found if f["key"].startswith(ih.KEY_PREFIXES)}, {
            "unused-index-appdb.orders-refid_1",
            "unused-index-appdb.orders-tags_1"})
        self.assertIn("| Pending: seen for 0 of 7 days | Redundant |", text)  # redundancy needs a week first
        self.assertGreater(text.index("## Index health (cluster-wide)"), text.index("## Recommended execution order"))
        ih.run(CFG, day, store=store)
        self.assertEqual(store.items[key], text)

    def test_summary_without_table_gets_one(self):
        store, day = self.run_day(summary="# Cluster summary\n\n## Executive summary\n\nQuiet day.\n\n## Scope\n\nx\n")
        text = store.items[LAYOUT.cluster_report(day, "cluster-summary.md")]
        self.assertLess(text.index("## Prioritized findings"), text.index("## Scope"))
        self.assertEqual(len(n.parse_findings(text, "s")), 2)
        ih.run(CFG, day, store=store)
        self.assertEqual(store.items[LAYOUT.cluster_report(day, "cluster-summary.md")], text)


class NotificationTest(unittest.TestCase):
    def test_escalation_keeps_fingerprint(self):
        p3 = {"priority": "P3", "key": "unused-index-db.c-a_1", "finding": "Unused index `a_1` on `db.c` for 8 days",
              "evidence": "0 ops on 3/3 nodes since 2026-10-28 deadbeef"}
        p2 = dict(p3, priority="P2", finding="Unused index `a_1` on `db.c` for 40 days")
        self.assertEqual(n.issue_identity(p3), ("index", "unused-index-db.c-a_1"))
        self.assertEqual(n.fingerprint(p3, "production", "Cluster0"), n.fingerprint(p2, "production", "Cluster0"))

    def test_index_only_summary_still_falls_back_to_node_reports(self):
        day = "2026-11-05"
        store = store_for(day, {nd: stats(nd) for nd in NODES},
                          summary="# Cluster summary\n\n## Executive summary\n\nQuiet.\n")
        ih.run(CFG, day, store=store)
        manifest = json.loads(store.items[LAYOUT.cluster_report(day, "manifest.json")])
        manifest["cluster_summary_source"] = "extract"
        store.items[LAYOUT.cluster_report(day, "manifest.json")] = json.dumps(manifest)
        found, used = n.collect_findings(store, LAYOUT, day, n.settings(CFG))
        self.assertEqual(used[0], "cluster-summary.md")
        self.assertIn("P0", [f["priority"] for f in found])  # node report P0 still reaches Jira
        self.assertEqual(sum(f["key"].startswith("unused-index-") for f in found), 2)

    def test_disabled_and_auto_skip(self):
        self.assertEqual(ih.run({**CFG, "index_health": "off"}, "2026-11-05", store=Store())["status"], "disabled")
        store = store_for("2026-11-05", {})
        self.assertEqual(ih.run(CFG, "2026-11-05", store=store)["status"], "skipped")
        on = ih.run({**CFG, "index_health": "on"}, "2026-11-05", store=store)
        self.assertEqual(on["status"], "partial")
        self.assertIn("index-stats.json missing", store.items[LAYOUT.report("2026-11-05", NODES[0], "mongod", "report.md")])


class CollectorTest(unittest.TestCase):
    def test_collect_with_fake_client(self):
        class Coll:
            def aggregate(self, pipeline):
                if "$indexStats" in pipeline[0]:
                    return [{"name": "_id_", "accesses": {"ops": 3, "since": "2026-10-01T00:00:00Z"}},
                            {"name": "a_1", "accesses": {"ops": 0, "since": "2026-10-01T00:00:00Z"}}]
                return [{"storageStats": {"indexSizes": {"_id_": 10, "a_1": 20}}}]

            def list_indexes(self):
                return [{"name": "_id_", "key": {"_id": 1}}, {"name": "a_1", "key": {"a": 1}, "sparse": True}]

        class Db:
            def __getitem__(self, name): return Coll()
            def list_collections(self, filter=None): return [{"name": "orders"}, {"name": "system.views"}]

        class Cache:
            def find(self, *a): return [{"_id": "shop.orders", "key": {"a": 1}}]

        class Client:
            def list_database_names(self): return ["admin", "shop"]
            def __getitem__(self, name): return {"cache.collections": Cache()} if name == "config" else Db()

        out = ih.collect(Client(), "node-0")
        self.assertEqual([c["ns"] for c in out["collections"]], ["shop.orders"])
        col = out["collections"][0]
        self.assertEqual(col["shard_key"], {"a": 1})
        self.assertEqual(col["indexes"][1]["accesses"]["ops"], 0)
        self.assertEqual(col["indexes"][1]["size_bytes"], 20)
        node = ih.analyze_node(ih.load_node(out, "node-0"), ih._when("2026-11-05T00:00:00Z"), {}, ih.settings(CFG))
        self.assertEqual(node["unused"], [])  # shard-key index excluded


if __name__ == "__main__":
    unittest.main()
