# P0 → Jira and P1 → Slack notifications (per environment)

The pipeline can turn the cluster report into Jira tickets for P0 items and a Slack message for P1 items. Each
deployment (dev, staging, production) sets its own `MONGODB_LOG_DIAG_ENVIRONMENT` (default: `production`) and modes. When a single
configuration is shared across deployments, use `MONGODB_LOG_DIAG_NOTIFY_ENV_OVERRIDES` instead.

| Channel | `json` (default) | `off` | `create` / `send` |
|---|---|---|---|
| Jira (`JIRA_MODE`, P0) | `cluster/reports/jira-issues.json`, a Jira REST bulk-create body | nothing | issues created through the Jira REST API |
| Slack (`SLACK_MODE`, P1) | `cluster/reports/slack-messages.json`, Block Kit payloads | nothing | posted via incoming webhook or bot token (see [Slack delivery](#slack-delivery)) |

With no mode set, both channels default to `json`: the files are written, nothing is sent, and no credential is needed. `JIRA_PROJECT_KEY` is required only for `create`: in `json` mode `jira-issues.json` is written without a `project` field when no key is set (choose the project at import time). Live delivery (`create` / `send`) must be set explicitly.

## Inputs
The step reads `<prefix>/<day>/cluster/reports/`:

- `cluster-summary.md`, or `cluster-summary.from-node-reports.md` when that is the configured summary source.
- `manifest.json`.
- `trend-alerts.json`, which is linked from the notification.

With `NOTIFY_SOURCE=auto`, the node `report.md` files (section 3, prioritized findings) are used only when the
cluster summary contains no P0/P1 item. The cluster-summary prompt always asks for a machine-readable
`## Prioritized findings` table with a stable `Key` column (see [Cluster summary layout](#cluster-summary-layout)). The parser also accepts
`### P0 — …` headings and `- **P1** …` bullets.

## "Only if not yet created"
- Each finding gets a fingerprint built from the environment, the cluster, and the issue identity.
- Issue identity, in order: the **query shape hash** (query findings), the **error** code/name (repeating errors, `E11000` = `DuplicateKey`), then the table `Key`, then category plus namespaces. Counts, dates, priority and wording are not part of it, so a reworded `Key` does not open a second ticket.
- Every Jira issue carries the labels `mongodb-log-diagnostic`, `mldiag-<fingerprint>` and `mldiag-env-<env>`.
- `create` mode searches the agent's previous tickets before creating anything, whatever their status: `project = KEY AND labels = "mongodb-log-diagnostic" AND labels in ("mldiag-<fp>", "mldiag-<pre-hash fp>") ORDER BY created DESC`. The pre-hash fingerprint keeps tickets created by older versions. If the search fails, nothing is created.
- Most recent ticket found:
  - **open**: no new ticket; while the issue is still present, a "still present" comment is added every `JIRA_COMMENT_EVERY_DAYS` days (default 10, `0` disables), counted from the last comment or the ticket creation.
  - **closed as Ignored** (`JIRA_IGNORED_RESOLUTIONS`, default `Ignored`): never re-created. The issue is listed only in the node reports, under *Things already ignored* ([tracked issues](tracked-issues.md)).
  - **In Progress**: the issue moves to *Things that are already on the way* ([tracked issues](tracked-issues.md)); it is no longer a finding of the summary, so the "still present" comment stops too.
  - **closed otherwise**: a new ticket with `JIRA_DEDUPE_SCOPE=open` (default, regression), none with `all`.
- A ledger at `<prefix>/notifications/<env>/<cluster>/ledger.json` keeps `json` mode from exporting the same issue again and remembers ignored tickets and the last comment date.
- The ledger is **intentionally outside** the `<day>/` folders (unlike `notifications.json`, `jira-issues.json`
  and `slack-messages.json`, which are per-day outputs under `<day>/cluster/reports/`). It is state carried
  from one day to the next: a ledger stored under each day would start empty every day, so the same issue
  would be exported/sent again daily, Ignored tickets would be forgotten and `SLACK_REPEAT_AFTER_DAYS` /
  `JIRA_COMMENT_EVERY_DAYS` could not work. `notifications.json → ledger` links it. `<cluster>` is the slug of
  `MONGODB_LOG_DIAG_CLUSTER_NAME`; `mongodb-cluster` means no cluster name was set (the `existing_bucket`
  default label `MongoDB cluster`).
- The same ledger stops Slack from re-sending an item for the same day, or within `SLACK_REPEAT_AFTER_DAYS`.
- Legacy: `JIRA_COMMENT_ON_EXISTING=true` comments every day.

## One row per issue in the cluster summary
The same issue reported on several nodes is always grouped into one item in both cluster summaries.
- The prompt asks for one priority item and one `## Prioritized findings` row per issue, listing every affected node, with the per-node numbers in the evidence.
- The report post-processing (`agent/finding_groups.py`) then merges any remaining duplicate rows. Rows are the same issue when they have the same issue identity as above (query shape hash, error code/name, index key, then `Key`/`Finding`), with node names removed from `Key` and `Finding`, so `high-cpu-shard-00-01` and `high-cpu-shard-00-02` are one row.
- The merged row:
  - keeps the highest priority and the wording of that row (the first on a tie);
  - lists every node in table order, or `all nodes` if one row said so;
  - keeps each distinct evidence prefixed by its node, e.g. `shard-00-00: 6,120 slow ops; shard-00-01: 610 slow ops`;
  - keeps the node-report links of every row.
- Each merge is logged as `Cluster summary grouped N rows of one issue`. Jira tickets and the Slack counts therefore match the summary rows one to one.

## Links in the cluster summary
Both are cluster level only. The cluster summaries (`cluster-summary.md`, `cluster-summary.from-node-reports.md`)
always end with `## Related documents`; node reports never get it. It lists the node reports, the numbered
detail references, the tickets of the day (created, open, ignored; Jira URLs are absolute) and the notification
files (`notifications.json`, `jira-issues.json`, `slack-messages.json`), or says why there is none (turned off,
skipped, failed). Paths are relative to `cluster/reports/`. It is written on every report run that has a
cluster summary (also when nothing is regenerated) and after every notification run, including
`--stage notify` and when notifications are off. `CLUSTER_SUMMARY_LINKS=false` only removes the small
numbered links to the node report sections in the summary text.

## Storage statistics telemetry timeouts (rule `storage_stats_timeouts`)
mongod logs `Unable to gather storage statistics for a slow operation due to lock aquire timeout` (log id 20526,
severity W; newer versions: `Failed to gather storage statistics for slow operation`, and 8457400 for query
stats) when it cannot take the global lock within 500 ms to collect the storage telemetry of a slow operation.
It is a sign of lock or ticket pressure. Since extractor 1.8 these warning lines are counted in `error_scan`
(older extracts: from `summary.top_message_fingerprints`). The events of one node and log day are summed and
prioritized by count:

| Occurrences (node, log day) | Priority |
|---|---|
| fewer than 100 | P3 |
| 100 to 1,000 | P2 |
| more than 1,000 | P1 |

The cluster summary takes the most severe node priority (summed count shown as information), like
`auth_failures`. A P1 is sent to Slack. The report post-processing corrects the priority of the row when
the model chose another one.

## Slow-query findings: query targeting, storage, CPU
Every finding caused by a slow query (rule `slow_query_metrics` in `priority-rules.json`) carries three metrics
in its Evidence cell, computed by `agent/slow_metrics.py` from the slow-operation groups of its query hash
(summed across nodes in the cluster summary) and appended by the report post-processing when the model
omitted them:

- `Query targeting: 1,250 docs examined per returned doc (keys 0/returned, max ratio 90,000)`
- `Storage: avg 1.0 MiB read/op, max 2.0 MiB, ~12 GiB est. total (50% of 2 sampled ops read from disk, avg 6.0 ms reading)`
  (storage comes from the time-stratified occurrence sample, so the total is an estimate)
- `CPU: 1h 02m 03s total, avg 850 ms, max 4.2 s` (cpuNanos, human readable)

Slack shows them as `• Query targeting / • Storage / • CPU` lines under the finding; Jira keeps them in the
Evidence row, and a long evidence text is cut before the metrics, never through them.

These metrics never make a slow query a high-resource-usage finding: the P0 correction of rule
`high_resource_usage` ignores the `Query targeting / Storage / CPU` text and any line about a query
(query hash or queryShapeHash in any case, slow-query namespace, COLLSCAN/IXSCAN/planSummary, `slow`,
`docs examined`, ...) unless its finding cell names the resource first (`High CPU usage driven by a
COLLSCAN ...`). Slow-query rows keep the priority of their volume/duration rule.

## PDF copies of the reports
With `MONGODB_LOG_DIAG_PDF_EXPORT=true` (default), each run that writes reports or notifications exports all
reports of the day to `<prefix>/<day>/cluster/reports/pdf/`: `cluster-summary.pdf`,
`cluster-summary.from-node-reports.pdf`, `report-<node>-<log>.pdf` and `manifest.json`. The export is done
by the `report-pdf` skill and needs `reportlab`; without it the export is skipped and logged.

All PDFs are in that one directory, so the links are rewritten for it, unlike the Markdown, where the node
reports are two levels away:
- a summary link to `../../<node>/reports/<log>/report.md#section` opens `report-<node>-<log>.pdf` at that
  section;
- a node report's link to `../../../cluster/reports/cluster-summary.md` opens `cluster-summary.pdf`;
- links to the notification files become `../notifications.json`.

The PDFs are updated after Related documents and the notification previews, and only when their Markdown
changed.

If a report fails with `LayoutError`, one block was taller than an A4 page in all three layout modes. The
`failed[]` entry of `pdf/manifest.json` and the `PDF export failed report=… block=…` log line name that block:
its type, Markdown line, section and first words (report-pdf 1.2).

## Jira assignee
`MONGODB_LOG_DIAG_JIRA_ASSIGNEE` (or `jira_assignee` in `NOTIFY_ENV_OVERRIDES`) takes the name shown in Jira
(for example `Meir Faraj`) or the user's email. A Cloud `accountId` or a Data Center username still works.
- **Resolution:** the pipeline calls the Jira user search (the project's assignable users first, then all
  users) and sends the Cloud `accountId` or the Data Center username. The match is exact and
  case-insensitive on the display name or email, and only active human accounts count.
- **No match or several matches:** the pipeline never guesses. The issue is created unassigned, and
  `notifications.json` gets `jira.assignee.status = "unresolved"` with the reason, e.g. "2 users named
  'Meir Faraj': …; use the email or the accountId".
- **Credentials:** the lookup needs `JIRA_BASE_URL` and the Jira credentials of the notification secret.
  The result is cached in the ledger (`jira_users`), so `json` runs reuse it. In `json` mode, the Jira
  credentials are read only for this lookup, and only when a notification secret is configured.
- **Preview:** the Jira preview image shows the display name.
- **Raw value:** set `MONGODB_LOG_DIAG_JIRA_ASSIGNEE_FIELD` (`accountId` | `name`) to send the value as is,
  without a lookup.

## Cluster summary layout
The model writes only `## Executive summary` and `## Prioritized findings` (the findings table with the columns
Priority, Key, Finding, Nodes, Query hash, Evidence, Impact, Recommended action, Confidence). The table is
always requested, whatever the notification modes. Every other section the model writes (software version
compatibility, CVE review, resource and capacity review, ...) is removed and the dropped titles are logged
(`Cluster summary variant=... kept only the executive summary and the findings table; dropped N section(s)`);
CVE, version and capacity issues are rows of the table. If the answer has no findings table, nothing is
removed (warning logged) so the P0-P3 headings or bullets still reach the notifications. The pipeline then
adds its own sections: trend table, index health, Related documents, Notification previews and, last, the
query-shape appendix.

## Query shapes in the cluster summary and the Jira issues
The node reports resolve each cited query hash to a redacted form in APPENDIX 3 (every literal replaced by
`?`, command options on one **Options** line). These forms are reused in two places:
- **Cluster summary:** the findings table has a `Query hash` column (log `query_hash` or Query Shape
  Insights `queryShapeHash`, `-` for findings that are not about a query). Both variants end with a
  `## APPENDIX — Query shapes of the findings` section between `<!-- mldiag:query-shapes -->` markers. It
  lists the hashes the summary cites, in order of first mention, with namespace, nodes, options and form
  (max 25). It is always the last section, after Related documents and Notification previews (it is moved
  back to the end whenever those sections are rewritten). Internal namespaces are excluded.
- **Jira:** the description gets a `Query hash` line from the table column, and a query finding (identity
  `query shape`; the column is read after the `Key` and before the Finding text) gets an `h3. Query shape` block with
  up to 3 hashes: hash, namespace, nodes, options and the form as `{code:json}`. Shapes are read from that
  summary section first, then from APPENDIX 3 of the node reports of the manifest. Findings that are not
  query findings get no block.

Log `query_hash` and Query Shape Insights `queryShapeHash` stay separate identifiers. No form is ever built
from a raw log line.

## Atlas project (group) name
Every Slack message and Jira issue names the Atlas project, so alerts from several projects sharing one
channel or Jira project can be told apart:

- Slack: a gray line `Atlas project (group): <name> (<group id>)` under the environment, and the
  notification text `[PRODUCTION] <project> / <cluster> — <day>: P0 n, P1 n, P2 n, P3 n`.
- Jira: an `Atlas project (group)` row in the description; `{group}` is available in `JIRA_SUMMARY_TEMPLATE`
  (the default summary is unchanged, and fingerprints/de-duplication do not depend on the project name).

The name is `MONGODB_LOG_DIAG_GROUP_NAME` when set; otherwise it is read once from the Atlas API
(`GET /groups/{GROUP_ID}`, `atlas_api` mode, best effort); otherwise the group id is shown. With neither
(e.g. `existing_bucket` without `GROUP_ID`) the project line is omitted.

## Slack message
One message per environment, cluster and day (Block Kit). Slack cannot set a text color or font size: the
large bold lines are `header` blocks, the gray lines are `context` blocks, and the P0 / P1 lines are each in
an attachment whose bar runs along the whole line in red (`#E01E1E`) / orange (`#FF8C00`), with a red /
orange circle emoji. Attachments are drawn after the top-level blocks, so the rest of the message is in a
last attachment without color:

```
<cluster> — <day>                                   (header)
[PRODUCTION]:                                       (header, MONGODB_LOG_DIAG_ENVIRONMENT upper-cased)
┃ :red_circle: *Highest: Critical(P0) - 2*  **      (red bar; ** only in staging)
┃ :large_orange_circle: *High: Warning(P1) - 1*     (orange bar)
*Medium: Follow-up Required(P2) - 0*
*Low: Required to examine & Prioritize (P3) - 3*
** Blocker for Uploading Versions to prod           (gray, only in staging)
Details :                                           (header)
• Critical(P0) - <title> - <Jira ticket link>
• High: Warning(P1) - <title>
Cluster summary: <link> (PDF)
Detailed analysis per node:
• <node> · <log> (PDF)
```

- Counts cover every finding of the day (0 when none). Details list the titles only of the P0 and P1
  findings (at most `SLACK_MAX_FINDINGS`, then `+N more in the cluster summary`); a P0 links to its Jira
  ticket from the ledger (created or found by the Jira step, which runs first), else `no Jira ticket`.
- Staging (`staging`, `stage`, `stg`): `**` after the P0 count and the gray note `** Blocker for Uploading
  Versions to prod`.
- Links: the PDF of the cluster summary and of each node report when the PDF export is enabled and can run
  (the PDFs are written at the end of the same run) or the PDF already exists, else the Markdown file.
  `gs://` locations are written as `https://storage.cloud.google.com/` links.
- `SLACK_MENTIONS` are added at the top level, under the environment (a mention inside an attachment may
  not notify), but not in the counts-only message.

## Slack delivery
`SLACK_MODE=send` posts through, in this order:

1. `slack_webhook_url`: incoming webhook (bound to its channel; `SLACK_CHANNEL` is ignored).
2. `slack_bot_token`: Slack Web API `chat.postMessage` with `Authorization: Bearer xoxb-…`. Needs a channel
   (`MONGODB_LOG_DIAG_SLACK_CHANNEL`, or `channel` in the Slack secret), the `chat:write` scope, and the app
   invited to the channel (or `chat:write.public` for public channels). Slack API errors are written to
   `notifications.json` with a hint (`not_in_channel`, `channel_not_found`, `invalid_auth`, `missing_scope`…).

Independently of the mode, the payload is logged once as `[SLACK_MESSAGE] {…}` (json and send), so a
log-based alert (CloudWatch / Cloud Logging) can forward it without any Slack credential.

### When no Slack message is produced: `[SLACK_MESSAGE_SKIPPED]`
Every run logs either `[SLACK_MESSAGE] {payload}` or one `[SLACK_MESSAGE_SKIPPED] {json}` line with a `reason`
code, a human-readable `message`, the environment, cluster and day (the same object is stored in
`notifications.json → slack.skipped`):

| `reason` | When | Level |
|---|---|---|
| `notifications_disabled` | Jira and Slack modes are both `off` (the notification step does nothing) | WARNING |
| `notify_after_report_off` | `MONGODB_LOG_DIAG_NOTIFY_AFTER_REPORT=false`: run `stage=notify` to send | WARNING |
| `notifications_already_done` | reports and notifications of the day already present, nothing regenerated | INFO |
| `no_cluster_summary` | no cluster summary was generated (disabled or failed) | WARNING |
| `slack_mode_off` | `MONGODB_LOG_DIAG_SLACK_MODE=off` (or `notify_env_overrides.<env>.slack_mode=off`, named) | WARNING |
| `slack_not_configured` | a defaulted channel without its configuration (the reason is given) | WARNING |
| `already_sent` | every Slack-priority finding was already sent for the day or within `SLACK_REPEAT_AFTER_DAYS`; lists each finding (fingerprint, priority, `last_sent`, `next_allowed`) and the ledger to edit to send again | INFO |
| `counts_message_already_sent` | the daily counts-only message was already sent for the day | INFO |
| `send_failed` | the message was built (`[SLACK_MESSAGE]` logged) but Slack rejected it | WARNING |
| `error` / `notifications_failed` | the Slack step / the notification step raised before sending | WARNING |

Whenever findings are de-duplicated (also when the others are sent), `[SLACK_FINDINGS_SUPPRESSED] {json}`
lists them with `message_sent` true/false.

### No finding at a Slack priority: counts-only message
When no finding has a Slack priority (P1 by default), a message is still sent (or exported), once per day,
with the same layout (see [Slack message](#slack-message)) or, in addition, a gray note that no findings table
was found. It carries no mention. The ledger entry `slack._counts_only` prevents sending it twice for the same day.

## Credentials
Notification credentials live in a separate secret (`NOTIFICATION_SECRET_ID`, on AWS Secrets Manager or GCP
Secret Manager), or in `NOTIFICATION_CONFIG_FILE` for local runs. Allowed keys: `jira_email` + `jira_api_token`
(Jira Cloud), `jira_pat` (Data Center), `slack_webhook_url`, `slack_bot_token`. The aliases `email`,
`api_token` (and the ignored `site`) let an existing Jira secret be referenced unchanged. See
`samples/secret.notifications.example.json`. The secret is read only when a `create`/`send` mode needs it. The
Atlas secret still accepts only Atlas keys.

### Dedicated Slack secret (optional)
Slack can use its own secret, different from the Jira one, the same way Jira can reference an existing
secret: set `SLACK_SECRET_ID` (AWS Secrets Manager ARN or GCP `projects/<p>/secrets/<s>/versions/latest`), or
`SLACK_CONFIG_FILE` for local runs.

| Key | Aliases | Meaning |
|---|---|---|
| `slack_bot_token` | `token`, `bot_token` | Bot token (`xoxb-…`) used with `chat.postMessage` |
| `slack_webhook_url` | `webhook_url` | Incoming webhook (`https://hooks.slack.com/…`) |
| `slack_channel` | `channel` | Channel ID or `#name`, used only when `MONGODB_LOG_DIAG_SLACK_CHANNEL` is empty |

`workspace`, `team_id`, `app_id`, `signing_secret` and `app_token` are accepted and ignored, so an existing
Slack app secret works unchanged; any other key is rejected. Example (`samples/secret.slack.example.json`):

```json
{"token": "xoxb-REPLACE_WITH_SLACK_BOT_TOKEN", "channel": "C0123ABCDEF"}
```

When `SLACK_SECRET_ID`/`SLACK_CONFIG_FILE` is set, Slack credentials come **only** from it (Slack keys in
`NOTIFICATION_SECRET_ID` are ignored), and a run where only Slack is live (`SLACK_MODE=send`, Jira `json`/`off`)
does not read the Jira secret at all, so the Slack runtime identity needs no access to it. Without it, Slack
keeps reading `NOTIFICATION_SECRET_ID` as before.

Secret values are never logged or stored: the `channel` of the Slack secret is added only to the body
posted to `chat.postMessage` (the `[SLACK_MESSAGE]` log line, `slack-messages.json`, `notifications.json`
and the previews show the channel only when it comes from `MONGODB_LOG_DIAG_SLACK_CHANNEL`;
`notifications.json → slack.channel_source` says `Slack secret` otherwise). Results printed by
`agent.handler` and `agent.resilient_run --print-result` go through `agent/redaction.py`, which masks
secret-named keys and Slack tokens, webhook URLs and `Bearer`/`Basic` values.

Grant the runtime identity read access to the secret(s) it uses (`secretsmanager:GetSecretValue` on AWS,
`roles/secretmanager.secretAccessor` on GCP) and allow outbound HTTPS to Jira and Slack (`slack.com` for the
bot token, `hooks.slack.com` for webhooks).

## Running
The notification step runs automatically at the end of `--stage report`, `cluster-summary` and
`cluster-summary-md`. Errors are recorded in `notifications.json` and in `manifest.json → notifications`;
they never fail the report. When the report stage regenerates nothing (every report and summary
already stored, see `MONGODB_LOG_DIAG_REPORT_SKIP_EXISTING` / `--force-report`), notifications are not
run again, unless the day's `notifications.json` is missing, failed, or was produced with another environment
or Jira/Slack mode (for example Jira skipped by an older version for a missing `JIRA_PROJECT_KEY`, which the
default json mode no longer needs). To re-run it alone,
which is idempotent:

```bash
python -m agent.handler --stage notify --log-date 2026-11-02
```

All settings are listed in `env.example` under "Per-environment notifications".
