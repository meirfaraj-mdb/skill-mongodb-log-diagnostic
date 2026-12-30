"""No-network tests: one status page (Markdown + PDF) for a project scan with more than one cluster."""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import handler, project_summary as ps, report_pdf_export, resilient_run  # noqa: E402
from agent.common import Layout  # noqa: E402
from agent.providers import LocalStore, get_store  # noqa: E402
from tests.test_metrics_graphs import measurement  # noqa: E402

DAY = "2026-10-27"
MD = f"p/{DAY}/project/reports/project-summary.md"
PDF = MD[:-3] + ".pdf"
HEAD = "## Prioritized findings\n\n| Priority | Finding | Evidence |\n|---|---|---|\n"


def metrics(cpu=20, memory=50, fill=80, dirty=3, disk=1):
    ms = [measurement("SYSTEM_NORMALIZED_CPU_USER", "PERCENT", [cpu] * 4),
          measurement("SYSTEM_MEMORY_USED", "KILOBYTES", [memory] * 4),
          measurement("SYSTEM_MEMORY_AVAILABLE", "KILOBYTES", [100 - memory] * 4)]
    if fill is not None:
        ms += [measurement("CACHE_FILL_RATIO", "PERCENT", [fill] * 4),
               measurement("DIRTY_FILL_RATIO", "PERCENT", [dirty] * 4)]
    return {"window": {"granularity": "PT5M"}, "data": [{"measurements": ms}], "disk_measurements": [
        {"partitionName": "data", "data": [{"measurements": [measurement("DISK_QUEUE_DEPTH", "SCALAR", [disk] * 4)]}]}]}


class ProjectSummary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = LocalStore(self.root)
        self.config = {"prefix": "p", "cluster_name": "", "group_id": "5f0000000000000000000001", "timezone": "UTC",
                       "bucket": str(self.root), "storage_provider": "local", "input_mode": "atlas_api"}

    def cluster(self, name, findings="", nodes=None, tracked=None, report=True, failed=()):
        layout = Layout.from_config(handler.cluster_config(self.config, name))
        nodes = nodes or {"n0": metrics()}
        for node, payload in nodes.items():
            self.store.put_text(layout.extract(DAY, node, "mongodb", "extractionOccurence.json"), "{}", "x")
            if payload:
                self.store.put_text(layout.observability(DAY, node, "metrics"), json.dumps(payload), "x")
            if report:
                self.store.put_text(layout.report(DAY, node, "mongodb", "report.md"), "# R\n\nok\n", "x")
        if report:
            self.store.put_text(layout.cluster_report(DAY, "manifest.json"), json.dumps(
                {"reports": [{"node": n, "log_name": "mongodb"} for n in nodes], "failed": list(failed)}), "x")
            self.store.put_text(layout.cluster_report(DAY, "cluster-summary.md"), "# S\n\n" + HEAD + findings, "x")
        if tracked:
            self.store.put_text(layout.cluster_report(DAY, "tracked-issues.json"), json.dumps({"items": tracked}), "x")

    def page(self, clusters, **extra):
        result = {"log_date": DAY, "stage": "report", "clusters": {
            c: s if isinstance(s, dict) else {} for c, s in (clusters.items() if isinstance(clusters, dict)
                                                             else ((c, {}) for c in clusters))}, **extra}
        ps.add(self.config, result)
        return result.get("project_summary"), (self.root / MD).read_text() if (self.root / MD).exists() else None

    @staticmethod
    def row(text, name):
        line = next(x for x in text.splitlines() if x.startswith("|") and name in x)
        return [re.sub(r"\*\*|\[([^\]]*)\]\([^)]*\)", r"\1", c).strip() for c in line.strip("|").split("|")]

    def test_each_cluster_and_the_global_status(self):
        self.cluster("calm")
        self.cluster("dirty", nodes={"n0": metrics(), "n1": metrics(dirty=17)})
        self.cluster("busy", "| P0 | High CPU usage on n0 | 96% |\n| P1 | Other | x |\n",
                     nodes={"n0": metrics(cpu=96, memory=82, disk=14)})
        out, text = self.page(["calm", "dirty", "busy"], skipped_shared_clusters={"free": "M0"})
        self.assertEqual(out["clusters"], {"calm": "OK", "dirty": "Warning", "busy": "Critical"})
        self.assertIn("**Global status: Critical.** 3 clusters: 1 critical, 1 warning, 1 OK.", text)
        self.assertEqual(self.row(text, "busy"), ["busy", "Critical", "1", "High (96%)", "High (82%)",
                                                 "OK (cache fill 80.0% of 95%)", "High (queue 14.0)"])
        self.assertEqual(self.row(text, "dirty")[5], "Near limit (dirty fill 17.0% of 20%)")
        self.assertIn("Cache dirty fill 17.0% of 20% on `n1`", text)
        self.assertIn("P0: High CPU usage on n0", text)
        self.assertNotIn("- **[calm]", text)
        self.assertIn("Not scanned (shared tiers have no logs or metrics): free", text)
        self.assertIn("Cache limits not measured (updates): all clusters", text)

    def test_pdf_is_written_and_links_open_existing_files(self):
        self.cluster("a")
        self.cluster("b")
        for c in "ab":
            report_pdf_export.run(handler.cluster_config(self.config, c), DAY, store=self.store)
        out, text = self.page(["a", "b"])
        self.assertEqual(out["pdf_status"], "ok")
        self.assertTrue((self.root / PDF).read_bytes().startswith(b"%PDF"))
        for link in re.findall(r"\]\(([^)]+)\)", text):
            self.assertTrue(((self.root / MD).parent / link).resolve().is_file(), link)
        from pypdf import PdfReader
        uris = {a.get_object()["/A"]["/URI"] for page in PdfReader(str(self.root / PDF)).pages
                for a in page.get("/Annots") or [] if "/URI" in (a.get_object().get("/A") or {})}
        self.assertEqual(len(uris), 2)
        for link in uris:
            self.assertTrue(link.endswith("/pdf/cluster-summary.pdf") and
                            ((self.root / PDF).parent / link).resolve().is_file(), link)

    def test_only_for_several_clusters_and_report_stages(self):
        self.cluster("a")
        self.assertEqual(self.page(["a"]), (None, None))
        self.assertEqual(self.page(["a", "b"], stage="download"), (None, None))

    def test_missing_data_is_never_ok(self):
        self.cluster("a", nodes={"n0": None})
        self.cluster("noreport", report=False)
        out, text = self.page({"a": {}, "noreport": {}, "gone": {"status": "skipped_no_data"},
                               "bad": {"status": "failed", "error": "x"}})
        self.assertEqual(set(out["clusters"].values()), {"Unknown"})
        self.assertEqual(self.row(text, "| [a]")[3:], ["not measured"] * 4)
        self.assertEqual(self.row(text, "noreport")[2], "not available")
        self.assertIn("The run failed", text)
        self.assertIn("No stored data for this day", text)

    def test_p0_in_progress_still_counts_and_ignored_does_not(self):
        item = {"ids": ["8A3F21BC"], "priority": "P0", "finding": "COLLSCAN on shop.orders", "nodes": []}
        self.cluster("a", tracked=[{**item, "status": "in_progress"}])
        self.cluster("b", tracked=[{**item, "status": "ignored"}])
        out, text = self.page(["a", "b"])
        self.assertEqual(out["clusters"], {"a": "Critical", "b": "OK"})
        self.assertEqual(self.row(text, "| [a]")[2], "1 (1 in progress)")

    def test_partly_measured_cluster_says_how_many_nodes(self):
        self.cluster("a", nodes={"n0": metrics(), "mongos": metrics(fill=None)})
        self.cluster("b")
        self.assertIn("a Cache 1/2", self.page(["a", "b"])[1])

    def test_analysis_stored_before_the_cache_check_is_completed_from_metrics(self):
        self.cluster("a", nodes={"n0": metrics(dirty=22)})
        self.cluster("b")
        layout = Layout.from_config(handler.cluster_config(self.config, "a"))
        self.store.put_text(layout.report(DAY, "n0", "mongodb", "resource-investigation.json"),
                            json.dumps({"cpu": {"status": "no_data"}}), "x")
        self.assertEqual(self.row(self.page(["a", "b"])[1], "[a]")[5], "Limit reached (dirty fill 22.0% of 20%)")

    def test_pdf_disabled_or_failing_keeps_the_markdown(self):
        self.cluster("a")
        self.cluster("b")
        with mock.patch.dict(self.config, pdf_export=False):
            self.assertEqual(self.page(["a", "b"])[0]["pdf_status"], "disabled")
        with mock.patch.object(ps, "_write_pdf", side_effect=RuntimeError("x")):
            out, text = self.page(["a", "b"])
        self.assertEqual(out["pdf_status"], "failed")
        self.assertIn("Global status: OK", text)

    def test_results_go_to_the_results_prefix(self):
        self.config["results_prefix"] = "out"
        store = get_store(self.config)
        result = {"log_date": DAY, "stage": "report", "clusters": {"a": {}, "b": {}}}
        ps.add(self.config, result)
        self.assertTrue((self.root / MD.replace("p/", "out/", 1)).is_file())
        self.assertTrue((self.root / PDF.replace("p/", "out/", 1)).is_file())
        self.assertFalse((self.root / MD).exists())
        self.assertTrue(store.exists(MD))

    def test_handler_writes_it_unless_the_summary_is_deferred(self):
        event = {"stage": "report", "log_date": DAY, "clusters": ["a", "b"]}
        with mock.patch.object(handler, "run_pipeline", return_value={"report": {}}), \
                mock.patch.object(handler, "_has_day_data", return_value=True):
            self.assertNotIn("project_summary", handler.run_all_clusters({**event, "defer_cluster_summary": True},
                                                                         self.config))
            self.assertIn("project_summary", handler.run_all_clusters(event, self.config))

    def test_retried_cluster_refreshes_the_page(self):
        self.cluster("b")
        calls = []

        def pipeline(event, config=None):
            if not config["cluster_name"]:
                return handler.run_all_clusters({**event, "clusters": ["a", "b"]}, config)
            if config["cluster_name"] == "a":
                calls.append(1)
                if len(calls) == 1:
                    raise RuntimeError("temporary")
                self.cluster("a")
            return {"log_date": DAY, "report": {"cluster_summary": "x", "reports": []}}
        targets = [(c, handler.cluster_config(self.config, c)) for c in "ab"]
        with mock.patch.object(handler, "run_pipeline", side_effect=pipeline), \
                mock.patch.object(handler, "_has_day_data", return_value=True), \
                mock.patch.object(handler, "cluster_targets", return_value=targets):
            result, _ = resilient_run.run_stage({"stage": "report", "log_date": DAY}, self.config, 1, 0, lambda s: None)
        self.assertEqual(result["project_summary"]["clusters"], {"a": "OK", "b": "OK"})


if __name__ == "__main__":
    unittest.main()
