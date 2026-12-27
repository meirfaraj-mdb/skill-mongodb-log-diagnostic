"""Jira tickets link the documents themselves at the right section, and explain high resource usage episodes."""

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import jira_documents as jd  # noqa: E402
from agent.common import Layout  # noqa: E402

DAY = "2026-11-02"
LAYOUT = Layout("atlas-logs")

SUMMARY = """# Cluster summary

## 1. Executive summary

- Two risks.

## 3. Prioritized findings

| Priority | Key | Finding | Nodes | Query hash | Evidence | Impact | Recommended action | Confidence |
|---|---|---|---|---|---|---|---|---|
| P0 | collscan | COLLSCAN on `shop.orders` | node-0 | `ABCDEF12` | 1,204 ops | p99 4 s | index | High |
| P0 | high-cpu | High CPU on the primary | node-0, node-1 | - | CPU 97% | latency | fix scans | Medium |
"""

NODE_REPORT = """# MongoDB Log Diagnostic

## 1. Executive summary

```
## not a heading
```

## 3. Prioritized findings

text

## 7. High resource usage investigation

### A — CPU

## APPENDIX

#### Log query hash `ABCDEF12` — `shop.orders`
"""

EPISODE = {
    "start_utc": "2026-11-02T10:00:00+00:00", "end_utc": "2026-11-02T10:25:00+00:00", "duration_minutes": 25,
    "peak": 97.3, "basis": "average",
    "correlated": {"slow_operations": [{"namespace": "shop.orders", "query_hash": "abcdef12",
                                        "plan_summary": "COLLSCAN", "occurrences_in_window": 410,
                                        "duration_ms_total": 912000, "docs_examined_total": 51000000,
                                        "collscan_group": True}],
                   "errors": []},
    "workload": {"verdict": "no_volume_change"},
}


def analysis(*eps):
    return {"triggered": ["cpu"], "cpu": {"status": "triggered", "peak_episodes_over_90": list(eps),
                                          "sustained_episodes_over_70_for_20min": []},
            "memory": {"status": "not_triggered", "episodes_over_75": []}, "disk": {"status": "no_data"}}


class Store:
    def __init__(self, items):
        self.items = dict(items)

    def exists(self, key):
        return key in self.items

    def get_text(self, key):
        return self.items[key]

    def uri(self, key):
        return "gs://bucket/" + key


def store(resource=None):
    items = {LAYOUT.cluster_report(DAY, "cluster-summary.md"): SUMMARY,
             LAYOUT.cluster_report(DAY, "manifest.json"): json.dumps(
                 {"reports": [{"node": "node-0", "log_name": "mongodb"}, {"node": "node-1", "log_name": "mongodb"}]})}
    for node in ("node-0", "node-1"):
        items[LAYOUT.report(DAY, node, "mongodb", "report.md")] = NODE_REPORT
        if resource and node in resource:
            items[LAYOUT.report(DAY, node, "mongodb", jd.RESOURCE_FILE)] = json.dumps(resource[node])
    return Store(items)


def item(**kw):
    return {"priority": "P0", "finding": "", "key": "", "nodes": "", "query_hash": "", "evidence": "",
            "origin": "cluster-summary.md", "fingerprint": "f", **kw}


def ref(label, url):
    return f"[{label}|{url}]"


class AnchorTest(unittest.TestCase):
    def test_markdown_and_pdf_anchors(self):
        md = jd.headings(NODE_REPORT, pdf=False)
        pdf = jd.headings(NODE_REPORT, pdf=True)
        self.assertIn(("3. Prioritized findings", "3-prioritized-findings"), md)
        self.assertEqual(md[0][1], "mongodb-log-diagnostic")  # H1 kept in Markdown
        self.assertNotIn("mongodb-log-diagnostic", [a for _, a in pdf])  # PDF banner: no destination
        self.assertNotIn("not a heading", " ".join(t for t, _ in md))  # fenced line ignored

    def test_fragment_format(self):
        self.assertEqual(jd.with_anchor("https://x/r.pdf", "3-prioritized-findings", True),
                         "https://x/r.pdf#nameddest=3-prioritized-findings")
        self.assertEqual(jd.with_anchor("https://x/r.md", "a", False), "https://x/r.md#a")
        self.assertEqual(jd.with_anchor("https://x/r.md", None, False), "https://x/r.md")


class DocumentsTest(unittest.TestCase):
    def test_query_finding_links_summary_and_node_appendix_never_a_directory(self):
        it = item(finding="COLLSCAN on `shop.orders`", nodes="node-0", query_hash="ABCDEF12")
        jd.attach({"pdf_export": False}, store(), LAYOUT, DAY, [it], ["cluster-summary.md"])
        docs = it["documents"]
        self.assertEqual(len(docs), 2)
        self.assertTrue(docs[0]["url"].endswith("cluster/reports/cluster-summary.md#3-prioritized-findings"))
        self.assertIn("node-0/reports/mongodb/report.md#log-query-hash-abcdef12--shoporders", docs[1]["url"])
        self.assertIn("query hash ABCDEF12 (Markdown)", docs[1]["label"])
        text = jd.description_sections(it, {"cluster summary": "https://x/s.md", "trend alerts": "https://x/t.json",
                                            "cluster reports": "https://x/cluster/reports/"}, ref)
        self.assertNotIn("cluster/reports/|", text)
        self.assertNotIn("https://x/s.md", text)  # replaced by the anchored document
        self.assertIn("[trend alerts|https://x/t.json]", text)

    def test_pdf_preferred_when_generated(self):
        from agent import report_pdf_export
        pdf_key = LAYOUT.cluster_report(DAY, "pdf/report-node-0-mongodb.pdf")
        with mock.patch.object(report_pdf_export, "link_keys", return_value={
                "node-0/reports/mongodb/report.md": pdf_key}):
            it = item(finding="COLLSCAN", nodes="node-0", query_hash="ABCDEF12")
            jd.attach({}, store(), LAYOUT, DAY, [it], ["cluster-summary.md"])
        node_doc = it["documents"][1]
        self.assertTrue(node_doc["pdf"])
        self.assertIn("report-node-0-mongodb.pdf#nameddest=log-query-hash-abcdef12--shoporders", node_doc["url"])
        self.assertTrue(node_doc["label"].endswith("(PDF)"))
        self.assertTrue(it["documents"][0]["url"].endswith(".md#3-prioritized-findings"))  # no summary PDF

    def test_resource_finding_links_resource_section(self):
        it = item(finding="High CPU on the primary", nodes="node-0, node-1")
        jd.attach({"pdf_export": False}, store({"node-0": analysis(EPISODE)}), LAYOUT, DAY, [it],
                  ["cluster-summary.md"])
        self.assertEqual(len(it["documents"]), 3)
        self.assertTrue(it["documents"][1]["url"].endswith("#7-high-resource-usage-investigation"))


class ResourceAnalysisTest(unittest.TestCase):
    def test_common_cause_across_episodes(self):
        later = {**EPISODE, "start_utc": "2026-11-02T14:00:00+00:00", "end_utc": "2026-11-02T14:10:00+00:00",
                 "duration_minutes": 10, "peak": 93.0}
        it = item(finding="High CPU on the primary", nodes="node-0, node-1")
        res = {"node-0": analysis(EPISODE, later), "node-1": analysis({**EPISODE, "correlated": {}, "workload": {}})}
        jd.attach({"pdf_export": False}, store(res), LAYOUT, DAY, [it], ["cluster-summary.md"])
        text = it["resource_analysis"]
        self.assertIn("h3. High resource usage: probable cause of each episode", text)
        self.assertIn("*Probable common cause:* Unindexed scan (COLLSCAN) on {{shop.orders}} (query hash "
                      "{{ABCDEF12}}, COLLSCAN) - correlates with 2 of 3 episode(s) on node-0.", text)
        self.assertIn("*Next step:* Fix query hash {{ABCDEF12}}", text)
        self.assertIn("|node-0|CPU|2026-11-02 10:00 - 10:25 (25 min)|97.3%|", text)
        self.assertIn("|node-1|CPU|", text)
        self.assertIn("Not identified from the logs", text)  # node-1 episode without log activity
        self.assertIn("no traffic increase", text)
        rows = [ln for ln in text.splitlines() if ln.startswith("|node")]
        self.assertTrue(all(ln.count("|") == 7 for ln in rows))  # no stray pipe breaks the Jira table

    def test_overlapping_peak_and_sustained_count_once(self):
        a = analysis(EPISODE)
        a["cpu"]["sustained_episodes_over_70_for_20min"] = [{**EPISODE, "start_utc": "2026-11-02T09:50:00+00:00",
                                                              "duration_minutes": 35}]
        self.assertEqual(len(jd.episodes(a)), 1)

    def test_other_causes(self):
        mem = {"start_utc": "2026-11-02T03:00:00+00:00", "end_utc": "2026-11-02T03:30:00+00:00",
               "duration_minutes": 30, "peak": 82.0, "correlated": {},
               "at_peak": {"connections": 3000, "connection_memory_estimate_mb": 3000,
                           "connection_memory_share_percent": 18.0}}
        self.assertEqual(jd.probable_cause("Memory", mem)["kind"], "connections")
        hot = {**EPISODE, "contention": {"verdict": "hot_document_contention_likely", "reason": "12k conflicts"}}
        self.assertEqual(jd.probable_cause("CPU", hot)["kind"], "contention")
        traffic = {"correlated": {}, "workload": {"verdict": "volume_increase",
                                                   "increased": [{"metric": "OPCOUNTER_QUERY", "ratio": 2.5}]}}
        self.assertIn("op query x2.5", jd.probable_cause("CPU", traffic)["evidence"])

    def test_missing_metrics_is_explained(self):
        it = item(finding="Memory pressure", nodes="node-1")
        jd.attach({"pdf_export": False}, store(), LAYOUT, DAY, [it], ["cluster-summary.md"])
        self.assertIn("resource analysis missing for node-1", it["resource_analysis"])

    def test_non_resource_item_has_no_analysis(self):
        it = item(finding="COLLSCAN", nodes="node-0", evidence="CPU: 3 s")  # CPU metric in evidence only
        jd.attach({"pdf_export": False}, store(), LAYOUT, DAY, [it], ["cluster-summary.md"])
        self.assertNotIn("resource_analysis", it)


if __name__ == "__main__":
    unittest.main()
