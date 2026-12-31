"""agent.collect: which days are collected for a report, --collect-all, overlap and failures."""
import contextlib
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import collect, extract_stage, observability_stage, providers, resilient_run, skills

ROOT = Path(__file__).resolve().parents[1]
DAYS = [f"2026-12-{d}" for d in range(22, 30)]


class PlanTest(unittest.TestCase):
    def test_only_what_the_report_reads(self):
        steps = {s["day"]: (s["logs"], s["observability"]) for s in collect.plan(DAYS, "2026-12-29", {"cluster_name": "a"})}
        self.assertEqual(steps, {"2026-12-29": (True, "all"), "2026-12-28": (True, ["query_stats"]),
                                 "2026-12-27": (False, ["query_stats"]), "2026-12-22": (True, None)})

    def test_a_project_also_needs_the_metrics_of_the_week(self):
        steps = {s["day"]: (s["logs"], s["observability"]) for s in collect.plan(["2026-12-21", *DAYS], "2026-12-29", {})}
        self.assertEqual(steps, {"2026-12-29": (True, "all"), "2026-12-28": (True, ["metrics", "query_stats"]),
                                 "2026-12-27": (False, ["metrics", "query_stats"]), "2026-12-22": (True, ["metrics"]),
                                 **{f"2026-12-{d}": (False, ["metrics"]) for d in range(23, 27)}})

    def test_history_setting(self):
        for history, expected in ((0, {"2026-12-29"}), (4, {f"2026-12-{d}" for d in range(25, 30)})):
            steps = collect.plan(DAYS, "2026-12-29", {"observability_history_days": history, "cluster_name": "a"})
            self.assertEqual({s["day"] for s in steps if s["observability"]}, expected)

    def test_everything(self):
        steps = collect.plan(DAYS, "2026-12-29", {}, everything=True)
        self.assertEqual([s["day"] for s in steps], DAYS[::-1])
        self.assertTrue(all(s["logs"] and s["observability"] == "all" for s in steps))

    def test_single_day_is_complete(self):
        self.assertEqual(collect.plan(["2026-12-29"], "2026-12-29", {}),
                         [{"day": "2026-12-29", "logs": True, "observability": "all"}])


class RunTest(unittest.TestCase):
    def run_units(self, steps, stage, observability=True, clusters=("a", "b")):
        self.issues = Path(tempfile.mkdtemp(), "issues")
        with patch.object(collect, "_targets", return_value=([(c, {"cluster_name": c}) for c in clusters], [])), \
                patch.object(resilient_run, "run_stage", side_effect=stage), contextlib.redirect_stdout(io.StringIO()):
            return collect.Run({}, str(self.issues), observability)(steps)

    def test_extraction_follows_its_download_and_stages_overlap(self):
        done, lock, active, peak = [], threading.Lock(), [0], [0]

        def stage(event, config=None):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.03)
            with lock:
                active[0] -= 1
                done.append((event["log_date"], config["cluster_name"], event["stage"], config.get("observability_kinds")))
            return {}, []
        self.run_units(collect.plan(DAYS, "2026-12-29", {}), stage)
        self.assertEqual(len(done), 2 * (3 * 2 + 8))
        order = [d[:3] for d in done]
        for day in ("2026-12-29", "2026-12-28", "2026-12-22"):
            for c in "ab":
                self.assertLess(order.index((day, c, "download")), order.index((day, c, "extract")))
        self.assertGreater(peak[0], 3)
        self.assertIn(("2026-12-27", "a", "observability", ["metrics", "query_stats"]), done)
        self.assertIn(("2026-12-29", "a", "observability", None), done)

    def test_failure_is_recorded_and_the_rest_continues(self):
        seen = []

        def stage(event, config=None):
            seen.append(event["stage"])
            failed = event["stage"] == "download" and config["cluster_name"] == "a"
            return None, [{"stage": "download", "cluster": "a", "item": None, "issue": "boom"}] if failed else []
        issues = self.run_units([{"day": "2026-12-29", "logs": True, "observability": "all"}], stage, observability=False)
        self.assertEqual(len(issues), 1)
        # a is tried a second time once everything else is done; b is not run again
        self.assertEqual(sorted(seen), ["download"] * 3 + ["extract"] * 3)
        self.assertEqual(json.loads(self.issues.read_text())["issue"], "boom")


    def test_second_attempt_clears_the_issue(self):
        calls = []

        def stage(event, config=None):
            calls.append((config["cluster_name"], event["stage"]))
            failed = calls.count(("a", "observability")) == 1 and calls[-1] == ("a", "observability")
            return None, [{"stage": "observability", "cluster": "a", "item": None, "issue": "cut"}] if failed else []
        issues = self.run_units([{"day": "2026-12-29", "logs": True, "observability": "all"}], stage)
        self.assertEqual(issues, [])
        self.assertFalse(self.issues.exists())
        self.assertEqual(calls.count(("a", "observability")), 2)
        self.assertEqual(len(calls), 7)


class LimitsTest(unittest.TestCase):
    def test_nodes_in_parallel_share_the_limit_and_keep_order(self):
        lock, active, peak = threading.Lock(), [0], [0]

        def call(collector, config, info, kind, source, log_date):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.01)
            with lock:
                active[0] -= 1
            return {"kind": kind}
        config = {"observability_enabled": True, "observability_concurrency": 3, "observability_kinds": ["metrics"],
                  "input_mode": "atlas_api", "prefix": "p", "deployment_type": "atlas"}
        nodes = [{"host": f"h{i}", "host_dir": f"h{i}"} for i in range(6)]
        with tempfile.TemporaryDirectory() as root, patch.object(observability_stage, "_call_collector", side_effect=call):
            out = []
            threads = [threading.Thread(target=lambda: out.append(observability_stage.collect_nodes(
                config, "2026-12-29", providers.LocalStore(root), nodes))) for _ in range(2)]
            [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual([n["host"] for n in out[0]["nodes"]], [n["host"] for n in nodes])
        self.assertEqual(set(out[0]["nodes"][0]["artifacts"]), {"metrics"})
        self.assertTrue(1 < peak[0] <= 3, peak)

    def test_extraction_gate_never_exceeds_the_workers(self):
        gate, lock, used, peak = extract_stage._WorkerGate(), threading.Lock(), [0], [0]

        def job(weight):
            with gate.take(weight, 8):
                with lock:
                    used[0] += weight
                    peak[0] = max(peak[0], used[0])
                time.sleep(0.005)
                with lock:
                    used[0] -= weight
        threads = [threading.Thread(target=job, args=(w,)) for w in (1, 4, 1, 4, 4, 1, 1, 4, 1)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertLessEqual(peak[0], 8)

    def test_downloads_in_parallel(self):
        atlas = skills.atlas_logs()
        lock, active, peak = threading.Lock(), [0], [0]

        class Response(io.BytesIO):
            headers = {}

        class Client:
            def download_log(self, *args):
                with lock:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                time.sleep(0.02)
                with lock:
                    active[0] -= 1
                return Response(b"\x1f\x8bdata")
        hosts = [{"hostname": f"n{i}", "typeName": "REPLICA_PRIMARY"} for i in range(6)]
        with patch.object(atlas, "target_hosts", return_value=hosts), patch.object(atlas, "validate_config"):
            out = atlas.archive_logs({"group_id": "g", "timezone": "UTC", "download_concurrency": 4}, "2026-12-29",
                                     sink=lambda entry, body, meta: body.read() and "x", client=Client())
        self.assertEqual([e["host"] for e in out["logs"]], [h["hostname"] for h in hosts])
        self.assertTrue(1 < peak[0] <= 4, peak)

    def test_local_listing_matches_a_partial_name(self):
        with tempfile.TemporaryDirectory() as root:
            store = providers.LocalStore(root)
            for key in ("p/a/1/x.json", "p/a/12/y.json", "p/b/1/z.json"):
                store.put_text(key, "{}", "application/json")
            self.assertEqual(store.list_keys("p/a/1"), ["p/a/1/x.json", "p/a/12/y.json"])
            self.assertEqual(store.list_keys("p/a/1/"), ["p/a/1/x.json"])
            self.assertEqual(len(store.list_keys("")), 3)
            self.assertEqual(store.list_keys("none/"), [])


class ScriptTest(unittest.TestCase):
    """The collection block and the environment helpers of the samples script, run by bash with a fake python."""

    def block(self, **values):
        script = (ROOT / "samples/macos-local-atlas-folder-test.sh").read_text()
        block = script[script.index("collect_args=("):script.index('if [[ "$REPORT_PROVIDER" != none ]]; then\n  report_args=()')]
        values = {"COLLECT_ALL": "no", "ALL_REPORTS": "no", "REPORT_PROVIDER": "anthropic", "ENABLE_OBSERVABILITY": "yes", "REPORT_DATE": "2026-12-29",
                  "ISSUES_FILE": "/dev/null", "QUERY_SHAPE_SOURCE": "atlas_api", "INDEX_STATS_ENABLED": "no",
                  "MONGODB_URI_TEMPLATE": "", **values}
        head = "set -euo pipefail\nnote() { :; }\nyes_no_to_bool() { [[ $1 == yes ]] && echo true || echo false; }\n" \
               "python() { echo \"$* obs=$MONGODB_LOG_DIAG_OBSERVABILITY_ENABLED\"; }\nMONGODB_LOG_DIAG_OBSERVABILITY_ENABLED=\n" \
               "LOG_DATES=(2026-12-28 2026-12-29)\n" + "".join(f"{k}='{v}'\n" for k, v in values.items())
        return subprocess.run(["bash", "-c", head + block + 'echo "after=$MONGODB_LOG_DIAG_OBSERVABILITY_ENABLED"'],
                              capture_output=True, text=True, check=True).stdout

    def test_collect_all_option(self):
        self.assertNotIn("--collect-all", self.block())
        self.assertIn("--days 2026-12-28 2026-12-29 --report-day 2026-12-29", self.block())
        self.assertIn("--collect-all", self.block(COLLECT_ALL="yes"))
        self.assertIn("--collect-all", self.block(ALL_REPORTS="yes"))
        self.assertIn("--collect-all", self.block(REPORT_PROVIDER="none"))

    def reports(self, **values):
        script = (ROOT / "samples/macos-local-atlas-folder-test.sh").read_text()
        start = script.index('if [[ "$REPORT_PROVIDER" != none ]]; then\n  report_args=()')
        block = script[start:script.index("  # One cluster/reports/ folder per cluster", start)] + "fi\n"
        values = {"REPORT_PROVIDER": "anthropic", "REPORT_DATE": "2026-12-29", "ALL_REPORTS": "no", "FORCE_REPORT": "no",
                  "BATCH": "no", **values}
        head = "set -euo pipefail\nnote() { :; }\npython() { echo \"$* notify=${MONGODB_LOG_DIAG_NOTIFY_AFTER_REPORT-default}\"; }\n" \
               'run_stage() { python "$@"; }\nLOG_DATES=(2026-12-27 2026-12-28 2026-12-29)\n' + "".join(f"{k}='{v}'\n" for k, v in values.items())
        return subprocess.run(["bash", "-c", head + block], capture_output=True, text=True, check=True).stdout.splitlines()

    def test_all_reports_option(self):
        self.assertEqual(self.reports(), ["report 2026-12-29 notify=default"])
        self.assertEqual(self.reports(ALL_REPORTS="yes", FORCE_REPORT="yes"), [
            "report 2026-12-27 --force-report notify=false", "report 2026-12-28 --force-report notify=false",
            "report 2026-12-29 --force-report notify=default",
            "-m agent.project_summary --days 2026-12-27 2026-12-28 2026-12-29 notify=default"])

    def test_observability_settings_stay_in_the_collection(self):
        self.assertRegex(self.block(), r"--observability obs=true\nafter=\n")
        self.assertNotIn("--observability", self.block(ENABLE_OBSERVABILITY="no"))

    def test_packages_are_installed_once(self):
        helpers = (ROOT / "samples/local-atlas-storage.sh").read_text()
        helper = re.search(r"^pip_install\(\) \{.*?^\}", helpers, re.S | re.M).group(0)
        with tempfile.TemporaryDirectory() as tmp:
            code = f"""set -eu
cd {tmp}; PIP_STAMP=stamp; echo one > req.txt
python() {{ echo "$*" >> calls; [[ "$*" != *broken* ]]; }}
{helper}
pip_install 'a>=1'; pip_install 'a>=1'; pip_install -r req.txt; pip_install -r req.txt
echo two > req.txt; pip_install -r req.txt
pip_install broken || true; pip_install broken || true
"""
            subprocess.run(["bash", "-c", code], check=True, env={**os.environ})
            calls = Path(tmp, "calls").read_text().splitlines()
        self.assertEqual([c.replace("-m pip install ", "") for c in calls],
                         ["a>=1", "-r req.txt", "-r req.txt", "broken", "broken"])


if __name__ == "__main__":
    unittest.main()
