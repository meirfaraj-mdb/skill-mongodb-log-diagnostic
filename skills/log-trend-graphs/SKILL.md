---
name: log-trend-graphs
description: Draw the hourly trend graphs of one MongoDB node from its log extract (extractionOccurence.json) - CPU time, disk bytes read and disk bytes written by slow operations per trend bucket, each bar split into the bucket's top 3 query hashes (parser 1.10 or later), and the connections created and closed per bucket with the peak open count (parser 1.11 or later) - and build a Markdown appendix with the embedded PNGs and tables. Use for the node report APPENDIX 4, or whenever someone asks which query hash used the most CPU or disk, or when connections spiked, in a given hour.
---

# Log trend graphs

Turns the `trends` buckets of the log extract into two PNGs plus Markdown tables. No network, no credentials,
no raw log access.

## Input (extract parser >= 1.10)
Each `trends[]` bucket (`metadata.bucket_minutes`, 60 by default) carries, for slow operations only:

| Field | Meaning |
|---|---|
| `slow_cpu_nanos_total` | CPU time (`cpuNanos`) of the bucket's slow operations |
| `slow_storage_bytes_read_total` / `slow_storage_bytes_written_total` | `storage.data.bytesRead` / `bytesWritten` |
| `slow_storage_time_reading_micros_total` / `slow_storage_time_writing_micros_total` | time spent reading / writing |
| `top_cpu_query_hashes` | up to 3 `{query_hash, namespace, cpu_nanos, count}`, largest first |
| `top_disk_read_query_hashes` | up to 3 `{query_hash, namespace, bytes_read, count}` |
| `top_disk_write_query_hashes` | up to 3 `{query_hash, namespace, bytes_written, count}` |
| `top_query_hashes_capped_ops` | operations of hashes beyond the per-bucket table cap (still in the totals) |

Totals are exact sums over every slow record of the bucket. Fields are present only when non-zero. A hash is
ranked per `(query_hash, namespace)`; operations without a hash appear with `query_hash: null`.

Since parser 1.11 a bucket also carries `connections_created` (Connection accepted, id 22943),
`connections_closed` (Connection ended, id 22944) and `connections_open_max` (highest `connectionCount` logged).

## Output
- **Graph** (one PNG, three panels: CPU, disk read, disk written; panels without data are left out):
  - one stacked bar per bucket; from the bottom, the bucket's top 1, 2 and 3 query hashes, then the rest in grey;
  - one colour per hash, the same in every bar and every panel (up to 10 colours, other hashes hatched grey);
  - the 3 highest buckets of each panel are labelled with their total and top hash;
  - the legend names each colour (`hash · namespace`).
- **Tables:** per bucket, slow operations and the total plus top hash (with its share) of each metric; then the
  hashes shown in the graph with their summed values.
- **Connections graph** (second PNG): per bucket, a bar of connections created and a bar of connections closed,
  the 3 highest bars of each labelled; a line (right axis) with the highest open-connection count logged in the
  bucket. Then a table of the 8 busiest buckets (created, closed, net, peak open).
- **Time axis** (both graphs): the hour only under each bar (`HH`, or `HH:MM` for buckets under an hour); the
  date is written once below the hours, at the first bucket and at each date change, with a dotted separator.
  Up to 60 buckets every hour is labelled, beyond that every 2nd, 3rd... so labels never overlap.

## Safety
- Only query hashes, namespaces and numbers are shown: no query shape, literal, application name or IP.
- Hashes on `admin.`, `config.`, `local.`, `*.system.*` and `__mdb_internal*` namespaces are never named; their
  cost stays in the grey "rest".
- Only slow operations (log `Slow query` records) are counted, never the whole workload; the appendix says so.

## API (`scripts/trend_graphs.py`)
- `build_appendix(extract, title, embed=True, png_path=None)` -> `{"status", "markdown", "reason", "slow_status",
  "connections_status"}`; `status` is `rendered`, `tables_only` (no matplotlib, or rendering failed: `reason` says
  why), `not_extracted` (the Markdown asks to re-extract) or `no_data` (`markdown` is None). Each part is built on
  its own: a 1.10 extract gets the slow-operation graph and a note that connections need parser 1.11.
  With `png_path`, the connections PNG is written next to it as `<name>-connections.png`.
- `plan(extract)`, `render_png(plan, path, title)`, `appendix_markdown(plan, data_uri, title)`,
  `connection_plan(extract)`, `render_connections_png(plan, path, title)`, `connections_markdown(plan, data_uri,
  title)`, `available()`.
- Requires `matplotlib` for the graph (Pillow, installed with it, palette-compresses the PNG). Without it, the
  tables are still produced and nothing raises.

## CLI
```
python3 scripts/trend_graphs.py extractionOccurence.json --png trend.png --title "Node shard-00-01"
python3 scripts/trend_graphs.py extractionOccurence.json --md appendix.md   # Markdown with the embedded PNG
```

## Pipeline
`agent/report_stage.py` adds the result as `### APPENDIX 4 — Hourly trends (log): slow operations and connections` in every node
report (`MONGODB_LOG_DIAG_TREND_GRAPHS_ENABLED`, default on). The embedded images are removed before a report is
sent to a model (cluster summary), like the other graphs.
