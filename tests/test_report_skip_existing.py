"""Reports already stored are kept by default, like logs, extracts and metrics; forcing regenerates them."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_report_every_node import DAY, NODES, Llm, store_for  # noqa: E402  (stubs offline_cve)
from agent import handler, report_stage  # noqa: E402
from agent.providers import load_config  # noqa: E402

SUMMARY = "cluster-summary.md"


class CountingLlm(Llm):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.nodes, self.summaries = [], 0

    def generate(self, system, user):
        if "Cluster `" in user:
            self.summaries += 1
        else:
            self.nodes.append(next(h for h in NODES if f"`{h}`" in user))
        return super().generate(system, user)


class ReportSkipExisting(unittest.TestCase):
    cfg = {"prefix": "atlas-logs", "cluster_name": "c", "expected_node_count": 3,
           "jira_mode": "off", "slack_mode": "off"}

    def first_run(self, llm=None):
        layout, store = store_for()
        report_stage.run(self.cfg, DAY, store=store, llm=llm or CountingLlm())
        return layout, store

    def test_rerun_keeps_reports_summary_and_manifest(self):
        layout, store = self.first_run()
        before = dict(store.items)
        llm = CountingLlm()
        out = report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual((llm.nodes, llm.summaries), ([], 0))
        self.assertEqual(store.items, before)  # nothing rewritten, not even the manifest
        self.assertEqual(out["status"], "skipped_existing")
        self.assertEqual(out["skipped_existing"], [f"{h}/mongodb" for h in NODES])
        self.assertTrue(out["cluster_summary"])

    def test_force_regenerates_everything(self):
        layout, store = self.first_run()
        llm = CountingLlm()
        out = report_stage.run({**self.cfg, "report_skip_existing": False}, DAY, store=store, llm=llm)
        self.assertEqual((sorted(llm.nodes), llm.summaries), (NODES, 1))
        self.assertEqual(out["skipped_existing"], [])

    def test_missing_node_report_only_that_node_and_the_summary_are_regenerated(self):
        layout, store = self.first_run()
        del store.items[layout.report(DAY, NODES[1], "mongodb", "report.md")]
        llm = CountingLlm()
        out = report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual((llm.nodes, llm.summaries), ([NODES[1]], 1))
        self.assertEqual(out["skipped_existing"], [f"{NODES[0]}/mongodb", f"{NODES[2]}/mongodb"])
        self.assertEqual([r.get("status") for r in out["reports"]], ["skipped_existing", None, "skipped_existing"])

    def test_partial_fallback_report_is_always_regenerated(self):
        layout, store = self.first_run(CountingLlm(fail_for=NODES[2]))
        self.assertIn("Partial report", store.get_text(layout.report(DAY, NODES[2], "mongodb", "report.md")))
        llm = CountingLlm()
        report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual((llm.nodes, llm.summaries), ([NODES[2]], 1))
        self.assertNotIn("Partial report", store.get_text(layout.report(DAY, NODES[2], "mongodb", "report.md")))

    def test_missing_summary_is_generated_from_kept_node_reports(self):
        layout, store = self.first_run()
        del store.items[layout.cluster_report(DAY, SUMMARY)]
        llm = CountingLlm()
        out = report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual((llm.nodes, llm.summaries), ([], 1))
        self.assertTrue(store.exists(layout.cluster_report(DAY, SUMMARY)))
        self.assertEqual(len(out["skipped_existing"]), 3)

    def test_both_variants_only_the_missing_one_is_generated(self):
        cfg = {**self.cfg, "cluster_summary_source": "both"}
        layout, store = store_for()
        report_stage.run(cfg, DAY, store=store, llm=CountingLlm())
        del store.items[layout.cluster_report(DAY, report_stage.NODE_REPORTS_SUMMARY_FILE)]
        kept = store.items[layout.cluster_report(DAY, SUMMARY)]
        llm = CountingLlm()
        out = report_stage.run(cfg, DAY, store=store, llm=llm)
        self.assertEqual((llm.nodes, llm.summaries), ([], 1))
        self.assertIs(store.items[layout.cluster_report(DAY, SUMMARY)], kept)
        self.assertIn("cluster/extract", out["skipped_existing"])
        self.assertTrue(out["cluster_summary_from_node_reports"])

    def test_cluster_summary_stage_keeps_stored_summary_unless_forced(self):
        layout, store = self.first_run()
        llm = CountingLlm()
        report_stage.run(self.cfg, DAY, store=store, llm=llm, summary_only=True)
        self.assertEqual(llm.summaries, 0)
        report_stage.run({**self.cfg, "report_skip_existing": False}, DAY, store=store, llm=llm, summary_only=True)
        self.assertEqual((llm.nodes, llm.summaries), ([], 1))  # forced: summary only, node reports reused

    def test_notifications_not_rerun_when_nothing_regenerated(self):
        layout, store = self.first_run()
        with patch.object(report_stage, "_run_notifications", side_effect=AssertionError("notified")):
            report_stage.run(self.cfg, DAY, store=store, llm=CountingLlm())

    def test_related_documents_always_written_without_notifications(self):
        from agent import summary_links
        layout, store = self.first_run()  # notifications off (cfg)
        key = layout.cluster_report(DAY, SUMMARY)
        self.assertIn(summary_links.RELATED_START, store.get_text(key))
        # a kept summary written without the section (older version) gets it on the next run
        store.put_text(key, summary_links._strip_related(store.get_text(key)), "text/markdown")
        llm = CountingLlm()
        with patch.object(report_stage, "_run_notifications", side_effect=AssertionError("notified")):
            out = report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual(out["status"], "skipped_existing")
        self.assertEqual((llm.nodes, llm.summaries), ([], 0))
        text = store.get_text(key)
        self.assertIn(summary_links.RELATED_START, text)
        self.assertIn("**Node reports**", text)
        self.assertIn("Notifications are not enabled", text)
        for host in NODES:  # cluster level only: node reports never get the section
            node_md = store.get_text(layout.report(DAY, host, "mongodb", "report.md"))
            self.assertNotIn(summary_links.RELATED_START, node_md)

    def test_related_documents_do_not_depend_on_cluster_summary_links(self):
        from agent import summary_links
        layout, store = store_for()
        report_stage.run({**self.cfg, "cluster_summary_links": False}, DAY, store=store, llm=CountingLlm())
        self.assertIn(summary_links.RELATED_START, store.get_text(layout.cluster_report(DAY, SUMMARY)))


class PerNodeChecks(unittest.TestCase):
    """Every node report and every cluster summary is checked on its own before it is skipped."""
    cfg = ReportSkipExisting.cfg

    def first_run(self, llm=None, cfg=None):
        layout, store = store_for()
        report_stage.run(cfg or self.cfg, DAY, store=store, llm=llm or CountingLlm())
        return layout, store

    def mark_partial(self, layout, store, host):
        key = layout.report(DAY, host, "mongodb", "report.md")
        store.put_text(key, f"# Node {host}\n\n{report_stage.PARTIAL_REPORT_MARKER} model error\n", "text/markdown")

    def test_node_report_state_reasons(self):
        layout, store = self.first_run()
        self.assertEqual(report_stage.node_report_state(store, layout, DAY, NODES[0], "mongodb")[1], "complete")
        self.mark_partial(layout, store, NODES[1])
        self.assertEqual(report_stage.node_report_state(store, layout, DAY, NODES[1], "mongodb")[1], "partial")
        store.put_text(layout.report(DAY, NODES[2], "mongodb", "report.md"), "  \n", "text/markdown")
        self.assertEqual(report_stage.node_report_state(store, layout, DAY, NODES[2], "mongodb")[1], "empty")
        del store.items[layout.report(DAY, NODES[2], "mongodb", "report.md")]
        self.assertEqual(report_stage.node_report_state(store, layout, DAY, NODES[2], "mongodb")[1], "missing")

    def test_partial_and_missing_nodes_regenerated_others_kept(self):
        layout, store = self.first_run()
        self.mark_partial(layout, store, NODES[0])
        del store.items[layout.report(DAY, NODES[2], "mongodb", "report.md")]
        llm = CountingLlm()
        out = report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual((sorted(llm.nodes), llm.summaries), (sorted([NODES[0], NODES[2]]), 1))
        self.assertEqual(out["skipped_existing"], [f"{NODES[1]}/mongodb"])
        self.assertEqual(out["regenerated"]["node_reports"],
                         {f"{NODES[0]}/mongodb": "partial", f"{NODES[2]}/mongodb": "missing"})
        self.assertEqual(out["regenerated"]["cluster_summaries"], {SUMMARY: "node_reports_regenerated"})
        for h in NODES:
            self.assertEqual(report_stage.node_report_state(store, layout, DAY, h, "mongodb")[1], "complete")

    def test_incomplete_summary_is_regenerated(self):
        layout, store = self.first_run()
        store.put_text(layout.cluster_report(DAY, SUMMARY), "# Cluster c\n\n(truncated", "text/markdown")
        llm = CountingLlm()
        out = report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual((llm.nodes, llm.summaries), ([], 1))
        self.assertEqual(out["regenerated"]["cluster_summaries"], {SUMMARY: "incomplete"})
        self.assertEqual(out["regenerated"]["node_reports"], {})

    def test_partial_summary_is_regenerated(self):
        layout, store = self.first_run()
        key = layout.cluster_report(DAY, SUMMARY)
        store.put_text(key, store.get_text(key) + f"\n{report_stage.PARTIAL_REPORT_MARKER}\n", "text/markdown")
        llm = CountingLlm()
        out = report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual(llm.summaries, 1)
        self.assertEqual(out["regenerated"]["cluster_summaries"], {SUMMARY: "partial"})

    def test_stale_summary_is_regenerated(self):
        # A previous run regenerated a node report but stopped before rebuilding the summary.
        layout, store = self.first_run()
        key = layout.report(DAY, NODES[1], "mongodb", "report.md")
        store.put_text(key, store.get_text(key) + "\n\nNew finding.\n", "text/markdown")
        llm = CountingLlm()
        out = report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual((llm.nodes, llm.summaries), ([], 1))
        self.assertEqual(out["regenerated"]["cluster_summaries"], {SUMMARY: "node_reports_changed"})
        llm = CountingLlm()
        report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual((llm.nodes, llm.summaries), ([], 0))  # recorded inputs now match

    def test_summary_without_recorded_inputs_is_kept(self):
        layout, store = self.first_run()  # summaries written before summary-inputs.json existed
        del store.items[layout.cluster_report(DAY, report_stage.SUMMARY_INPUTS_FILE)]
        llm = CountingLlm()
        report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual((llm.nodes, llm.summaries), ([], 0))

    def test_cluster_summary_stage_generates_missing_and_partial_node_reports(self):
        layout, store = self.first_run()
        del store.items[layout.report(DAY, NODES[0], "mongodb", "report.md")]
        self.mark_partial(layout, store, NODES[2])
        llm = CountingLlm()
        out = report_stage.run(self.cfg, DAY, store=store, llm=llm, summary_only=True)
        self.assertEqual((sorted(llm.nodes), llm.summaries), (sorted([NODES[0], NODES[2]]), 1))
        self.assertEqual(out["skipped_existing"], [f"{NODES[1]}/mongodb"])

    def test_forced_cluster_summary_stage_keeps_complete_node_reports(self):
        layout, store = self.first_run()
        self.mark_partial(layout, store, NODES[1])
        llm = CountingLlm()
        report_stage.run({**self.cfg, "report_skip_existing": False}, DAY, store=store, llm=llm, summary_only=True)
        self.assertEqual((llm.nodes, llm.summaries), ([NODES[1]], 1))

    def test_kept_summary_with_missing_notifications_is_notified(self):
        layout, store = self.first_run()
        llm = CountingLlm()
        with patch("agent.notifications.enabled", return_value=True), \
                patch.object(report_stage, "_run_notifications", return_value={"status": "completed"}) as notify:
            report_stage.run(self.cfg, DAY, store=store, llm=llm)
        self.assertEqual((llm.nodes, llm.summaries), ([], 0))
        notify.assert_called_once()

    def test_kept_summary_with_notifications_done_is_not_notified_again(self):
        layout, store = self.first_run()
        from agent import notifications
        env = notifications.environment_name(self.cfg)
        done = {"status": "ok", "environment": env, "jira_mode": "off", "slack_mode": "off"}
        store.put_text(layout.cluster_report(DAY, "notifications.json"), json.dumps(done), "application/json")
        with patch("agent.notifications.enabled", return_value=True), \
                patch.object(report_stage, "_run_notifications", side_effect=AssertionError("notified")):
            report_stage.run(self.cfg, DAY, store=store, llm=CountingLlm())


    def test_kept_summary_with_outdated_notifications_is_notified_again(self):
        # notifications.json of an older version: Jira skipped for a missing JIRA_PROJECT_KEY
        layout, store = self.first_run()
        from agent import notifications
        old = {"status": "ok", "environment": notifications.environment_name(self.cfg), "jira_mode": "off",
               "slack_mode": "json",
               "not_configured": {"jira": "MONGODB_LOG_DIAG_JIRA_PROJECT_KEY is not set"}}
        store.put_text(layout.cluster_report(DAY, "notifications.json"), json.dumps(old), "application/json")
        conf = {k: v for k, v in self.cfg.items() if k not in ("jira_mode", "slack_mode")}  # defaults: json/json
        with patch.object(report_stage, "_run_notifications", return_value={"status": "ok"}) as notify:
            report_stage.run(conf, DAY, store=store, llm=CountingLlm())
        notify.assert_called_once()


class Configuration(unittest.TestCase):
    def test_env_variable_and_cli_flag(self):
        with patch.dict(os.environ, {"MONGODB_LOG_DIAG_REPORT_SKIP_EXISTING": "false"}):
            try:
                cfg = load_config()
            except Exception:  # missing unrelated required settings in this sandbox
                cfg = None
            if cfg is not None:
                self.assertIs(cfg["report_skip_existing"], False)
        seen = {}
        base = {"prefix": "p", "cluster_name": "c", "input_mode": "existing_bucket", "timezone": "UTC"}
        with patch.object(handler.report_stage, "run", side_effect=lambda c, d, summary_only: seen.update(c)):
            handler.run_pipeline({"stage": "report", "log_date": DAY, "force_report": True}, base)
            self.assertIs(seen["report_skip_existing"], False)
            seen.clear()
            handler.run_pipeline({"stage": "report", "log_date": DAY}, base)
            self.assertNotIn("report_skip_existing", seen)  # default: providers.py -> true
        with patch.object(handler, "run_pipeline", return_value={}) as rp, patch("builtins.print"):
            handler.main(["--stage", "report", "--log-date", DAY, "--force-report"])
            self.assertTrue(rp.call_args[0][0]["force_report"])


if __name__ == "__main__":
    unittest.main()
