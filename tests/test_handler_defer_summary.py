"""Handler: an ADK report request with defer_cluster_summary writes node reports only."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import handler  # noqa: E402

CONFIG = {"cluster_name": "c", "input_mode": "existing_bucket", "timezone": "UTC", "cluster_summary": True,
          "notify_after_report": True}


class DeferClusterSummary(unittest.TestCase):
    def run_stage(self, event):
        with patch.object(handler.report_stage, "run", return_value={"status": "ok"}) as run, \
                patch.object(handler, "_all_clusters_mode", return_value=False):
            handler.run_pipeline({"log_date": "2026-11-30", **event}, dict(CONFIG))
        return run.call_args

    def test_report_deferred(self):
        args = self.run_stage({"stage": "report", "defer_cluster_summary": True})
        config = args.args[0]
        self.assertFalse(config["cluster_summary"])
        self.assertFalse(config["notify_after_report"])
        self.assertTrue(config["cluster_summary_deferred"])
        self.assertFalse(args.kwargs["summary_only"])

    def test_report_default_unchanged(self):
        args = self.run_stage({"stage": "report"})
        self.assertTrue(args.args[0]["cluster_summary"])
        self.assertNotIn("cluster_summary_deferred", args.args[0])

    def test_cluster_summary_stage_ignores_flag(self):
        args = self.run_stage({"stage": "cluster-summary", "defer_cluster_summary": True})
        self.assertTrue(args.args[0]["cluster_summary"])
        self.assertTrue(args.kwargs["summary_only"])


if __name__ == "__main__":
    unittest.main()
