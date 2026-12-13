# log-trend-graphs

Hourly slow-operation trend graph for one MongoDB node, drawn from its log extract (parser 1.10 or later):
CPU time, disk read and disk written by slow operations per trend bucket, each bar split into the bucket's
top 3 query hashes. See [SKILL.md](SKILL.md) for the input fields, output, safety rules, API and CLI.

Used by the pipeline as node report APPENDIX 4 (`MONGODB_LOG_DIAG_TREND_GRAPHS_ENABLED`, default on).
