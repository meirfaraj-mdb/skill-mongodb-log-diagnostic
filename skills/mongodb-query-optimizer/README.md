# mongodb-query-optimizer (vendored)

Copied unchanged from [mongodb/agent-skills](https://github.com/mongodb/agent-skills/tree/main/skills/mongodb-query-optimizer)
(commit tree `631e81c9c149c00ec6314f8b2621beaeb2fd0d8f`, skill version 1.1.0, Apache-2.0):
`SKILL.md` and `references/*.md` (except `references/log-diagnostic-pipeline.md`). Refresh them by copying the
upstream files again; keep the pipeline overlay.

## How the log-diagnostic pipeline uses it

The upstream skill expects the MongoDB MCP server (`collection-indexes`, `explain`, `find`,
`atlas-get-performance-advisor`). The pipeline has no live tools during report generation, so:

- `references/core-indexing-principles.md`, `references/antipattern-examples.md`,
  `references/aggregation-optimization.md` and `references/update-query-examples.md` are added to the node-report
  system prompt (agent/report_stage.py), followed by `references/log-diagnostic-pipeline.md`, which maps the MCP
  steps to the evidence the pipeline supplies and OVERRIDES the conflicting upstream rules.
- `collection-indexes` -> the `index_review` document built by `agent/index_review.py` from the node's
  `indexDefinitions/index-definitions.json` and `indexStats/index-stats.json` (existing indexes, their usage on
  this node, the ESR candidate of each slow query, indexes the candidate would replace).
- `explain` -> the slow-operation group (planSummary, keys/docs examined, nReturned, sort stage); explain() stays
  a validation step for the customer.
- `atlas-get-performance-advisor` -> the `advisor` evidence (APPENDIX 3) when collected.

Missing files only remove this guidance from the prompt (warning at startup); the report still runs.
