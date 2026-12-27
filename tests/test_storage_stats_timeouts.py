"""Priority rule storage_stats_timeouts: <100 P3, 100-1,000 P2, more than 1,000 P1."""
import subprocess
import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent import priority_rules as pr  # noqa: E402

MSG = "Unable to gather storage statistics for a slow operation due to lock aquire timeout"
NEW_MSG = "Failed to gather storage statistics for slow operation"
RULES = pr.load_rules()


def extraction(count, message=MSG, ids=("20526",)):
    return {"error_scan": {"groups": [{"fingerprint": message.lower(), "count": count, "sample_message": message,
                                       "event_ids": list(ids), "first_seen": "2026-12-01T00:01:00Z",
                                       "last_seen": "2026-12-01T23:00:00Z"}]}}


def decision(ext):
    out = pr.evaluate(ext, RULES)["storage_stats_timeouts"]
    return out[0] if out else None


class BandsTest(unittest.TestCase):
    def test_bands(self):
        for count, want in ((1, "P3"), (99, "P3"), (100, "P2"), (500, "P2"), (750, "P2"), (1000, "P2"),
                            (1001, "P1"), (50000, "P1")):
            with self.subTest(count=count):
                d = decision(extraction(count))
                self.assertEqual((d["priority"], d["placement"]), (want, pr.ISSUES))
                self.assertEqual(d["count"], count)

    def test_matched_by_new_message_and_event_id(self):
        self.assertEqual(decision(extraction(150, NEW_MSG))["priority"], "P2")
        self.assertEqual(decision(extraction(150, "some text", ids=("8457400",)))["priority"], "P2")
        self.assertIsNone(decision(extraction(150, "unrelated warning", ids=("1",))))

    def test_groups_are_summed(self):
        ext = extraction(600)
        ext["error_scan"]["groups"].append({**ext["error_scan"]["groups"][0], "fingerprint": "other", "count": 600,
                                            "sample_message": NEW_MSG})
        d = decision(ext)
        self.assertEqual((d["count"], d["groups"], d["priority"]), (1200, 2, "P1"))

    def test_warning_fingerprint_fallback_for_older_extracts(self):
        ext = {"error_scan": {"groups": []},
               "summary": {"top_message_fingerprints": [{"fingerprint": MSG.lower(), "count": 1500}]}}
        d = decision(ext)
        self.assertEqual((d["priority"], d.get("from_warnings")), ("P1", True))
        both = extraction(40)  # same fingerprint in error_scan: not counted twice
        both["summary"] = {"top_message_fingerprints": [{"fingerprint": MSG.lower(), "count": 40}]}
        self.assertEqual(decision(both)["count"], 40)

    def test_auth_rule_does_not_match(self):
        self.assertEqual(pr.evaluate(extraction(5000, NEW_MSG), RULES)["auth_failures"], [])

    def test_prompt_lists_the_bands(self):
        text = pr.render_prompt(RULES)
        self.assertIn("Rule storage_stats_timeouts:", text)
        self.assertIn("0-99: P3 (issues_and_actions); 100-1,000: P2 (issues_and_actions); "
                      "1,001 or more: P1 (issues_and_actions)", text)


class EnforcementTest(unittest.TestCase):
    ROW = ("| P0 | Storage statistics telemetry timeouts | node-0 | 1,500 'Unable to gather storage statistics' "
           "| lock pressure | find the lock holder | Medium |")

    def test_correct_rewrites_the_priority(self):
        decisions = pr.evaluate(extraction(1500), RULES)
        fixed, changes = pr.correct(self.ROW + "\n", decisions, RULES)
        self.assertTrue(fixed.startswith("| P1 |"), fixed)
        self.assertEqual(len(changes), 1)
        decisions = pr.evaluate(extraction(42), RULES)
        self.assertTrue(pr.correct(self.ROW + "\n", decisions, RULES)[0].startswith("| P3 |"))

    def test_audit_reports_missing_row(self):
        decisions = pr.evaluate(extraction(300), RULES)
        warnings = pr.audit("| P2 | other | x |\n", decisions, RULES)
        self.assertTrue(any("storage_stats_timeouts: no findings row" in w for w in warnings), warnings)

    def test_cluster_merge_keeps_most_severe_node_priority(self):
        nodes = [pr.evaluate(extraction(c), RULES) for c in (50, 1200)]
        merged = pr.merge_decisions(nodes, RULES)["storage_stats_timeouts"]
        self.assertEqual((merged[0]["priority"], merged[0]["count"], merged[0]["node_counts"]), ("P1", 1250, [50, 1200]))


class ExtractorTest(unittest.TestCase):
    def test_warning_line_is_counted_in_error_scan(self):
        script = ROOT / "skills/mongodb-log-diagnostic/scripts/extract_mongodb_log.py"
        line = {"t": {"$date": "2026-12-01T10:00:00.000+00:00"}, "s": "W", "c": "COMMAND", "id": 20526,
                "ctx": "conn1", "msg": MSG, "attr": {"opId": 1}}
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "mongod.log"
            log.write_text("\n".join(json.dumps(line) for _ in range(3)) + "\n")
            out = Path(tmp) / "out"
            subprocess.run([sys.executable, str(script), str(log), "--output", str(out)], check=True,
                           capture_output=True)
            data = json.loads(gzip.decompress((out / "extractionOccurence.json.gz").read_bytes()))
        groups = [g for g in data["error_scan"]["groups"] if "storage statistics" in g["sample_message"].lower()]
        self.assertEqual(groups[0]["count"], 3)
        self.assertEqual(decision(data)["priority"], "P3")


if __name__ == "__main__":
    unittest.main()
