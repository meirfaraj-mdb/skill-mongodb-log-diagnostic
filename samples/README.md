# Local samples

`samples/macos-local-atlas-folder-test.sh` is the **only** local runner. It replaces the former Vertex, AWS and GCP test scripts, `local-atlas-storage.sh` and `restore-vendored-skills.sh`.

```bash
./samples/macos-local-atlas-folder-test.sh                 # asks for a mode
./samples/macos-local-atlas-folder-test.sh --mode atlas     # Atlas API download
./samples/macos-local-atlas-folder-test.sh --mode bucket    # logs already staged, no Atlas keys
./samples/macos-local-atlas-folder-test.sh --mode selftest  # offline tests, no credentials
./samples/macos-local-atlas-folder-test.sh --restore-skills [--source-dir DIR] [--branch BRANCH]
./samples/macos-local-atlas-folder-test.sh --profile prod         # answers from profile "prod"
./samples/macos-local-atlas-folder-test.sh --profile prod --yes   # replay "prod" without questions
./samples/macos-local-atlas-folder-test.sh --list-profiles
./samples/macos-local-atlas-folder-test.sh --copy-profile prod staging   # new "staging" from "prod"
./samples/macos-local-atlas-folder-test.sh --delete-profile prod
./samples/macos-local-atlas-folder-test.sh --force-report   # regenerate reports already stored
./samples/macos-local-atlas-folder-test.sh --all-reports    # with a day count: a report for every day
```

Run it from any directory; it switches to the repository root itself.

## Prerequisites


| Need                                                                                      | When                                                                                   |
| ----------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| macOS, `python3` &gt;= 3.9                                                                | always (`selftest` also runs on Linux; set `ALLOW_NON_MACOS=1` to try the other modes) |
| Atlas API key pair with project read access                                               | `atlas` mode                                                                           |
| AWS credentials (`aws configure` / profile)                                               | S3 storage or Bedrock reports                                                          |
| Google Cloud CLI + ADC login                                                              | GCS storage or Vertex reports                                                          |
| `ANTHROPIC_API_KEY` (asked hidden if unset); optional complete gateway/proxy Messages URL | `anthropic` reports                                                                    |
| Claude Code CLI signed in (`claude`)                                                      | `claude_cli` reports                                                                   |
| ~10 GB free disk and memory for the default Gemma 4 12B model; Xcode command line tools (first `llama-cpp-python` build) | `local` reports (`embedded`, default) |
| A running Ollama or OpenAI-compatible server                                              | `local` reports with runtime `ollama` / `openai` (optional)                            |


The script creates `.venv-local-atlas-folder/` and installs only what the chosen options need. Use `--no-install` on a machine without PyPI access.

## Modes


| Step                                                                | `atlas`  | `bucket`      | `selftest`             |
| ------------------------------------------------------------------- | -------- | ------------- | ---------------------- |
| Storage: local folder / S3 / GCS                                    | asked    | asked         | temporary local folder |
| Download (`--stage download`)                                       | yes      | skipped       | –                      |
| Extract (`--stage extract`)                                         | yes      | yes           | yes (synthetic log)    |
| Observability (Atlas metrics, query shapes, indexStats)             | optional | not available | –                      |
| Reports: `none` / `bedrock` / `vertex` / `anthropic` / `claude_cli` / `local` | optional | optional | – |
| Jira (P0) / Slack (P1): `off` / `json` / `create`·`send`            | optional | optional      | –                      |
| Unit tests + skill shell tests + `bash -n` \+ `compileall`          | –        | –             | yes                    |


Observability reruns reuse what is already stored: a node's `metrics/metrics.json` that covers the complete day (same timezone, granularity and measurements, no 429/5xx error) and a query-stats file with rows are not requested from Atlas again. A day collected while it was still in progress is refreshed. Export `MONGODB_LOG_DIAG_METRICS_SKIP_EXISTING=false` (or run `python -m agent.handler --stage observability --refresh-observability`) to force new calls.

### Dates

Enter `YYYY-MM-DD`, a day count `N` (the last N days ending yesterday), or leave it blank/`yesterday`. Reports and notifications run for the last day only.

With a day count, `--all-reports` writes the reports of every day, oldest first, so the project status page shows the P0 and resource evolution of the whole period. It makes as many times the model calls as there are days; days already reported are kept on a rerun. Notifications are sent for the last day only. The first days have fewer comparisons, because the logs before the period are not collected. At the end, the script lists how many clusters have a report for each day.

Without it, only what the report of the last day reads is collected:

| Day                                      | Collected                                         |
| ---------------------------------------- | ------------------------------------------------- |
| Report day                               | logs, metrics, query statistics, index advice     |
| The day before                           | logs, metrics, query statistics                   |
| Two days before                          | metrics, query statistics                         |
| Same day one week earlier                | logs, metrics                                     |
| The other days of that week              | metrics                                           |

The metrics of the days before are for the resource evolution of the project status page: they are collected only when no cluster is selected.

Run the script with `--collect-all` to collect every day completely without reporting them (or export `MONGODB_LOG_DIAG_COLLECT_ALL=true`). `--all-reports` includes it. It is also what happens when the report provider is `none`. Files already stored are kept. To see the plan without collecting anything: `python -m agent.collect --days 2026-12-22 2026-12-28 2026-12-29 --observability --dry-run`.

### Speed

`python -m agent.collect` runs the download, the extraction and the observability of all clusters and days at the same time:

* 8 logs are downloaded at once (`MONGODB_LOG_DIAG_DOWNLOAD_CONCURRENCY`), and a log is extracted as soon as its cluster is downloaded.
* 4 nodes call the metrics APIs at once (`MONGODB_LOG_DIAG_OBSERVABILITY_CONCURRENCY`), on open connections. All measurements of a node come in one call.
* When Atlas answers 429 (rate limit), every call waits as long as Atlas asks, then continues. No metric is lost unless it still fails after 8 attempts.
* The extractor uses up to 12 CPUs on a Mac with more than 8 CPUs and at least 16 GB (`MONGODB_LOG_DIAG_EXTRACT_WORKERS`).
* The Python environment is kept between runs. `--refresh-env` builds it again.

### Reruns

A rerun on the same day keeps what is already stored and only produces what is missing. To redo a step, ask for it explicitly:


| Step          | Kept on rerun                                              | Force it again                                                                                                                               |
| ------------- | ---------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| Download      | raw `<host>/mongodb/*.gz`                                  | `python -m agent.handler --stage download --no-skip-existing`                                                                                |
| Extract       | complete `<host>/extracts/<log>/`                          | `python -m agent.handler --stage extract --force-reextract`                                                                                  |
| Observability | complete-day `metrics.json`, query stats with rows         | `--refresh-observability`, or `MONGODB_LOG_DIAG_METRICS_SKIP_EXISTING=false` / `MONGODB_LOG_DIAG_QUERY_STATS_SKIP_EXISTING=false`            |
| Reports       | `<host>/reports/<log>/report.md` and the cluster summaries | this script with `--force-report`, `python -m agent.handler --stage report --force-report`, or `MONGODB_LOG_DIAG_REPORT_SKIP_EXISTING=false` |


Reports, in more detail:

* Node reports are checked one by one before any skip. A `report.md` is kept only when it is complete. It is regenerated (one model call for that node only) when it is missing, unreadable, empty or partial (the `Partial report.` fallback written after a model error). The other nodes keep their report.
* Each cluster summary (`cluster-summary.md`, `cluster-summary.from-node-reports.md`) is checked on its own. It is generated when it is missing, unreadable, incomplete (no Executive summary), partial, or out of date. Out of date means a node report was regenerated in this run, or the node reports differ from the ones it was built from (recorded in `summary-inputs.json`). That covers a run that stopped after regenerating a node report but before rebuilding the summary. With `cluster_summary_source=both`, only the missing variant is generated.
* The `cluster-summary` and `cluster-summary-md` stages apply the same checks. They first generate any missing or partial node report, then the summary. With `--force-report` they rebuild only the summaries and reuse the complete node reports.
* `manifest.json` lists what was regenerated and why under `regenerated` (`node_reports`, `cluster_summaries`).
* When nothing is regenerated, `manifest.json` and the Related documents section are not touched. Notifications run again only if the day has no `notifications.json` yet or the last notification run failed.
* `--force-report` regenerates every node report and summary: one model call per node plus one per summary.

### Retries and failures

The script never stops on a failed step. The report and notify stages run through `python -m agent.resilient_run`; `python -m agent.collect` applies the same rules to the download, extraction and observability of each cluster and day:

* A step that raises (Atlas 429/5xx, network, model timeout, an unexpected result) is retried `MONGODB_LOG_DIAG_STEP_RETRIES` times (default `2`), waiting `MONGODB_LOG_DIAG_STEP_RETRY_DELAY_SECONDS` (default `5`, growing per attempt). A retry reuses what is already stored (see Reruns above).
* The Mac does not go to sleep on its own while the script runs (`caffeinate`), but closing the lid still puts it to sleep. A Vertex call cut by a sleep or a network change is sent again up to twice, with one `Connection to the model cut` line. The cut call may be billed. If it still fails, the step is retried as above.
* A refusal (HTTP 401 or 403) is not retried. The message gives the reason sent by Atlas and what to check. With `IP_ADDRESS_NOT_ON_ACCESS_LIST`, add the address shown to the access list of the **API key** (not the network access list of the project), or use the usual network or VPN. The reports still run on what is already stored.
* The clusters are asked to Atlas once per run, by the collection, and stored in `<prefix>/project-clusters.json`. The extraction, the reports and the notifications read this file. Without it, and if Atlas does not answer, the clusters are the folders that already hold data.
* With an empty cluster name, only the clusters that failed are retried; the other clusters keep their result.
* A report step that finished with partial node reports (model error) or without a cluster summary is re-run up to the same number of times. Each re-run regenerates only those node reports and then the summary.
* What still fails, and partial results (failed host downloads, extracts, node reports, observability errors, notifications, a missing cluster summary), are recorded and listed once at the end:

```text
==> Run completed with 1 issue(s):
  1. [2026-12-01 observability cluster=prod-sports-events-2] failed after 3 attempt(s): KeyError: 'observability'
```

Rerun the same day to fill the gaps: the steps that already completed are skipped.

**Interrupted downloads.** A connection cut in the middle of a log is normal on large files. The partial file is dropped and the download starts again, up to 5 times, with one warning line each time. What still fails is tried once more when everything else is collected.

**Out-of-date data.** Each stored result records what it was built from, so a rerun redoes only what needs it:

| Stored | Redone when |
| ------ | ----------- |
| Log | missing, empty, damaged (found by the extraction), not the size that was downloaded, or downloaded before its day was over |
| Extract | its log was downloaded again, or the extractor has a new version |
| Metrics | the day was not over, or some calls failed (429, 5xx, network) |
| Node report | partial, its log was downloaded again, or metrics or query statistics that were missing are now there |
| Cluster summary | one of its node reports changed |

The records are `<log>.gz.receipt.json`, `source-files.json` and `report-inputs.json`. Results of an older version have none: they are kept, and only a log that is damaged, empty or downloaded before the end of its day is redone. A log older than 30 days is not replaced for an unfinished day, because Atlas no longer has all of it.

### Token cost

Three settings reduce what the model calls cost:


| Setting                                   | Default | Effect                                                                                                                                                                                                                                                             |
| ----------------------------------------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `MONGODB_LOG_DIAG_REPORT_MAX_TOKENS`      | `32000` | Output limit per call. A report that reaches it needs a continuation call that resends the whole prompt; only generated tokens are billed, so the higher limit costs nothing by itself.                                                                            |
| `MONGODB_LOG_DIAG_PROMPT_CACHE`           | `true`  | Caches the system prompt (rules and skill references, the same for every node). The first node writes the cache; the other nodes and continuations read it at about 10% of the input price. Anthropic, Vertex Claude and Bedrock Claude. Gemini caches implicitly. |
| `MONGODB_LOG_DIAG_LLM_BATCH` or `--batch` | `false` | Provider Batch API, about 50% cheaper per call. All node reports go in one batch, then each summary call. Anthropic and Vertex only.                                                                                                                               |


About batch mode:

* The script waits until the provider ends the batch: often a few minutes, sometimes hours (the provider limit is 24 h). Use it for scheduled or overnight runs, not when you wait at the prompt.
* `MONGODB_LOG_DIAG_LLM_BATCH_TIMEOUT_SECONDS` (default `3600`) cancels the batch after that time. Requests that failed, expired or timed out are retried as on-demand calls (`MONGODB_LOG_DIAG_LLM_BATCH_FALLBACK_SYNC=false` writes the partial fallback report instead).
* Vertex stages the batch input and output as JSONL in Cloud Storage: by default `gs://<bucket>/<results prefix>/_llm-batch` with GCS storage, else set `MONGODB_LOG_DIAG_LLM_BATCH_GCS_URI=gs://bucket/prefix`. The files are deleted after reading.
* Anthropic with a Messages URL override uses `<override>/batches`. Your gateway must support the Message Batches API; if it does not, the requests fall back to on-demand calls.
* Bedrock, `claude_cli` and `local` ignore `--batch` and log a warning. Bedrock batch jobs need an IAM role, S3 staging and a minimum number of records per job, more than one cluster provides.

```bash
./samples/macos-local-atlas-folder-test.sh --profile prod --yes --batch
python -m agent.handler --stage report --log-date 2026-11-28 --batch
```

### `bucket` mode layout

Raw logs must be in `<bucket>/<prefix>/<YYYY-MM-DD>/<host>/mongodb/<name>.gz`, for example:

```text
~/Downloads/mongodb-log-local-bucket/atlas-logs/2026-11-14/node-0/mongodb/mongodb.gz
```

With local storage, the script can import a folder shaped `<dir>/<host>/*.gz` into that layout. Outputs are written next to the raw logs: `<host>/extracts/<log>/`, `<host>/reports/<log>/`, and `cluster/reports/` (cluster summary and `notifications.json`).

### Report models


| Provider     | Prompted value                                          | Passed to the pipeline as                                                             |
| ------------ | ------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| `bedrock`    | region, model/inference-profile ID, AWS profile         | `MONGODB_LOG_DIAG_BEDROCK_REGION`, `MONGODB_LOG_DIAG_BEDROCK_MODEL_ID`, `AWS_PROFILE` |
| `vertex`     | GCP project, location, model                            | `MONGODB_LOG_DIAG_VERTEX_PROJECT`, `_LOCATION`, `_MODEL`                              |
| `anthropic`  | model, API key, complete Messages URL (blank = default) | `ANTHROPIC_MODEL`, `ANTHROPIC_API_KEY`, `MONGODB_LOG_DIAG_ANTHROPIC_BASE_URL`         |
| `claude_cli` | model (blank = CLI default)                             | `CLAUDE_CLI_MODEL`                                                                    |
| `local`      | runtime (`embedded`/`ollama`/`openai`), model, context window; server URL and optional API key for `ollama`/`openai` | `MONGODB_LOG_DIAG_LOCAL_LLM_API`, `_MODEL`, `_NUM_CTX`, `_BASE_URL`, `LOCAL_LLM_API_KEY` |

#### Local model (e.g. Gemma)

With `local`, reports are generated on your machine; prompts and log evidence are not sent anywhere. The default runtime `embedded` runs the model inside the script's Python process (llama.cpp): no Ollama or other server.

```text
Report provider (none/bedrock/vertex/anthropic/claude_cli/local) [none]: local
Local model runtime (embedded/ollama/openai) [embedded]:
GGUF model: local .gguf path or <huggingface-repo>:<file> [bartowski/gemma-4-12B-it-GGUF:gemma-4-12B-it-Q4_K_M.gguf]:
Context window in tokens (prompt + report; more = more memory) [65536]:
```

* Before downloading any log, the script installs `requirements-local-llm.txt` (`llama-cpp-python` compiles llama.cpp with Metal the first time) and downloads the model once into the Hugging Face cache (~7.7 GB for the default).
* The script lowers the budgets for a local context window unless you export your own: `MONGODB_LOG_DIAG_REPORT_MAX_INPUT_CHARS=60000` (cloud default 80,000, 200,000 with resource investigation) and `MONGODB_LOG_DIAG_REPORT_MAX_TOKENS=16000` (cloud default 32,000).
* `ollama` / `openai` use a server you already run (server URL; OpenAI-compatible API base ending in `/v1`; optional API key asked hidden and saved only with the profile secrets). The script checks the server and model before starting; with Ollama a missing model is pulled. `http://` is accepted only for localhost, private IP addresses, `host.docker.internal` and `*.local` names.

#### Anthropic Messages URL override

With `anthropic`, the script also asks for the **complete** Messages URL, for example an internal gateway or an Anthropic-compatible proxy. The URL is used as-is: every request is POSTed to it and nothing (no `/v1/messages`) is appended, so include the full path.

```text
Anthropic Messages URL, complete incl. /v1/messages (blank = default https://api.anthropic.com/v1/messages): https://llm-gateway.example.com/anthropic/v1/messages
==> Anthropic endpoint: https://llm-gateway.example.com/anthropic/v1/messages
```

* Leave it blank to keep the value shown in brackets, or to use the default `https://api.anthropic.com/v1/messages` (Anthropic SDK) when nothing is shown. Type `default` to drop a remembered or inherited override.
* The prompt default comes from `MONGODB_LOG_DIAG_ANTHROPIC_BASE_URL` in your shell, then the last saved answer.
* The URL must be `https://host[:port]/path` (`http` only for `localhost`) and must not contain credentials, a query string or a fragment. A bare host such as `https://gateway.example.com` is rejected because it has no path. A URL with a path that does not end with `/messages` is accepted with a warning.
* LiteLLM proxies usually expose `https://<proxy>/v1/messages` (unified Anthropic-format endpoint) or `https://<proxy>/anthropic/v1/messages` (Anthropic pass-through). Ask your gateway owner which one is enabled.
* The override is sent with the Python standard library (`urllib`), so it does not need the `anthropic` or `httpx` packages. The default endpoint still uses the `anthropic` SDK.
* The override streams the answer (`"stream": true`, server-sent events), so a long report keeps bytes flowing and gateway idle timeouts (HTTP 504) do not cut it. Export `MONGODB_LOG_DIAG_ANTHROPIC_STREAM=false` only if your gateway cannot stream. If you still get a 504 with streaming on, the gateway timed out before the first byte: ask its owner to raise the request timeout, or lower `MONGODB_LOG_DIAG_REPORT_MAX_INPUT_CHARS`.
* It is exported as `MONGODB_LOG_DIAG_ANTHROPIC_BASE_URL`. The script always unsets the SDK's own `ANTHROPIC_BASE_URL`, which is only a base that the SDK appends `/v1/messages` to.
* Requests send `x-api-key: $ANTHROPIC_API_KEY` and `anthropic-version: 2023-06-01`. Gateways that need a different auth header are not covered.

Non-interactive example:

```bash
export ANTHROPIC_API_KEY=...            # never saved
export MONGODB_LOG_DIAG_ANTHROPIC_BASE_URL=https://llm-gateway.example.com/anthropic/v1/messages
./samples/macos-local-atlas-folder-test.sh   # choose provider: anthropic, press Enter at the URL prompt
```

A cluster summary is built when the day has at least two node reports. You can choose `extract`, `node_reports` or `both` as its source.

### Notifications

See [docs/notifications.md](../docs/notifications.md). The `create` and `send` modes ask for a confirmation before any real Jira or Slack call. If you decline, they fall back to `json`. When reports are off, notifications use the reports already stored for the day. Credentials go to a temporary 0600 file in the format of `secret.notifications.example.json`.

## Profiles

`--profile NAME` keeps one complete set of answers per environment, for example `dev` and `prod`.

1. **First run** with a new name: answer the questions as usual. Before any install or cloud check the script asks:

   * `Save these answers to profile NAME?` (default `yes`). Saves every answer, including the storage, cluster, report provider, Anthropic URL, notification settings and log date.
   * `Also save the secrets of this run to the profile?` (default `no` for a new profile). Saves the Atlas private key, the Anthropic API key, the MongoDB URI template, and the Jira/Slack tokens and webhook URL. Answering `no` deletes secrets saved earlier.
2. **Next runs** with `--profile NAME`: every question shows the saved answer. Press Enter to keep it, or type `-` to answer blank (for example a blank cluster name = every dedicated M10+ cluster; shared M0/M2/M5/Flex tiers are skipped). Secret questions say `Enter keeps the one saved in profile NAME` and never show the value.
3. **`--yes`** uses every saved answer and secret without asking. It only asks for secrets the profile does not have, and for questions it has no answer for. Jira `create` and Slack `send` run without a new confirmation only when the profile already has that mode (it was confirmed when it was saved). Without `--yes`, real Jira/Slack calls are always confirmed again. `--yes` does not change the profile.
4. **`--copy-profile BASE NAME`** creates profile `NAME` from the saved answers of profile `BASE`, then exits. Use it to start a new environment from an existing one, for example `--copy-profile prod staging`, then run `--profile staging` and change only the answers that differ (cluster, prefix, Jira project...).

   * `Copy them to NAME too?` (default `no`) is asked only when `BASE` has saved secrets. With `no`, the next `--profile NAME` run asks for the secrets.
   * If `NAME` already exists, the script asks before replacing it (default `no`). A replaced profile never keeps its old secrets: they are replaced by `BASE`'s or removed.
   * `BASE` is not changed. The same file checks as `--profile` apply (regular files owned by you, secrets file mode 0600).

Files, in `~/.localsample.profiles/` (0700; override with `LOCALSAMPLE_PROFILES_DIR`):


| File                | Content                                                 | Mode |
| ------------------- | ------------------------------------------------------- | ---- |
| `NAME.json`         | all non-secret answers                                  | 0600 |
| `NAME.secrets.json` | secrets, only if you chose to save them, **plain text** | 0600 |


* The script refuses a secrets file that another user owns, or that group or others can read. Fix it with `chmod 600 ~/.localsample.profiles/NAME.secrets.json`.
* Files are read as JSON data, never sourced as shell code. Secrets reach the Python helpers through the environment, never the command line.
* An `ANTHROPIC_API_KEY` exported in your shell still wins over the profile. It is saved only if you choose to save secrets.
* With `--profile`, `~/.localsample` and `~/.localsample.atlas-folder.json` are only read, as defaults for answers the profile does not have yet. They are not updated.
* The saved log date is replayed as is. Save a day count (for example `1` = yesterday) rather than a fixed date if you use `--yes` every day.

## What is stored, what is not

* `~/.localsample` stores non-secret defaults (storage, bucket, prefix, timezone, cluster, group, provider, models, mode). It is saved only when you answer `yes`.
* `~/.localsample.atlas-folder.json` stores the last log-date answer, the Atlas **public** key, the cluster-summary source, non-secret notification settings, and the Anthropic Messages URL override.
* Without `--profile`, the script never saves the Atlas private key, the MongoDB URI template, the Anthropic key, or Jira/Slack tokens and webhooks. With `--profile`, they are saved only to `NAME.secrets.json` and only if you say so (see [Profiles](#profiles)). The Atlas key pair is written to a temporary keys-only file. The pipeline rejects any other field in that file. The file is removed on exit.
* The script sets all non-secret pipeline settings as `MONGODB_LOG_DIAG_*` environment variables. Extra tuning variables you export yourself, such as `MONGODB_LOG_DIAG_REPORT_MAX_TOKENS`, are passed through. See `env.example`.

## Selftest

`--mode selftest` runs these steps and prints a PASS/FAIL summary:

1. `bash -n` on every shell script.
2. `python -m compileall` on `agent/`, `google_adk_agent/` and `skills/*/scripts`.
3. `python -m unittest discover -s tests`.
4. `skills/*/tests/*.sh`.
5. An existing-bucket extract on a generated log in a temporary folder.

It exits non-zero when any step fails.

## Restoring vendored skills

If skill files are missing, the script offers to restore all five skills. Restoring clones the `observability-clean` branch by default. You can restore manually:

```bash
./samples/macos-local-atlas-folder-test.sh --restore-skills                 # clone observability-clean
./samples/macos-local-atlas-folder-test.sh --restore-skills --branch main
./samples/macos-local-atlas-folder-test.sh --restore-skills --source-dir ~/src/checkout
```

## Migrating from the removed scripts


| Removed                                  | Use instead                                                                                            |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `macos-local-aws-atlas-test.sh`          | `--mode atlas`, storage `s3`, provider `bedrock`                                                       |
| `macos-local-atlas-vertex-test.sh`       | `--mode atlas`, provider `vertex` (any storage)                                                        |
| `macos-local-gcp-test.sh`                | `--mode bucket`, storage `local` or `gcs`, provider `vertex` or `none`                                 |
| `macos-deploy-vertex-existing-bucket.sh` | Deployment, not a local test. See `redeploy_agent.sh` / `redeploy_agent_no_gateway.sh`                 |
| `restore-vendored-skills.sh`             | `--restore-skills`                                                                                     |
| `local-atlas-storage.sh`                 | inlined                                                                                                |
| `secret.*.example.json` (mixed settings) | The pipeline accepts keys-only secrets. Use `../secret.example.json` and `MONGODB_LOG_DIAG_*` env vars |
