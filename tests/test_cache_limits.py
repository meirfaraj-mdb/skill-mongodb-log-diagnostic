"""No-network tests: WiredTiger cache versus its three eviction triggers (Atlas ratios and FTDC)."""
import importlib.util
import json
import struct
import sys
import tempfile
import unittest
import zlib
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import jira_documents as jd, metrics_catalog, priority_rules as pr  # noqa: E402
from agent import resource_investigation as ri, track  # noqa: E402
from tests.test_metrics_graphs import measurement  # noqa: E402

SCRIPTS = ROOT / "skills/mongodb-log-diagnostic/scripts"
GB = 1024 ** 3


def payload(granularity="PT5M", **series):
    return {"window": {"granularity": granularity},
            "data": [{"measurements": [measurement(k, "PERCENT", v) for k, v in series.items()]}]}


def ftdc(minute="01H05", **values):
    return {"ftdc": {"cache": {"occurrence_timestamps": {"20261027": [{minute: values}]}}}}


def cache(metrics, extract=None, config=None):
    return ri.analyze(metrics, extract or {}, config or {})["cache"]


class Limits(unittest.TestCase):
    def test_boundaries_of_each_limit(self):
        for name, key, near, limit in (("CACHE_FILL_RATIO", "fill", 90, 95), ("DIRTY_FILL_RATIO", "dirty", 15, 20)):
            for value, expected in ((near - 0.1, "ok"), (near, "near_limit"), (limit - 0.1, "near_limit"),
                                    (limit, "limit_reached")):
                with self.subTest(name=name, value=value):
                    self.assertEqual(cache(payload(**{name: [1, value, 1]}))["limits"][key]["status"], expected)
        for value, expected in ((7.4, "ok"), (7.5, "near_limit"), (10, "limit_reached")):
            self.assertEqual(cache({}, ftdc(updates=value))["limits"]["updates"]["status"], expected)

    def test_80_percent_fill_is_normal(self):
        self.assertEqual(cache(payload(CACHE_FILL_RATIO=[80] * 5, DIRTY_FILL_RATIO=[3] * 5))["level"], "ok")

    def test_updates_without_ftdc_is_not_measured_and_said_so(self):
        analysis = ri.analyze(payload(CACHE_FILL_RATIO=[80], DIRTY_FILL_RATIO=[3]), {}, {})
        self.assertEqual(analysis["cache"]["limits_not_evaluated"], ["updates"])
        self.assertIn("Updates: not measured", ri.render_markdown(analysis))

    def test_episode_window_and_correlation_shape(self):
        entry = cache(payload(DIRTY_FILL_RATIO=[2, 16, 21, 3, 17]))["limits"]["dirty"]
        span = lambda name: [(e["start_utc"][11:16], e["end_utc"][11:16]) for e in entry[name]]  # noqa: E731
        self.assertEqual((span("episodes"), span("near_episodes")), ([("00:10", "00:15")], [("00:20", "00:25")]))
        self.assertEqual((entry["samples_near_or_over"], entry["samples_at_or_over_limit"]), (3, 1))
        self.assertIn("slow_operations", entry["episodes"][0]["correlated"])

    def test_dirty_ratio_derived_from_bytes_only_with_a_known_cache_size(self):
        known = payload(CACHE_FILL_RATIO=[50], CACHE_USED_BYTES=[4 * GB], CACHE_DIRTY_BYTES=[1.36 * GB])
        self.assertEqual(cache(known)["limits"]["dirty"]["max_percent"], 17.0)
        unknown = payload(CACHE_USED_BYTES=[4 * GB], CACHE_DIRTY_BYTES=[1.36 * GB])
        self.assertEqual(cache(unknown)["status"], "no_data")

    def test_ftdc_peak_hidden_by_the_atlas_average_wins(self):
        entry = cache(payload(DIRTY_FILL_RATIO=[5, 6]), ftdc(dirty=19))["limits"]["dirty"]
        self.assertEqual((entry["status"], entry["max_percent"]), ("near_limit", 19.0))
        self.assertIn("FTDC", entry["source"])

    def test_custom_thresholds(self):
        config = {"resource_thresholds": {"cache_dirty_limit_percent": 30, "cache_dirty_near_percent": 25}}
        self.assertEqual(cache(payload(DIRTY_FILL_RATIO=[21]), config=config)["limits"]["dirty"]["status"], "ok")

    def test_limit_reached_triggers_and_near_does_not(self):
        reached = ri.analyze(payload(CACHE_FILL_RATIO=[96] * 5), {}, {})
        self.assertEqual((reached["cache"]["status"], reached["triggered"]), ("triggered", ["cache"]))
        self.assertEqual(len(ri.episode_windows(reached)), 1)  # occurrences of the window are kept for the report
        near = ri.analyze(payload(CACHE_FILL_RATIO=[92] * 5), {}, {})
        self.assertEqual((near["cache"]["status"], near["cache"]["level"], near["triggered"]),
                         ("not_triggered", "near_limit", []))
        self.assertEqual(ri.episode_windows(near), [])

    def test_hourly_data_carries_the_caveat(self):
        analysis = ri.analyze(payload("PT1H", CACHE_FILL_RATIO=[80]), {}, {})
        self.assertTrue(any(n.startswith("Cache:") for n in analysis["notes"]))

    def test_ratios_are_requested_even_when_not_graphed(self):
        plan = metrics_catalog.plan_measurement_requests({"metrics_graph_groups": ["MEMORY"]}, ri.INVESTIGATION_METRICS)
        self.assertTrue({"CACHE_FILL_RATIO", "DIRTY_FILL_RATIO"} <= {m for b in plan["batches"] for m in b})

    def test_computed_section_replaces_the_model_one(self):
        analysis = ri.analyze(payload(DIRTY_FILL_RATIO=[21]), {}, {})
        report = ("# R\n\n## High resource usage investigation\n\n### C — Disk\n\nfine\n\n### D — Cache\n\nall healthy\n\n"
                  "## Appendix\n\nend\n")
        ok = ri.set_cache_section(report, ri.analyze(payload(DIRTY_FILL_RATIO=[3]), {}, {}))
        self.assertNotIn("all healthy", ok)
        fixed = ri.set_cache_section(report.replace("all healthy", "Caused by the nightly load."), analysis)
        self.assertLess(fixed.index("**limit reached**"), fixed.index("Caused by the nightly load."))
        self.assertEqual(fixed.count("### D — Cache"), 1)
        self.assertLess(fixed.index("**limit reached**"), fixed.index("## Appendix"))
        self.assertIn("fine", fixed)
        self.assertEqual(ri.set_cache_section(fixed, analysis), fixed)


def bson(items):
    """BSON of {key: dict | int (int64) | datetime | bytes}."""
    body = b""
    for key, value in items.items():
        name = key.encode() + b"\0"
        if isinstance(value, dict):
            body += b"\x03" + name + bson(value)
        elif isinstance(value, datetime):
            body += b"\x09" + name + struct.pack("<q", int(value.timestamp() * 1000))
        elif isinstance(value, bytes):
            body += b"\x05" + name + struct.pack("<i", len(value)) + b"\0" + value
        else:
            body += b"\x12" + name + struct.pack("<q", value)
    return struct.pack("<i", len(body) + 5) + body + b"\0"


def varint(value):
    out = b""
    while value > 127:
        out, value = out + bytes([value & 127 | 128]), value >> 7
    return out + bytes([value])


def binary_ftdc(samples):
    """One type-1 chunk (as mongod writes it) of [(datetime, max, used, dirty, updates)]."""
    first = {"start": samples[0][0], "serverStatus": {"wiredTiger": {"cache": dict(zip(
        ("maximum bytes configured", "bytes currently in the cache", "tracked dirty bytes in the cache",
         "bytes allocated for updates"), samples[0][1:]))}}}
    raw = bson(first) + struct.pack("<II", 5, len(samples) - 1)
    for column in zip(*[(int(s[0].timestamp() * 1000), *s[1:]) for s in samples]):
        for before, after in zip(column, column[1:]):
            delta = (after - before) % 2 ** 64
            raw += varint(delta) if delta else varint(0) + varint(0)
    return bson({"_id": samples[0][0], "type": 1, "data": struct.pack("<I", len(raw)) + zlib.compress(raw)})


def operation(namespace, query_hash, plan="IXSCAN { a: 1 }", at="00:12:00.00", **detail):
    return {"namespace": namespace, "query_hash": query_hash, "plan_summary": plan, "count": 1,
            "collscan_count": int(plan == "COLLSCAN"),
            "occurrence_timestamps": {"20261027": [{at: {"duration_ms": 900, **detail}}]}}


READER = operation("shop.orders", "AAAA1111", "COLLSCAN", cpuNanos=9e9, docs_examined=5_000_000,
                   storage={"data": {"bytesRead": 8e9, "bytesWritten": 3e9}})
WRITER = operation("shop.events", "BBBB2222", nModified=40_000, keysInserted=80_000)


class Investigation(unittest.TestCase):
    """Limit reached: P0, correlated operations and probable cause, like CPU, memory and disk."""

    def analyse(self, name="DIRTY_FILL_RATIO", value=21, operations=(READER, WRITER), top=10):
        return ri.analyze(payload(**{name: [2, 2, value, 2]}), {"slow": {"operations": list(operations)}},
                          {"resource_thresholds": {"top_groups": top}})

    def test_p0_decision_with_the_limit_and_the_window(self):
        rules = pr.load_rules()
        self.assertEqual(rules["rules"]["high_resource_usage"]["resources"]["cache"]["report_keywords"],
                         ri.CACHE_KEYWORDS)
        found = pr.evaluate({}, rules, resources=self.analyse())["high_resource_usage"]
        self.assertEqual([(d["resource"], d["priority"], d["windows"]) for d in found],
                         [("cache", "P0", ["2026-10-27T00:10-00:15 UTC"])])
        self.assertIn("dirty fill peak 21% (limit 20%)", found[0]["reason"])
        self.assertEqual(pr.evaluate({}, rules, resources=self.analyse(value=17))["high_resource_usage"], [])

    def test_priority_is_corrected_on_cache_rows_only(self):
        rules = pr.load_rules()
        decisions = pr.evaluate({}, rules, resources=self.analyse())
        head = "## Prioritized findings\n\n| Priority | Finding | Evidence |\n|---|---|---|\n"
        for before, after in (("| P2 | Cache pressure: dirty fill limit reached | 21% |", "P0"),
                              ("| P1 | WiredTiger cache dirty limit reached | 21% |", "P0"),
                              ("| P1 | cache-n0 | Cache pressure: dirty fill limit reached | n0 | 21% |", "P0"),
                              ("| P1 | lag-n1 | Replication lag 90 s | n1 | dirty fill peak 21% |", "P1"),
                              ("| P1 | Replication lag on n1 | dirty fill peak 21% |", "P1"),
                              ("| P1 | Connection storm | 3,000 MB outside the WiredTiger cache, 18% |", "P1"),
                              ("| P2 | High plan cache size | 90% |", "P2")):
            with self.subTest(before=before):
                self.assertIn(f"| {after} |", pr.correct(head + before + "\n", decisions, rules)[0])
        self.assertTrue(pr.audit(head + "| P0 | High CPU usage | dirty fill 21% |", decisions, rules))
        self.assertEqual(pr.audit(head + "| P0 | Cache pressure | 21% |", decisions, rules), [])

    def test_writers_first_for_dirty_and_readers_first_for_fill(self):
        for name, value, key, first in (("DIRTY_FILL_RATIO", 21, "dirty", "BBBB2222"),
                                        ("CACHE_FILL_RATIO", 96, "fill", "AAAA1111")):
            episode = self.analyse(name, value, top=1)["cache"]["limits"][key]["episodes"][0]
            self.assertEqual([s["query_hash"] for s in episode["correlated"]["slow_operations"]], [first])
        self.assertEqual(self.analyse()["cache"]["limits"]["dirty"]["episodes"][0]["correlated"]["slow_operations"][0]
                         ["docs_written_total"], 40_000)

    def test_ticket_has_the_probable_cause(self):
        section = jd.resource_section([("n0", "mongodb")], {("n0", "mongodb"): self.analyse()})
        self.assertIn("|n0|Cache dirty|2026-10-27 00:10 - 00:15 (5 min)|21%|Write-heavy operation on {{shop.events}}",
                      section)
        self.assertIn("smaller batches", section)
        only_reads = jd.resource_section([("n0", "mongodb")], {("n0", "mongodb"): self.analyse(operations=[READER])})
        self.assertIn("no slow write in the window", only_reads)  # a read does not make pages dirty
        self.assertNotIn("shop.orders", only_reads)
        fill = jd.resource_section([("n0", "mongodb")], {("n0", "mongodb"): self.analyse("CACHE_FILL_RATIO", 96)})
        self.assertIn("|Cache fill|", fill)
        self.assertIn("Unindexed scan (COLLSCAN) on {{shop.orders}}", fill)
        self.assertTrue(jd.is_resource_item({"finding": "Cache pressure on n0"}))
        self.assertFalse(jd.is_resource_item({"finding": "Plan cache misses"}))

    def test_track_id(self):
        for title, expected in (("Cache pressure: dirty fill reached 21%", ["cache-pressure"]),
                                ("WiredTiger cache limit reached with high disk reads", ["cache-pressure"]),
                                ("High memory usage 82%, WiredTiger cache 60%", ["high-memory"]),
                                ("High CPU usage with cache pressure", ["high-cpu"]),
                                ("COLLSCAN `AAAA1111` filling the WiredTiger cache", ["AAAA1111"])):
            self.assertEqual(track.ids_of({"finding": title}), expected, title)


class Ftdc(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(SCRIPTS))
        spec = importlib.util.spec_from_file_location("extract_cache", SCRIPTS / "extract_mongodb_log.py")
        cls.ex = importlib.util.module_from_spec(spec)
        sys.modules["extract_cache"] = cls.ex
        spec.loader.exec_module(cls.ex)

    def test_ratios_from_ftdc_reach_the_rule(self):
        def sample(second, fill, dirty, updates):
            return {"timestamp": f"2026-10-27T01:05:{second:02d}Z", "serverStatus": {
                "wiredTiger": {"cache": {"maximum bytes configured": 10 * GB, "bytes currently in the cache": fill * GB,
                                         "tracked dirty bytes in the cache": dirty * GB,
                                         "bytes allocated for updates": updates * GB}},
                "spillWiredTiger": {"cache": {"maximum bytes configured": GB, "bytes currently in the cache": GB,
                                              "bytes allocated for updates": GB}}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metrics.json"
            path.write_text(json.dumps([sample(1, 8, 0.5, 0.2), sample(31, 8.2, 1.6, 1.1)]))
            log = [{"timestamp": f"2026-10-27T0{h}:00:00Z"} for h in (1, 2)]  # FTDC is kept inside the log period
            out = self.ex.analyze_ftdc([path], log, 5)
        self.assertEqual({k: v["max_percent"] for k, v in out["cache"]["peaks"].items()},
                         {"fill": 82.0, "dirty": 16.0, "updates": 11.0})
        self.assertEqual({k: e["status"] for k, e in cache({}, {"ftdc": out})["limits"].items()},
                         {"fill": "ok", "dirty": "near_limit", "updates": "limit_reached"})

    def test_binary_chunk_with_values_going_down(self):
        at = lambda minute: datetime(2026, 10, 27, 1, minute, tzinfo=timezone.utc)  # noqa: E731
        chunk = binary_ftdc([(at(5), 10 * GB, 8 * GB, GB, GB // 2), (at(6), 10 * GB, 9 * GB, 2 * GB, GB),
                             (at(7), 10 * GB, 7 * GB, GB // 2, GB // 4)])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metrics.2026-10-27"
            path.write_bytes(chunk)
            out = self.ex.analyze_ftdc([path], [{"timestamp": f"2026-10-27T0{h}:00:00Z"} for h in (1, 2)], 5)
        self.assertEqual(out["files"][0]["decoder_errors"], [])
        self.assertEqual(out["cache"]["occurrence_timestamps"]["20261027"], [
            {"01H05": {"fill": 80.0, "dirty": 10.0, "updates": 5.0}},
            {"01H06": {"fill": 90.0, "dirty": 20.0, "updates": 10.0}},
            {"01H07": {"fill": 70.0, "dirty": 5.0, "updates": 2.5}}])


if __name__ == "__main__":
    unittest.main()
