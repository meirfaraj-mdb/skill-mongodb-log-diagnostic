"""Slow-query index review (agent/index_review.py), read preference / node state (parser 1.12) and the vendored
mongodb-query-optimizer skill in the node-report prompt."""
import gzip
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import index_review as ir  # noqa: E402
from agent import slow_metrics as sm  # noqa: E402

EXTRACTOR = ROOT / "skills/mongodb-log-diagnostic/scripts/extract_mongodb_log.py"


def line(ts, attr, msg="Slow query", c="COMMAND", id_=51803):
    return json.dumps({"t": {"$date": ts}, "s": "I", "c": c, "id": id_, "ctx": "conn1", "msg": msg, "attr": attr})


FIND = {"find": "orders", "filter": {"status": "A", "region": "US", "ts": {"$gt": 5}}, "sort": {"d": -1}, "$db": "shop"}


def slow_find(ts, read_pref=None):
    cmd = dict(FIND)
    if read_pref:
        cmd["$readPreference"] = {"mode": read_pref}
    return line(ts, {"type": "command", "ns": "shop.orders", "appName": "api", "command": cmd,
                     "planSummary": "IXSCAN { status: 1 }", "keysExamined": 5000, "docsExamined": 5000,
                     "nreturned": 10, "queryHash": "ABCD1234", "durationMillis": 300, "hasSortStage": True})


def extract(lines):
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "mongod.log"
        log.write_text("\n".join(lines) + "\n")
        subprocess.run([sys.executable, str(EXTRACTOR), str(log), "--output", str(Path(tmp) / "out")],
                       check=True, capture_output=True)
        return json.loads(gzip.decompress((Path(tmp) / "out/extractionOccurence.json.gz").read_bytes()))


class ExtractorReadPreference(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = extract([
            slow_find("2026-11-05T00:01:00.000+00:00", "secondaryPreferred"),
            slow_find("2026-11-05T00:02:00.000+00:00"),
            line("2026-11-05T01:00:00.000+00:00", {"newState": "PRIMARY", "oldState": "SECONDARY"},
                 msg="Replica set state transition", c="REPL", id_=21358),
            slow_find("2026-11-05T01:05:00.000+00:00"),
            line("2026-11-05T01:06:00.000+00:00", {"type": "update", "ns": "shop.orders", "command": {
                "q": {"_id": 1}, "u": {"$set": {"x": 1}}}, "planSummary": "IDHACK", "keysExamined": 1,
                "docsExamined": 1, "nMatched": 1, "nModified": 1, "durationMillis": 250}, c="WRITE"),
        ])
        cls.ops = {op["plan_summary"]: op for op in cls.payload["slow"]["operations"]}

    def test_version_and_replication(self):
        self.assertEqual(self.payload["metadata"]["parser_version"], "1.13")
        rep = self.payload["replication"]
        self.assertEqual((rep["state_at_start"], rep["state_at_end"]), ("SECONDARY", "PRIMARY"))
        self.assertEqual(rep["transitions"][0]["new_state"], "PRIMARY")

    def test_modes_and_node_state_per_group(self):
        find = self.ops["IXSCAN { status: 1 }"]
        self.assertEqual(find["read_preferences"], {"not_sent": 2, "secondaryPreferred": 1})
        self.assertEqual(find["node_states"], {"SECONDARY": 2, "PRIMARY": 1})
        self.assertEqual(find["node_state_sources"], ["log_transition"])
        self.assertEqual(self.ops["IDHACK"]["read_preferences"], {"write": 1})

    def test_state_inferred_from_client_writes_without_transition(self):
        payload = extract([slow_find("2026-11-05T00:01:00.000+00:00"),
                           line("2026-11-05T00:02:00.000+00:00", {"type": "update", "ns": "shop.orders", "command": {
                               "q": {"_id": 1}, "u": {"$set": {"x": 1}}}, "planSummary": "IDHACK",
                               "durationMillis": 250}, c="WRITE")])
        op = next(o for o in payload["slow"]["operations"] if o["plan_summary"].startswith("IXSCAN"))
        self.assertEqual(op["node_states"], {"PRIMARY": 1})
        self.assertEqual(op["node_state_sources"], ["inferred_client_writes"])
        alone = extract([slow_find("2026-11-05T00:01:00.000+00:00", "secondary")])
        op = alone["slow"]["operations"][0]
        self.assertEqual((op["node_states"], op["node_state_sources"]),
                         ({"SECONDARY": 1}, ["inferred_secondary_reads"]))
        unknown = extract([slow_find("2026-11-05T00:01:00.000+00:00")])["slow"]["operations"][0]
        self.assertEqual(unknown["node_states"], {"UNKNOWN": 1})

    def test_metric_text(self):
        text = sm.read_preference_text(sm.from_group(self.ops["IXSCAN { status: 1 }"]))
        self.assertEqual(text, "Read preference: not sent (primary default) 2, secondaryPreferred 1 — ran on "
                               "SECONDARY 2, PRIMARY 1 (replica-set state transitions in the log)")
        self.assertNotIn(";", text)
        self.assertNotIn("|", text)
        self.assertIn("; Read preference: ", sm.display(sm.from_group(self.ops["IDHACK"])))

    def test_combine_adds_counts(self):
        a = sm.from_group({"count": 2, "read_preferences": {"secondary": 2}, "node_states": {"SECONDARY": 2},
                           "node_state_sources": ["log_transition"]})
        b = sm.from_group({"count": 1, "read_preferences": {"secondary": 1}, "node_states": {"PRIMARY": 1},
                           "node_state_sources": ["inferred_client_writes"]})
        m = sm.combine([a, b])
        self.assertEqual(m["read_preferences"], {"secondary": 3})
        self.assertEqual(m["node_states"], {"SECONDARY": 2, "PRIMARY": 1})


SHAPE = {"find": "?", "filter": {"status": "?", "region": "?", "ts": {"$gt": "?"}}, "sort": {"d": "?"},
         "$readPreference": {"mode": "secondaryPreferred"}}


def op(plan="IXSCAN { status: 1 }", shape=SHAPE):
    return {"namespace": "shop.orders", "query_hash": "ABCD1234", "count": 1200, "plan_summary": plan,
            "sort_stage_count": 1200, "sample_query_shape": shape, "duration_ms": {"avg": 300},
            "read_preferences": {"secondaryPreferred": 1200}, "node_states": {"SECONDARY": 1200}}


def inventory(*indexes, stats=()):
    return ir.load_inventory([
        ("index_definitions", {"collections": [{"namespace": "shop.orders",
                                                "indexes": [{"v": 2, "key": {"_id": 1}, "name": "_id_"}, *indexes]}]}),
        ("index_stats", {"collections": [{"namespace": "shop.orders", "indexes": list(stats)}]})])["shop.orders"]


class QueryFields(unittest.TestCase):
    def test_find_esr(self):
        f = ir.query_fields(SHAPE)
        self.assertEqual((f["equality"], f["sort"], f["range"]), (["status", "region"], ["d"], ["ts"]))
        self.assertEqual(ir.candidate_key(f), ["status", "region", "d", "ts"])

    def test_aggregate_update_and_notes(self):
        f = ir.query_fields({"aggregate": "?", "pipeline": [
            {"$match": {"a": "?", "b": {"$regex": "?"}, "c": {"$in": ["?"]}}}, {"$sort": {"t": "?"}},
            {"$lookup": {"from": "?", "localField": "?", "foreignField": "?", "as": "?"}}]})
        self.assertEqual((f["equality"], f["sort"], f["range"]), (["a", "c"], ["t"], ["b"]))
        self.assertTrue(any("$regex" in n for n in f["notes"]))
        self.assertTrue(any("$lookup" in n for n in f["notes"]))
        self.assertEqual(ir.query_fields({"update": "?", "updates": [{"q": {"k": "?"}, "u": "?"}]})["equality"], ["k"])
        self.assertEqual(ir.query_fields({"q": {"_id": "?"}, "u": "?"})["command"], "update")
        self.assertEqual(ir.plan_keys("IXSCAN { a: 1, b.c: -1 }, IXSCAN { d: 1 }"), [["a", "b.c"], ["d"]])


class Verdicts(unittest.TestCase):
    def test_plan_index_is_a_prefix_so_the_candidate_replaces_it(self):
        r = ir.review_query(op(), inventory({"key": {"status": 1}, "name": "status_1"},
                                            stats=[{"name": "status_1", "key": {"status": 1},
                                                    "accesses": {"ops": 900, "since": "2026-11-01T00:00:00Z"}}]))
        self.assertEqual(r["verdict"], "extend_existing_index")
        self.assertEqual(r["replaces"], ["status_1"])
        row = next(x for x in r["existing_indexes"] if x["name"] == "status_1")
        self.assertEqual((row["relation"], row.get("used_by_plan"), row["ops"]), ("prefix_of_candidate", True, 900))
        self.assertIn("hide the old index", r["advice"])
        self.assertEqual(r["node_states"], {"SECONDARY": 1200})

    def test_existing_index_already_matches(self):
        r = ir.review_query(op(), inventory({"key": {"status": 1, "region": 1, "d": -1, "ts": 1}, "name": "esr"}))
        self.assertEqual(r["verdict"], "existing_index_matches")
        self.assertIn("do not add an index", r["advice"])

    def test_protected_prefix_is_never_replaced(self):
        r = ir.review_query(op(), inventory({"key": {"status": 1}, "name": "status_1", "unique": True},
                                            {"key": {"status": 1, "region": 1}, "name": "p",
                                             "partialFilterExpression": {"x": "?"}}))
        self.assertEqual(r["verdict"], "new_index_candidate")
        self.assertEqual({x["name"]: x.get("protected") for x in r["existing_indexes"]},
                         {"_id_": "_id index", "status_1": "unique", "p": "partial filter"})

    def test_same_fields_other_order_and_unused_and_count(self):
        many = [{"key": {f"f{i}": 1}, "name": f"f{i}_1"} for i in range(20)]
        r = ir.review_query(op(), inventory({"key": {"ts": 1, "d": 1, "region": 1, "status": 1}, "name": "other"},
                                            *many, stats=[{"name": "f0_1", "key": {"f0": 1}, "accesses": {"ops": 0}}]))
        self.assertEqual(r["verdict"], "new_index_candidate")
        self.assertIn("Same fields as other", r["advice"])
        self.assertIn("f0_1", r["unused_on_this_node"])
        self.assertEqual(r["index_count"], 22)
        self.assertIn("replace one before adding", r["advice"])

    def test_no_inventory_and_no_predicate(self):
        self.assertEqual(ir.review_query(op(), None)["verdict"], "no_index_inventory")
        r = ir.review_query(op(plan="COLLSCAN", shape={"find": "?", "filter": {}}), inventory())
        self.assertEqual(r["verdict"], "no_indexable_predicate")

    def test_build_orders_by_priority_and_skips_analysis_only(self):
        extraction = {"slow": {"operations": [
            {**op(), "query_hash": "LOW"}, {**op(), "query_hash": "HIGH"},
            {**op(), "query_hash": "CS", "sample_query_shape": {"aggregate": "?", "pipeline": [{"$changeStream": {}}]}},
            {**op(), "query_hash": "SKIP"}]}}
        decisions = {"slow_operations": [
            {"namespace": "shop.orders", "plan_summary": "IXSCAN { status: 1 }", "query_hash": "HIGH", "priority": "P1",
             "placement": "issues_and_actions",
             "evidence_metrics": "CPU: 1 s total; Read preference: secondaryPreferred 1,200 — ran on SECONDARY 1,200"},
            {"namespace": "shop.orders", "plan_summary": "IXSCAN { status: 1 }", "query_hash": "SKIP",
             "priority": None, "placement": "analysis_only"}]}
        doc = ir.build(extraction, decisions, {"shop.orders": inventory()}, {"date": "2026-11-05", "files": []})
        self.assertEqual([q["query_hash"] for q in doc["queries"]], ["HIGH", "LOW"])
        self.assertEqual(doc["queries"][0]["read_preference_text"],
                         "Read preference: secondaryPreferred 1,200 — ran on SECONDARY 1,200")


class StoreAndPrompt(unittest.TestCase):
    def test_inventory_read_from_the_newest_day(self):
        from agent.common import Layout

        class Store:
            def __init__(self, files):
                self.files = files

            def exists(self, key):
                return key in self.files

            def get_text(self, key):
                return self.files[key]

            def uri(self, key):
                return "gs://b/" + key

        layout = Layout.from_config({"prefix": "p", "cluster_name": "c", "bucket": "b"}) \
            if hasattr(Layout, "from_config") else Layout("p")
        day = layout.index_stats("2026-11-03", "node1")
        store = Store({day: json.dumps({"collections": [{"namespace": "shop.orders", "indexes": [
            {"name": "status_1", "key": {"status": 1}, "accesses": {"ops": 5}}]}]})})
        inv, meta = ir.read_inventory(store, layout, "2026-11-05", "node1", "mongodb", 7)
        self.assertEqual(meta["date"], "2026-11-03")
        self.assertEqual(inv["shop.orders"][0]["ops"], 5)
        self.assertEqual(ir.read_inventory(store, layout, "2026-11-05", "node1", "mongodb", 1), ({}, None))

    def test_optimizer_skill_vendored_and_in_the_prompt(self):
        from agent import report_stage
        base = ROOT / "skills/mongodb-query-optimizer"
        self.assertTrue((base / "SKILL.md").read_text().startswith("---\nname: mongodb-query-optimizer"))
        texts = "\n".join(report_stage._query_optimizer_texts())
        for rel in report_stage.QUERY_OPTIMIZER_REFERENCES:
            self.assertIn(f"=== mongodb-query-optimizer/{rel} ===", texts)
        self.assertIn("Equality → Sort → Range", texts)
        self.assertIn("index_review", texts)


if __name__ == "__main__":
    unittest.main()
