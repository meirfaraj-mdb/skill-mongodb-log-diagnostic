"""Cluster summary: numbered links to node report sections and the Related documents end section."""
import json
import re
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for _name in ("offline_cve",):
    sys.modules.setdefault("agent." + _name, types.ModuleType("agent." + _name))
_oc = sys.modules["agent.offline_cve"]
if not hasattr(_oc, "check"):
    _oc.check = lambda payload: {"matches": []}
    _oc.load_catalog = lambda: {}
    _oc.check_server = lambda p, **k: {"matches": [], "match_count": 0, "status": "no_match_in_snapshot"}

from agent import notifications, report_stage, summary_links as sl  # noqa: E402
from agent.common import Layout  # noqa: E402

DAY = "2026-11-02"
NODES = ["atlas-x-shard-00-00", "atlas-x-shard-00-01"]
LAYOUT = Layout("atlas-logs")
NODE_REPORT = """# MongoDB Log Diagnostic — node `{node}`

## Executive summary

COLLSCAN on shop.orders.

## 3. Prioritized findings

### P2 — COLLSCAN on `shop.orders` (query hash ABCDEF12)

1,204 slow operations, ratio 52,000.

### Authentication failures

310 AuthenticationFailed from one client.

## Slow queries

```
## not a heading
```

## Slow queries
"""


class Store:
    def __init__(self, items=None):
        self.items = dict(items or {})

    def exists(self, key): return key in self.items
    def get_text(self, key):
        v = self.items[key]
        return v if isinstance(v, str) else json.dumps(v)
    def list_keys(self, prefix): return [k for k in self.items if k.startswith(prefix)]
    def uri(self, key): return "mock://" + key
    def put_text(self, key, value, content_type):
        self.items[key] = value
        return self.uri(key)


def results():
    return [{"node": n, "log_name": "mongodb", "report_md": NODE_REPORT.format(node=n)} for n in NODES]


class Llm:
    """Node reports: fixed Markdown. Cluster summary: cites the COLLSCAN section by its R id, not auth."""
    def __init__(self):
        self.cluster_calls = []

    def generate(self, system, user):
        if "Cluster `" not in user:
            node = re.search(r"`(atlas-[^`]+)`", user).group(1)
            return NODE_REPORT.format(node=node)
        self.cluster_calls.append((system, user))
        rid = re.search(r"^(R\d+) \| atlas-x-shard-00-00/mongodb \| ### P2 — COLLSCAN", user, re.M).group(1)
        return ("## Executive summary\n\n- Unindexed orders query [R999].\n\n## Prioritized findings\n\n"
                "| Priority | Key | Finding | Nodes | Evidence | Impact | Recommended action | Confidence |\n"
                "|---|---|---|---|---|---|---|---|\n"
                f"| P2 | collscan-shop.orders-abcdef12 | COLLSCAN on `shop.orders` [{rid}] | both | hash ABCDEF12 | "
                "latency | Test an index candidate with explain | High |\n"
                "| P2 | auth-failures | Repeated authentication failures | node-1 | 310 AuthenticationFailed | "
                "login errors | Rotate the failing client credentials | Medium |\n")


def store_with_extracts():
    items = {}
    for host in NODES:
        items[LAYOUT.extract(DAY, host, "mongodb", "extractionOccurence.json")] = {"slow": {"operations": []}}
    return Store(items)


CFG = {"prefix": "atlas-logs", "cluster_name": "Cluster0", "expected_node_count": 2, "environment": "production"}


class UnitTest(unittest.TestCase):
    def test_slugs_and_paths(self):
        used = {}
        self.assertEqual(sl.slugify("3. Prioritized **findings**", used), "3-prioritized-findings")
        self.assertEqual(sl.slugify("P2 — COLLSCAN on `shop.orders`", used), "p2--collscan-on-shoporders")
        self.assertEqual(sl.slugify("Slow queries", used), "slow-queries")
        self.assertEqual(sl.slugify("Slow queries", used), "slow-queries-1")
        self.assertEqual(sl.node_report_path("host:27017", "mongodb"), "../../host%3A27017/reports/mongodb/report.md")

    def test_code_fence_is_not_a_section(self):
        titles = [h["title"] for h in sl.headings(NODE_REPORT.format(node="n"))]
        self.assertNotIn("not a heading", titles)
        self.assertEqual(titles.count("Slow queries"), 2)

    def test_tokens_become_small_numbered_links(self):
        index = sl.SectionIndex(results())
        rid = next(s["id"] for s in index.sections if s["title"].startswith("P2"))
        out, count = sl.add_links(f"Text [{rid}] and bad [R999].\n", index)
        self.assertEqual(count, 1)
        self.assertIn("[¹](../../atlas-x-shard-00-00/reports/mongodb/report.md#p2--collscan-on-shoporders-query-"
                      "hash-abcdef12 \"atlas-x-shard-00-00 › P2 — COLLSCAN on shop.orders query hash ABCDEF12\")",
                      out)
        self.assertNotIn("R999", out)

    def test_uncited_finding_is_linked_by_error_or_hash(self):
        md = ("| Priority | Finding | Evidence |\n|---|---|---|\n"
              "| P1 | Repeated authentication failures | 310 AuthenticationFailed |\n")
        out, count = sl.add_links(md, sl.SectionIndex(results()))
        self.assertEqual(count, 2)  # one section per node
        row = out.splitlines()[2]
        self.assertIn("Repeated authentication failures [¹](../../atlas-x-shard-00-00/reports/mongodb/report.md"
                      "#authentication-failures", row)
        self.assertEqual(notifications.parse_findings(out, "x")[0]["finding"], "Repeated authentication failures")

    def test_links_do_not_change_fingerprints(self):
        plain = "| Priority | Finding |\n|---|---|\n| P0 | COLLSCAN on `shop.orders` hash ABCDEF12 |\n"
        linked, _ = sl.add_links(plain, sl.SectionIndex(results()))
        self.assertNotEqual(plain, linked)
        fp = lambda md: notifications.fingerprint(notifications.parse_findings(md, "x")[0], "p", "c")  # noqa: E731
        self.assertEqual(fp(plain), fp(linked))


class EndToEndTest(unittest.TestCase):
    def test_summary_links_and_related_documents(self):
        store, llm = store_with_extracts(), Llm()
        report_stage.run({**CFG, "jira_mode": "off", "slack_mode": "off"}, DAY, store=store, llm=llm)
        system, user = llm.cluster_calls[0]
        self.assertIn("NODE REPORT LINKS", system)
        self.assertIn('<document label="node_report_sections"', user)
        self.assertIn("Keep every table row short", system)
        self.assertIn("| Query hash |", system)
        summary = store.get_text(LAYOUT.cluster_report(DAY, "cluster-summary.md"))
        rows = [ln for ln in summary.splitlines() if ln.startswith("| P2")]
        self.assertIn("[¹](../../atlas-x-shard-00-00/reports/mongodb/report.md#p2--collscan", rows[0])
        self.assertIn("#authentication-failures", rows[1])  # uncited by the model: matched by error
        self.assertNotIn("R999", summary)
        related = summary.split(sl.RELATED_START)[1]
        self.assertTrue(summary.rstrip().endswith(sl.RELATED_END))
        for node in NODES:
            self.assertIn(f"- [{node} · mongodb](../../{node}/reports/mongodb/report.md)", related)
        self.assertIn("**Detail references**", related)
        self.assertIn("- ¹ [atlas-x-shard-00-00 › P2 — COLLSCAN", related)
        self.assertIn("Jira notifications are not enabled.", related)

    def test_notify_rerun_lists_files_and_is_idempotent(self):
        store = store_with_extracts()
        conf = {**CFG, "jira_mode": "json", "jira_project_key": "OPS", "jira_priorities": "P2",
                "slack_mode": "json", "slack_priorities": "P2"}
        report_stage.run(conf, DAY, store=store, llm=Llm())
        key = LAYOUT.cluster_report(DAY, "cluster-summary.md")
        first = store.get_text(key)
        related = first.split(sl.RELATED_START)[1]
        self.assertIn("[jira-issues.json](jira-issues.json)", related)
        self.assertIn("[notifications.json](notifications.json) — status ok", related)
        self.assertIn("[slack-messages.json](slack-messages.json)", related)
        self.assertEqual(first.count(sl.RELATED_START), 1)
        notifications.run(conf, DAY, store=store)  # --stage notify
        second = store.get_text(key)
        self.assertEqual(second.count(sl.RELATED_START), 1)
        self.assertEqual(first.split(sl.RELATED_START)[0], second.split(sl.RELATED_START)[0])

    def test_related_section_lists_jira_tickets(self):
        md = "## Executive summary\n\nok\n"
        out = sl.render_related(md, [{"node": "n0", "log_name": "mongodb"}],
                                {"status": "ok", "jira": {"created": [{"key": "OPS-1", "url": "https://j/browse/OPS-1",
                                                                       "finding": "COLLSCAN on orders"}],
                                                          "existing": [{"key": "OPS-2", "url": "https://j/browse/OPS-2"}],
                                                          "ignored": [{"key": "OPS-3", "finding": "TLS warnings"}]}},
                                {"notifications.json"})
        self.assertIn("- [OPS-1](https://j/browse/OPS-1) — created — COLLSCAN on orders", out)
        self.assertIn("- [OPS-2](https://j/browse/OPS-2) — open", out)
        self.assertIn("- OPS-3 — ignored — TLS warnings", out)

    def test_related_section_explains_missing_notifications(self):
        failed = sl.render_related("", [], {"status": "failed", "error": "AccessDenied on ledger.json"}, set())
        self.assertIn("Notification step failed, no Jira issue generated", failed)
        self.assertIn("- Notification step failed: AccessDenied on ledger.json", failed)
        self.assertNotIn("not enabled", failed)
        skipped = sl.render_related("", [], {"status": "ok", "jira_mode": "off", "slack_mode": "json",
                                             "not_configured": {"jira": "MONGODB_LOG_DIAG_JIRA_BASE_URL (https://...) is not set"},
                                             "jira": {"mode": "off"}, "slack": {"mode": "json"}},
                                    {"notifications.json"})
        self.assertIn("- Jira skipped: MONGODB_LOG_DIAG_JIRA_BASE_URL (https://...) is not set.", skipped)

    def test_default_run_lists_json_exports(self):
        store, llm = store_with_extracts(), Llm()
        report_stage.run({**CFG, "jira_priorities": "P2", "slack_priorities": "P2"},  # no JIRA_PROJECT_KEY needed
                         DAY, store=store, llm=llm)
        related = store.get_text(LAYOUT.cluster_report(DAY, "cluster-summary.md")).split(sl.RELATED_START)[1]
        self.assertIn("[jira-issues.json](jira-issues.json)", related)
        self.assertIn("[slack-messages.json](slack-messages.json)", related)
        self.assertNotIn("not enabled", related)

    def test_disabled(self):
        store, llm = store_with_extracts(), Llm()
        llm.generate = lambda s, u, _g=llm.generate: (_g(s, u) if "Cluster `" not in u else
                                                      "## Executive summary\n\nok [R1]\n")
        report_stage.run({**CFG, "cluster_summary_links": False}, DAY, store=store, llm=llm)
        summary = store.get_text(LAYOUT.cluster_report(DAY, "cluster-summary.md"))
        self.assertNotIn("[¹](", summary.split(sl.RELATED_START)[0])  # no numbered links in the text
        self.assertIn(sl.RELATED_START, summary)  # Related documents is always written (cluster level)
        self.assertIn("**Node reports**", summary.split(sl.RELATED_START)[1])


if __name__ == "__main__":
    unittest.main()
