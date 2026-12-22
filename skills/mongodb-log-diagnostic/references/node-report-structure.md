# Node report structure (overrides the section order of analysis-prompt.md)

Write the node report sections **in this order, with these titles** (level-2 headings `## N. Title`).
Omit a section only where this file says so; never add a top-level section that is not listed here
(put extra analysis as a `###` subsection of the section it belongs to). References to "section 10" or
"section 11" in analysis-prompt.md mean the MongoDB server CVE section and the driver section below.
The pipeline re-orders and renumbers the sections into this order, so any other order is lost.

1. **Executive summary**
   - One opening sentence: the overall risk level and confidence, **in bold**.
   - Then 3 to 6 bullets, one line each, most severe first. Each bullet starts with its priority and the
     **key fact in bold** (component, namespace, query hash, count or duration), then the action in a few words.
   - No table, no paragraph longer than two lines, no repetition of the detailed evidence.
2. **Scope, inputs, data quality and historical comparison**
   - At most 6 short bullets: input file, parser/schema version, log time range (UTC), records processed /
     skipped, and only the data-quality issues that limit the analysis.
   - Then the `Historical comparison` table (n-1 / n-8, same columns as today) when at least one baseline is
     supplied; otherwise one line saying no baseline was supplied. Keep interpretation to the table's last column.
3. **Prioritized findings** - one table with exactly these columns:

   | Priority | Finding | Query hash | Evidence | Impact | Recommended resolution | Confidence |
   |---|---|---|---|---|---|---|

   `Query hash`: for a finding about a slow query or any issue tied to a query, the log `query_hash` (or Query
   Shape Insights `queryShapeHash`) exactly as logged, each in backticks (at most 3); `-` when the finding is
   not about a query. The pipeline turns each hash into a link to its redacted query form in the APPENDIX
   ("Reported query hashes and redacted query forms"), so never write a query shape in the table.
4. **Confirmed error findings**
5. **Query and latency analysis** (index review, workload queries and trends go here as `###` subsections)
6. **Causal assessment**
7. **High resource usage investigation** (only when metrics are supplied)
8. **Write contention (hot document)** - only when `concurrency_findings.totals.write_conflicts` is at least
   1,000 for the day; otherwise omit the section (the pipeline removes it). This placement overrides the
   concurrency instruction to put it "right after the executive summary". When conflicts were not extracted
   (older parser), say so in one line under Limitations.
9. **MongoDB server version and CVE review**
10. **Driver compatibility and CVE review** (omitted when no customer-owned driver is in scope)
11. **Recommended execution order**
12. **Validation plan**
13. **Limitations**
14. **APPENDIX** - appended by the pipeline; never write it yourself.

Refer to other sections by title, not by number.
