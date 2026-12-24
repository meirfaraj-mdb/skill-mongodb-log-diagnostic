# Manual observability collection (security-restricted environments)

These are standalone scripts for customers who can't give the agent credentials. The customer runs them, reviews the output, and sends the folder. They don't import `agent/` or `skills/`, and they only read data.

| Script | Runs where | Collects | Needs |
|---|---|---|---|
| `atlas_collect_observability.py` | any host with HTTPS to Atlas | process + disk metrics (same 77 measurements the agent requests), Performance Advisor per process, Query Shape Insights for 24 h, cluster drop-index/schema advice | Python 3.9+, standard library only |
| [`curl/01`–`06`](curl/README.md) | any host with HTTPS to Atlas | one feature per folder: processes, logs, metrics, Performance Advisor, Query Shape Insights, cluster advisor | bash or Windows `cmd`, curl |
| [`curl/07`, `08`, `11`](curl/README.md) | jump host with access to each node | `$queryStats`; `$indexStats` and index definitions; `$collStats` | mongosh 2.x; MongoDB 8.0+ for `$queryStats` (7.0.12+ on Atlas) |
| [`curl/09`, `10`](curl/README.md) | any host with HTTPS to Ops Manager | host and disk metrics; Performance Advisor | bash or Windows `cmd`, curl |

The output goes in the same per-node layout the agent reads in `existing_bucket` mode, so the customer can upload the folder into the bucket prefix as is:

```
<out>/<YYYY-MM-DD>/<host_dir>/{queryStats,indexDefinitions,indexStats,collStats,metrics,advisor}/*.json
<out>/<YYYY-MM-DD>/cluster/manifests/*.json        # run receipts: status, windows, errors, file list
```

`<host_dir>` is the sanitized hostname, the same name the log downloader uses. If the folder names have to match your log folders, add the folder name as the last column (`host_dir`) of the hosts file used by the `curl/` scripts.

## 1. MongoDB (mongosh, per node)

Read-only user (minimum):
```js
db.getSiblingDB("admin").createRole({ role: "diagObservability", privileges: [
  { resource: { cluster: true }, actions: ["queryStatsRead", "serverStatus", "listDatabases"] },
  { resource: { db: "", collection: "" }, actions: ["listCollections", "listIndexes", "indexStats", "collStats"] }
], roles: [] })
db.getSiblingDB("admin").createUser({ user: "diag_reader", pwd: passwordPrompt(), roles: ["diagObservability"] })
```
(`clusterMonitor` also works. For HMAC-transformed query stats, add `queryStatsReadTransformed`.)

One script per feature. Each one runs on every `host:port` in `hosts.txt`:

```bash
cd curl
export MDIAG_USER=diag_reader HOSTS_FILE=./hosts.txt MDIAG_OUT=./observability-manual
./07_mongosh_query_stats/run.sh     # $queryStats
./08_mongosh_index_stats/run.sh     # $indexStats + index definitions
./11_mongosh_coll_stats/run.sh      # $collStats
```
- The scripts connect **directly** to each node. `$indexStats` and `$collStats` are node-local.
- Sharded clusters: list each `mongos` too, with type `SHARD_MONGOS`, because routed queries appear in `$queryStats` on the mongos. `08` and `11` skip those lines.
- `07` keeps the top 1000 shapes by total exec time and skips nodes that already have shapes (`MDIAG_REFRESH=1` to collect again). `MDIAG_WT_DETAILS=1` makes `11` keep the full WiredTiger blobs.
- To run one `.js` file on one node without `run.sh`, see [`curl/README.md`](curl/README.md).

## 2. Atlas API

```bash
export ATLAS_PUBLIC_KEY=... ATLAS_PRIVATE_KEY=...        # or ATLAS_CLIENT_ID / ATLAS_CLIENT_SECRET (service account)
python3 atlas_collect_observability.py --group-id <projectId> --cluster-name <cluster> \
        --timezone Asia/Jerusalem --out ./observability-manual
```
- Role: **Project Read Only**. Performance Advisor also needs Project Data Access Read Only. If the key has an IP access list, the IP that runs the script must be on it.
- Window: the last 24 h by default (`--hours`). Use `--log-date YYYY-MM-DD` to match the log day exactly. Query Shape Insights only covers the last 7 days (M10+, MongoDB 8.0+).
- Processes are found from the cluster's SRV prefix. In multi-cluster projects with non-standard names, use `--host-regex` or `--hostnames`.
- QSI is written to `queryStats/query-shape-insights.json`. It's copied to `query-stats.json` only if no mongosh `$queryStats` file is already there. Run mongosh first if you want both.
- Options: `--granularity PT1M|PT5M|PT1H`, `--all-metrics`, `--qsi-details N`, `--kinds metrics,advisor,query_stats,cluster_advisor`, `--ca-file` for TLS-inspecting proxies.

## 3. Ops Manager / Cloud Manager API

```bash
cd curl
export OM_BASE_URL=https://opsmanager:8443 OM_GROUP_ID=<projectId> OM_PUBLIC_KEY=... OM_PRIVATE_KEY=...
export OM_CA_FILE=corp-ca.pem       # only for a private CA
./09_opsmanager_metrics/run.sh --list   # saves the hosts and their hostIds
# write "hostId hostname:port" lines in hosts.txt, then:
./09_opsmanager_metrics/run.sh
./10_opsmanager_advisor/run.sh
```
- The Ops Manager API has no query statistics. Run `07_mongosh_query_stats` for `$queryStats`.
- Disk partition metrics need hardware monitoring on the host. If they're missing, the host metrics are still written.

## Security behaviour of `atlas_collect_observability.py`

The `curl/` scripts are read-only too and keep secrets off the command line, but they **don't redact**: the answers are saved as is and can contain literal values. See the security notes in [`curl/README.md`](curl/README.md).

- Read-only: no writes, no profiler or parameter changes, no document reads.
- Secrets are never written: keys come from env vars or a prompt. Output and receipts never contain keys, tokens or connection strings.
- Redaction (on by default, `--no-redact` to disable) uses the same rules as the agent. Query literals in filters, pipelines, predicates and partial filters become `?`. Client IPs, `remote`, `comment`, raw examples and credential-bearing URIs are dropped. Only the application name of the client is kept.
- HTTPS only, the API host only (pagination can't follow links to another host), and retries with backoff on 429/5xx.
- Each item fails on its own: the error is recorded in the file or receipt, and the exit code is `2` (partial). Data is never made up to fill a gap.
- Review the folder before sharing. `jq` or `grep` on `?` and on your own sensitive field names is a quick check.

## No-Python samples (curl / Windows batch)

[`curl/`](curl/README.md) has one folder per feature, each with a very small `run.sh` (bash + curl) and `run.cmd` (Windows `curl.exe`):
- Atlas: processes, logs, metrics, Performance Advisor, Query Shape Insights with the cluster-wide fallback, cluster advisor.
- mongosh: `$queryStats`, `$indexStats`, `$collStats`.
- Ops Manager: metrics, advisor.

[`curl/README.md`](curl/README.md) also lists the API-key roles and database privileges each feature needs.
