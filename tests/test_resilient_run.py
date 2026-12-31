"""agent.resilient_run: stages are retried, one failing cluster never stops the others,
and every remaining issue is recorded and listed at the end of the run."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from agent import handler, resilient_run
from tests.test_cluster_scope import BASE, DAY, FakeAtlas, atlas

ALL = {**BASE, "cluster_name": ""}
ONE = {**BASE, "cluster_name": "prod"}


class Flaky:
    """observability_stage.run stand-in: fails ``fails[prefix]`` times for that cluster prefix."""

    def __init__(self, fails, error=KeyError("observability")):
        self.fails, self.error, self.calls = dict(fails), error, []

    def __call__(self, config, log_date):
        self.calls.append(config["prefix"])
        if self.fails.get(config["prefix"], 0) > 0:
            self.fails[config["prefix"]] -= 1
            raise self.error
        return {"status": "completed", "nodes": [{"host": config["prefix"], "errors": []}]}


class ResilientRunTest(unittest.TestCase):
    def setUp(self):
        patches = [mock.patch.object(atlas, "AtlasClient", lambda config=None: FakeAtlas()),
                   mock.patch.object(handler, "_has_day_data", lambda c, d: True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.sleeps = []

    def run_obs(self, flaky, config, retries=2):
        with mock.patch.object(handler.observability_stage, "run", flaky):
            return resilient_run.run_stage({"stage": "observability", "log_date": DAY}, config=config,
                                           retries=retries, delay=1, sleep=self.sleeps.append)

    def test_single_cluster_transient_error_is_retried(self):
        flaky = Flaky({"atlas-logs": 1})
        result, issues = self.run_obs(flaky, ONE)
        self.assertEqual(result["observability"]["status"], "completed")
        self.assertEqual(issues, [])
        self.assertEqual(len(flaky.calls), 2)
        self.assertEqual(self.sleeps, [1])

    def test_single_cluster_persistent_error_is_an_issue_not_a_crash(self):
        result, issues = self.run_obs(Flaky({"atlas-logs": 99}), ONE, retries=2)
        self.assertIsNone(result)
        self.assertEqual(len(issues), 1)
        self.assertIn("failed after 3 attempt(s): KeyError", issues[0]["issue"])
        self.assertEqual(self.sleeps, [1, 2])

    def test_failing_cluster_is_retried_alone_others_continue(self):
        flaky = Flaky({"atlas-logs/prod-eu": 1})
        result, issues = self.run_obs(flaky, ALL)
        self.assertEqual(issues, [])
        self.assertEqual(sorted(result["observability"]["clusters"]), ["analytics", "prod", "prod-eu"])
        self.assertEqual(result["observability"]["status"], "completed")
        self.assertNotIn("failed_clusters", result)
        self.assertEqual(flaky.calls.count("atlas-logs/prod"), 1)  # healthy clusters are not re-run
        self.assertEqual(flaky.calls.count("atlas-logs/prod-eu"), 2)

    def test_cluster_still_failing_is_listed_others_kept(self):
        result, issues = self.run_obs(Flaky({"atlas-logs/analytics": 99}), ALL, retries=1)
        self.assertEqual([(i["cluster"], i["stage"]) for i in issues], [("analytics", "observability")])
        self.assertIn("failed after 2 attempt(s)", issues[0]["issue"])
        self.assertEqual(result["failed_clusters"], ["analytics"])
        self.assertEqual(sorted(result["observability"]["clusters"]), ["prod", "prod-eu"])

    def test_every_cluster_failing_retries_each_and_lists_each(self):
        flaky = Flaky({f"atlas-logs/{c}": 99 for c in ("prod", "prod-eu", "analytics")}, error=TimeoutError("read"))
        result, issues = self.run_obs(flaky, ALL, retries=1)
        self.assertEqual(sorted(i["cluster"] for i in issues), ["analytics", "prod", "prod-eu"])
        self.assertTrue(all("TimeoutError" in i["issue"] for i in issues))
        self.assertTrue(all("failed after 2 attempt(s)" in i["issue"] for i in issues), issues)
        for cluster in ("prod", "prod-eu", "analytics"):  # 1 pass + retries=1, never more
            self.assertEqual(flaky.calls.count(f"atlas-logs/{cluster}"), 2)

    def test_cluster_list_failure_is_retried(self):
        calls = {"n": 0}
        real = handler.cluster_targets

        def flaky_targets(config, refresh=False):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("atlas /clusters")
            return real(config, refresh)
        with mock.patch.object(handler, "run_pipeline", side_effect=[RuntimeError("HTTP 503 listing clusters"),
                                                                     {"observability": {"status": "completed"}},
                                                                     {"observability": {"status": "completed"}},
                                                                     {"observability": {"status": "completed"}}]), \
             mock.patch.object(handler, "cluster_targets", flaky_targets):
            result, issues = resilient_run.run_stage({"stage": "observability", "log_date": DAY}, config=ALL,
                                                     retries=1, delay=0, sleep=self.sleeps.append)
        self.assertEqual(issues, [])
        self.assertEqual(sorted(result["observability"]["clusters"]), ["analytics", "prod", "prod-eu"])

    def test_partial_results_become_issues(self):
        def partial(config, log_date):
            return {"status": "partial", "nodes": [{"host": "h1", "errors": [{"kind": "metrics", "error_type": "HTTPError"}]}]}
        with mock.patch.object(handler.observability_stage, "run", partial):
            _, issues = resilient_run.run_stage({"stage": "observability", "log_date": DAY}, config=ONE,
                                                retries=0, delay=0, sleep=self.sleeps.append)
        self.assertEqual([i["item"] for i in issues], ["h1", None])
        self.assertIn("metrics failed (HTTPError)", issues[0]["issue"])

    def test_partial_node_report_is_regenerated_by_report_retry(self):
        partial = {"status": "partial", "reports": [{}, {}], "cluster_summary": None,
                   "failed": [{"node": "h2", "log_name": "mongodb", "error": "LLM timeout"}]}
        complete = {"status": "completed", "reports": [{}, {}], "cluster_summary": "s3://b/c.md", "failed": []}
        calls = []

        def report(config, log_date, summary_only=False):
            calls.append(summary_only)
            return partial if len(calls) == 1 else complete
        with mock.patch.object(handler.report_stage, "run", report):
            result, issues = resilient_run.run_stage({"stage": "report", "log_date": DAY}, config=ONE,
                                                     retries=2, delay=1, sleep=self.sleeps.append)
        self.assertEqual(calls, [False, False])
        self.assertEqual(result["report"]["status"], "completed")
        self.assertEqual(issues, [])
        self.assertEqual(self.sleeps, [1])

    def test_report_gaps_still_present_after_retries_are_listed(self):
        partial = {"status": "partial", "reports": [{}, {}], "cluster_summary": None, "failed": []}
        calls = []
        with mock.patch.object(handler.report_stage, "run",
                               lambda c, d, summary_only=False: calls.append(1) or partial):
            _, issues = resilient_run.run_stage({"stage": "report", "log_date": DAY}, config=ONE,
                                                retries=2, delay=0, sleep=self.sleeps.append)
        self.assertEqual(len(calls), 3)
        self.assertEqual([i["issue"] for i in issues], ["cluster summary not written"])

    def test_report_gaps(self):
        self.assertEqual(resilient_run._report_gaps({"report": {"reports": [{}, {}], "cluster_summary": "x"}}), [])
        self.assertEqual(resilient_run._report_gaps({"report": {"reports": [{}], "cluster_summary": None}}), [])
        self.assertEqual(resilient_run._report_gaps(
            {"report": {"reports": [{}, {}], "cluster_summary_from_node_reports": "y",
                        "failed": [{"node": "h1", "log_name": "mongodb"}]}}), ["h1/mongodb"])
        self.assertEqual(resilient_run._report_gaps({"observability": {}}), [])

    def test_failed_downloads_extracts_reports_are_listed(self):
        result = {"download": {"failed": [{"host": "h2", "log_name": "mongodb", "error": "HTTP 503"}]},
                  "extract": {"failed": [{"host_dir": "h3", "error": "parse"}]},
                  "report": {"failed": [{"node": "h4", "log_name": "mongodb", "error": "LLM timeout"}],
                             "reports": [{}, {}], "cluster_summary": None,
                             "notifications": {"status": "failed", "error": "jira 401"}}}
        issues = resilient_run.result_issues(result, "all", "prod")
        self.assertEqual([i["item"] for i in issues], ["h2/mongodb", "h3", "h4/mongodb", None, None])
        self.assertEqual({i["cluster"] for i in issues}, {"prod"})
        self.assertIn("jira 401", issues[3]["issue"])
        self.assertEqual(issues[4]["issue"], "cluster summary not written")

    def test_cli_records_issues_and_prints_summary_exit_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "issues.jsonl")
            with mock.patch.object(resilient_run, "run_stage", side_effect=ValueError("bad config")):
                self.assertEqual(resilient_run.main(["--stage", "download", "--log-date", DAY, "--issues", path]), 0)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(resilient_run.main(["--summary", "--issues", path]), 0)
            self.assertIn("1 issue(s)", out.getvalue())
            self.assertIn(f"[{DAY} download] ValueError: bad config", out.getvalue())
            with open(path) as handle:
                self.assertEqual(json.loads(handle.readline())["stage"], "download")

    def test_summary_without_issues(self):
        out = io.StringIO()
        with redirect_stdout(out):
            resilient_run.main(["--summary", "--issues", "/nonexistent/issues.jsonl"])
        self.assertIn("no issue", out.getvalue())


if __name__ == "__main__":
    unittest.main()
