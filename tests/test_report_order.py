import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from agent import report_order  # noqa: E402

# Model output in the order of the old analysis prompt, plus sections the pipeline appends at the end.
REPORT = """# MongoDB Log Diagnostic — Issues and Resolution

Node `shard-00-01`, log day 2026-12-21.

## 1. Executive summary

**Overall risk: high (confidence medium).**

- **P1** COLLSCAN on `shop.orders` (hash `ABCDEF12`): add a candidate index.

## Write contention (hot document)

One hot document on `shop.counters`.

## 2. Scope, inputs, and data quality

- Parser 1.11, 2026-12-21 00:00-23:59 UTC.

## Historical comparison

| Signal | Current | n-1 (yesterday) | Change vs n-1 | n-8 (one week ago) | Change vs n-8 | Interpretation / limitation |
|---|---:|---:|---:|---:|---:|---|
| Slow ops | 120 | 100 | +20% | 90 | +33% | comparable |

## 3. Prioritized findings

| Priority | Finding | Evidence | Impact | Recommended resolution | Confidence |
|---|---|---|---|---|---|
| P1 | COLLSCAN on shop.orders | 1,200 ops, hash `ABCDEF12`; Query targeting: 5000 | latency | add index | high |
| P2 | Authentication failures | 1,316 AuthenticationFailed, 12345678 bytes | noise | fix credentials | high |

## 4. Confirmed error findings

AuthenticationFailed from one client.

## 5. Query and latency analysis

COLLSCAN details.

## 6. Causal assessment

Two independent problems.

## 7. Recommended execution order

1. Index candidate.

## 8. Validation plan

Measure p95.

## 9. Important limitations

No FTDC.

## 10. MongoDB server version and CVE review

8.0.4, no match in the offline MongoDB server CVE snapshot.

## 11. Driver compatibility and CVE review

```
## not a heading inside a fence
```

## High resource usage investigation

### A — CPU

CPU fine.

## Observability evidence and coverage

Available: index_stats

## Index analysis

| Namespace | Index |
|---|---|
| shop.orders | _id_ |

## APPENDIX

### APPENDIX 3  Reported query hashes and redacted query forms

#### Log query hash `ABCDEF12` — `shop.orders`

```json
{"find": "orders", "filter": {"status": "?"}}
```
"""

EXPECTED_ORDER = [
    "## 1. Executive summary",
    "## 2. Scope, inputs, and data quality",
    "### Historical comparison",
    "## 3. Prioritized findings",
    "## 4. Confirmed error findings",
    "## 5. Query and latency analysis",
    "### Index analysis",
    "## 6. Causal assessment",
    "## 7. High resource usage investigation",
    "## 8. Write contention (hot document)",
    "## 9. MongoDB server version and CVE review",
    "## 10. Driver compatibility and CVE review",
    "## 11. Recommended execution order",
    "## 12. Validation plan",
    "## 13. Important limitations",
    "### Observability evidence and coverage",
    "## APPENDIX",
]


def _headings(md):
    out, fenced = [], False
    for line in md.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and (line.startswith("## ") or (line.startswith("### ") and not line.startswith("### A")
                                                      and "APPENDIX" not in line)):
            out.append(line)
    return out


class ReportOrderTest(unittest.TestCase):
    def test_sections_follow_the_fixed_order(self):
        out, info = report_order.apply(REPORT, {"totals": {"write_conflicts": 5000}})
        self.assertEqual(_headings(out), EXPECTED_ORDER)
        self.assertTrue(info["moved"])
        self.assertEqual(info["dropped"], [])
        self.assertTrue(out.startswith("# MongoDB Log Diagnostic"))
        self.assertIn("## not a heading inside a fence", out)  # fenced line untouched
        self.assertIn("### A — CPU", out)  # subsections of a main section keep their level

    def test_write_contention_dropped_below_1000_conflicts(self):
        out, info = report_order.apply(REPORT, {"totals": {"write_conflicts": 999}})
        self.assertNotIn("Write contention", out)
        self.assertEqual(info["dropped"], ["Write contention (hot document)"])
        self.assertIn("## 8. MongoDB server version and CVE review", out)  # no numbering gap

    def test_write_contention_dropped_without_concurrency_findings(self):
        out, _ = report_order.apply(REPORT, None)
        self.assertNotIn("Write contention", out)

    def test_threshold_is_configurable(self):
        out, _ = report_order.apply(REPORT, {"totals": {"write_conflicts": 500}},
                                    {"write_contention_section_min_conflicts": 100})
        self.assertIn("## 8. Write contention (hot document)", out)

    def test_query_hash_column_added_and_linked_to_appendix(self):
        out, info = report_order.apply(REPORT, {"totals": {"write_conflicts": 5000}})
        table = [l for l in out.splitlines() if l.startswith("| P") or l.startswith("| Priority")]
        self.assertEqual(table[0], "| Priority | Finding | Query hash | Evidence | Impact | Recommended resolution "
                                   "| Confidence |")
        self.assertIn("| COLLSCAN on shop.orders | [`ABCDEF12`](#log-query-hash-abcdef12--shoporders) |", table[1])
        self.assertIn("| Authentication failures | - |", table[2])  # an 8-digit count is not a hash
        self.assertEqual(info["query_hash_rows"], 2)

    def test_existing_query_hash_column_is_linked(self):
        md = ("## Prioritized findings\n\n| Priority | Finding | Query hash | Evidence |\n|---|---|---|---|\n"
              "| P1 | COLLSCAN | `ABCDEF12` | 1,200 ops |\n| P2 | Auth | - | 10 |\n\n## APPENDIX\n\n"
              "#### Log query hash `ABCDEF12` — `shop.orders`\n")
        out, _ = report_order.apply(md)
        self.assertIn("| P1 | COLLSCAN | [`ABCDEF12`](#log-query-hash-abcdef12--shoporders) | 1,200 ops |", out)
        self.assertIn("| P2 | Auth | - | 10 |", out)

    def test_idempotent(self):
        once, _ = report_order.apply(REPORT, {"totals": {"write_conflicts": 5000}})
        twice, info = report_order.apply(once, {"totals": {"write_conflicts": 5000}})
        self.assertEqual(once, twice)
        self.assertFalse(info["moved"])
        self.assertEqual(info["query_hash_rows"], 0)

    def test_strip_numbers_matches_pipeline_section_checks(self):
        from agent.resource_investigation import SECTION_RE
        md = report_order.strip_numbers("## 7. High resource usage investigation\n\n### 7.1 CPU\n")
        self.assertTrue(SECTION_RE.search(md))
        self.assertIn("### 7.1 CPU", md)  # only level-2 headings


if __name__ == "__main__":
    unittest.main()
