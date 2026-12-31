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
from agent.common import Layout, shift  # noqa: E402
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

    def cluster(self, name, findings="", nodes=None, tracked=None, report=True, failed=(), DAY=DAY):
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
        cells = [re.sub(r"\*\*|\[([^\]]*)\]\([^)]*\)", r"\1", c).strip() for c in line.strip("|").split("|")]
        return [re.sub("^(%s) " % "|".join(ps.SIGNS.values()), lambda m: next(k[0] for k, v in ps.SIGNS.items() if v == m[1]) + ":", c)
                for c in cells]  # signs as letters: C(ritical), W(arning), U(nknown), O(K)

    def test_each_cluster_and_the_global_status(self):
        self.cluster("calm")
        self.cluster("dirty", nodes={"n0": metrics(), "n1": metrics(dirty=17)})
        self.cluster("busy", "| P0 | High CPU usage on n0 | 96% |\n| P1 | Other | x |\n",
                     nodes={"n0": metrics(cpu=96, memory=82, disk=14)})
        out, text = self.page(["calm", "dirty", "busy"], skipped_shared_clusters={"free": "M0"})
        self.assertEqual(out["clusters"], {"calm": "OK", "dirty": "Warning", "busy": "Critical"})
        self.assertIn("**Global status: Critical.** 3 clusters: 1 critical, 1 warning, 1 OK.", text)
        self.assertIn("**Hardware: Critical.** 1 critical, 1 warning, 1 OK.", text)
        self.assertIn("**Workload: Critical.** 1 critical, 2 OK. **1 P0**, **1 P1**.", text)
        self.assertEqual(self.row(text, "busy"), ["busy", "C:Critical", "C:Critical", "1", "1", "C:96%", "C:82%",
                                                 "O:cache fill 80.0% (limit 95%)", "C:queue 14.0"])
        self.assertEqual(self.row(text, "dirty")[7], "W:dirty fill 17.0% (limit 20%)")
        self.assertIn("Cache dirty fill 17.0% (limit 20%) on `n1`", text)
        self.assertIn("P0: High CPU usage on n0", text)
        self.assertNotIn("**[calm]", text)
        self.assertNotIn("Other", text)  # a P1 is counted, not described
        self.assertNotIn("## P0 evolution", text)  # one day only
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
        self.assertEqual(self.row(text, "| [a]")[5:], ["U:not measured"] * 4)
        self.assertEqual(self.row(text, "noreport")[3:5], ["not available"] * 2)
        self.assertIn("The run failed", text)
        self.assertIn("No stored data for this day", text)

    def test_p0_in_progress_still_counts_and_ignored_does_not(self):
        item = {"ids": ["8A3F21BC"], "priority": "P0", "finding": "COLLSCAN on shop.orders", "nodes": []}
        self.cluster("a", tracked=[{**item, "status": "in_progress"}])
        self.cluster("b", tracked=[{**item, "status": "ignored"}])
        out, text = self.page(["a", "b"])
        self.assertEqual(out["clusters"], {"a": "Critical", "b": "OK"})
        self.assertEqual(self.row(text, "| [a]")[3], "1 (1 in progress)")

    def test_global_status_follows_the_hardware_and_p0_and_the_workload_p0_and_p1(self):
        self.cluster("p1", "| P1 | COLLSCAN on shop.orders | x |\n| P1 | COLLSCAN on shop.users | x |\n")
        self.cluster("hot", nodes={"n0": metrics(cpu=97)}, report=False)
        self.cluster("near", nodes={"n0": metrics(dirty=17)})
        self.cluster("query", "| P0 | COLLSCAN on shop.orders | x |\n")
        self.cluster("ok")
        out, text = self.page(["p1", "hot", "near", "query", "ok"])
        self.assertEqual({c: self.row(text, f"{c}]" if c != "hot" else "hot")[1:3] for c in out["clusters"]}, {
            "p1": ["O:OK", "W:Warning"], "hot": ["C:Critical", "U:Unknown"], "near": ["W:Warning", "O:OK"],
            "query": ["C:Critical", "C:Critical"], "ok": ["O:OK", "O:OK"]})
        self.assertEqual((out["status"], out["hardware"], out["workload"], out["p0"], out["p1"]), ("Critical", "Critical", "Critical", 1, 2))
        self.assertEqual(self.row(text, "[p1]")[4], "2")
        self.assertNotIn("**[p1]", text)  # nothing to do at once

    def test_only_p1_everywhere_is_a_green_project(self):
        self.cluster("a", "| P1 | COLLSCAN on shop.orders | x |\n")
        self.cluster("b")
        out, text = self.page(["a", "b"])
        self.assertEqual((out["status"], out["hardware"], out["workload"]), ("OK", "OK", "Warning"))
        self.assertIn(f"{ps.SIGNS['OK']} **Global status: OK.**", text)

    def test_incomplete_report_is_not_ok(self):
        self.cluster("a", failed=[{"node": "n1"}])
        self.cluster("b")
        self.assertEqual(self.row(self.page(["a", "b"])[1], "[a]")[1:3], ["U:Unknown", "U:Unknown"])

    def test_resource_evolution(self):
        for back, (cpu, dirty) in enumerate(((96, 17), (60, 17), (40, 3))):
            self.cluster("a", nodes={"n0": metrics(cpu=cpu, dirty=dirty), "n1": metrics()}, DAY=shift(DAY, -back), report=not back)
        self.cluster("b", nodes={"n0": metrics(cpu=30, memory=80)})
        self.cluster("b", nodes={"n0": None}, DAY=shift(DAY, -1), report=False)
        out, text = self.page(["a", "b"])
        self.assertEqual(out["pdf_status"], "ok", out)
        self.assertNotIn("## P0 evolution", text)  # one day with a report; metrics are enough here
        c, w, o = (ps.SIGNS[k] for k in ("Critical", "Warning", "OK"))
        self.assertIn("| Highest peak | Sun 25 Oct | Mon 26 Oct | Tue 27 Oct |", text)
        self.assertIn(f"| CPU (limit 90%) | {o} 40% | {o} 60% | {c} 96% |", text)
        self.assertIn(f"| Memory (limit 75%) | {o} 50% | {o} 50% | {c} 80% |", text)
        self.assertIn(f"| Cache (% of the closest limit) | {o} 84% | {w} 85% | {w} 85% |", text)
        self.assertIn(f"| a | {o} OK | {w} Cache | {c} CPU, Cache | worse |", text)
        self.assertIn(f"| b | - | - | {c} Memory | - |", text)

    def test_days_with_hourly_metrics_only_are_marked_and_not_compared(self):
        """As collected by default: metrics without logs or report, hourly after 48 hours."""
        for name in "ab":
            self.cluster(name)
            layout = Layout.from_config(handler.cluster_config(self.config, name))
            for back in (1, 2):
                self.store.put_text(layout.observability(shift(DAY, -back), "n0", "metrics"),
                                    json.dumps({**metrics(cpu=95), "window": {"granularity": "PT1H"}}), "x")
        out, text = self.page(["a", "b"])
        self.assertEqual(out["pdf_status"], "ok", out)
        self.assertIn("| Highest peak | ~Sun 25 Oct | ~Mon 26 Oct | Tue 27 Oct |\n", text)
        self.assertIn(f"| a | {ps.SIGNS['Critical']} CPU | {ps.SIGNS['Critical']} CPU | {ps.SIGNS['OK']} OK |\n", text)
        self.assertNotIn("Since the day before", text)
        self.assertIn("~: day judged on hourly metrics", text)
        self.assertNotIn("## P0 evolution", text)

    def test_limits_of_the_configuration_are_shown(self):
        self.config["resource_thresholds"] = {"memory_percent": 90}
        for back in (0, 1):
            self.cluster("a", nodes={"n0": metrics(memory=80)}, DAY=shift(DAY, -back))
        self.cluster("b")
        out, text = self.page(["a", "b"])
        self.assertEqual(out["status"], "OK")
        self.assertIn("| Memory (limit 90%) |", text)

    def test_change_of_the_hardware_status(self):
        day = lambda status, *issues: {"status": status, "issues": list(issues), "hourly": False}  # noqa: E731
        for expected, line in (("same", [day("OK"), day("OK")]), ("worse", [day("OK"), day("Warning", "Cache")]),
                               ("worse", [day("Critical", "CPU"), day("Critical", "CPU", "Memory")]),
                               ("better", [day("Critical", "CPU"), day("OK")]), (None, [None, day("OK")]),
                               (None, [day("OK"), day("Unknown")]), (None, [day("OK")]),
                               (None, [{**day("Critical", "CPU"), "hourly": True}, day("OK")])):
            self.assertEqual(ps.resource_change(line), expected, line)

    def week(self):
        """a: 1 P0 more each day; b: no report two days before."""
        for back in range(4):
            day = shift(DAY, -back)
            self.cluster("a", "".join(f"| P0 | COLLSCAN on `shop.c{c}` | x |\n" for c in "wxyz"[:4 - back]), DAY=day)
            if back != 2:
                self.cluster("b", DAY=day)

    def test_p0_evolution(self):
        self.week()
        out, text = self.page(["a", "b"])
        table = text[text.index("## P0 evolution"):text.index("## What needs")]
        self.assertIn("| Cluster | Sat 24 Oct | Sun 25 Oct | Mon 26 Oct | Tue 27 Oct |", table)  # days without any report: not shown
        self.assertIn("| **All clusters** | 1 | 2 * | 3 | 4 |", table)
        self.assertIn("| a | 1 | 2 | 3 | 4 |", table)
        self.assertIn("| b | 0 | - | 0 | 0 |", table)
        self.assertIn("not zero", text)

    def test_change_needs_two_complete_days(self):
        from agent.project_pdf import change
        self.assertEqual([change([1, 3]), change([3, 3]), change([None, 3]), change([3]), change([1, 3], [False, True])],
                         [2, 0, None, None, None])

    def test_pdf_content(self):
        self.week()
        self.config["group_name"] = "Shop <prod> & co"
        out, _ = self.page(["a", "b"])
        self.assertEqual((out["pdf_status"], out["pdf_pages"]), ("ok", 2))
        from pypdf import PdfReader
        pages = PdfReader(str(self.root / PDF)).pages
        page, text = pages[0], "".join(p.extract_text() for p in pages)
        for expected in ("GLOBAL STATUS", "HARDWARE", "WORKLOAD", "FINDINGS", "Resource evolution", "limit 75%", "+1 since the day before", "P0 evolution", "Shop <prod> & co",
                         "shop.cw", "and 1 more", "How to read this page"):
            self.assertIn(expected, text)
        drawn = page.get_contents().get_data().decode("latin-1")
        rgb = lambda h: " ".join(f"{int(h[i:i + 2], 16) / 255:.6f}".rstrip("0").lstrip("0") for i in (1, 3, 5))  # noqa: E731
        from agent import project_pdf
        for color in (project_pdf.RED, project_pdf.GREEN):
            self.assertIn(rgb(color) + " rg", drawn)

    def test_many_clusters_and_long_names_fit(self):
        for i in range(45):
            for back in (0, 1):
                self.cluster(f"c{i:02d}-" + "very-long-name" * 4, "| P0 | " + "Long finding " * 40 + "| x |\n", DAY=shift(DAY, -back))
        out, _ = self.page([p.name for p in (self.root / "p").iterdir() if p.name.startswith("c")])
        self.assertEqual(out["pdf_status"], "ok", out)

    def test_reported_days_are_listed(self):
        import contextlib
        import io
        self.week()
        targets = [(c, handler.cluster_config(self.config, c)) for c in "ab"]
        with mock.patch.object(handler, "cluster_targets", return_value=targets), \
                mock.patch("agent.providers.load_config", return_value=self.config), \
                contextlib.redirect_stdout(io.StringIO()) as printed:
            ps.main(["--days", shift(DAY, -2), DAY])
        self.assertEqual(printed.getvalue().splitlines(), ["  2026-10-25: 1 of 2 cluster(s) reported; no report: b",
                                                          "  2026-10-27: 2 of 2 cluster(s) reported"])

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
        self.assertEqual(self.row(self.page(["a", "b"])[1], "[a]")[7], "C:dirty fill 22.0% (limit 20%)")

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
