# P0 → Jira and P1 → Slack notifications (per environment)

The pipeline can turn the cluster report into Jira tickets for P0 items and a Slack message for P1 items. Each
deployment (dev, staging, production) sets its own `MONGODB_LOG_DIAG_ENVIRONMENT` (default: `production`) and modes. When a single
configuration is shared across deployments, use `MONGODB_LOG_DIAG_NOTIFY_ENV_OVERRIDES` instead.

| Channel | `json` (default) | `off` | `create` / `send` |
|---|---|---|---|
| Jira (`JIRA_MODE`, P0) | `cluster/reports/jira-issues.json`, a Jira REST bulk-create body | nothing | issues created through the Jira REST API |
| Slack (`SLACK_MODE`, P1) | `cluster/reports/slack-messages.json`, Block Kit payloads | nothing | posted via incoming webhook or bot token |

With no mode set, both channels default to `json`: the files are written, nothing is sent, and no credential is needed. `JIRA_PROJECT_KEY` is required only for `create`: in `json` mode `jira-issues.json` is written without a `project` field when no key is set (choose the project at import time). Live delivery (`create` / `send`) must be set explicitly.

## Inputs
The step reads `<prefix>/<day>/cluster/reports/`:

- `cluster-summary.md`, or `cluster-summary.from-node-reports.md` when that is the configured summary source.
- `manifest.json`.
- `trend-alerts.json`, which is linked from the notification.

With `NOTIFY_SOURCE=auto`, the node `report.md` files (section 3, prioritized findings) are used only when the
cluster summary contains no P0/P1 item. When any mode is enabled, the cluster-summary prompt also asks for a
machine-readable `## Prioritized findings` table with a stable `Key` column. The parser also accepts
`### P0 — …` headings and `- **P1** …` bullets.

## "Only if not yet created"
- Each finding gets a fingerprint built from the environment, the cluster, and the issue identity.
- Issue identity, in order: the **query shape hash** (query findings), the **error** code/name (repeating errors, `E11000` = `DuplicateKey`), then the table `Key`, then category plus namespaces. Counts, dates, priority and wording are not part of it, so a reworded `Key` does not open a second ticket.
- Every Jira issue carries the labels `mongodb-log-diagnostic`, `mldiag-<fingerprint>` and `mldiag-env-<env>`.
- `create` mode searches the agent's previous tickets before creating anything, whatever their status: `project = KEY AND labels = "mongodb-log-diagnostic" AND labels in ("mldiag-<fp>", "mldiag-<pre-hash fp>") ORDER BY created DESC`. The pre-hash fingerprint keeps tickets created by older versions. If the search fails, nothing is created.
- Most recent ticket found:
  - **open**: no new ticket; while the issue is still present, a "still present" comment is added every `JIRA_COMMENT_EVERY_DAYS` days (default 10, `0` disables), counted from the last comment or the ticket creation.
  - **closed as Ignored** (`JIRA_IGNORED_RESOLUTIONS`, default `Ignored`): never re-created. Its row is removed from the cluster summary and replaced by one sentence, `Skipped, closed as Ignored in Jira: <finding> (<KEY>).` Before the next summary is generated, the ledger statuses are refreshed from Jira and the model is told to keep those issues out of its analysis.
  - **closed otherwise**: a new ticket with `JIRA_DEDUPE_SCOPE=open` (default, regression), none with `all`.
- A ledger at `<prefix>/notifications/<env>/<cluster>/ledger.json` keeps `json` mode from exporting the same issue again and remembers ignored tickets and the last comment date.
- The same ledger stops Slack from re-sending an item for the same day, or within `SLACK_REPEAT_AFTER_DAYS`.
- Legacy: `JIRA_COMMENT_ON_EXISTING=true` comments every day.

## Links in the cluster summary
Both are cluster level only. The cluster summaries (`cluster-summary.md`, `cluster-summary.from-node-reports.md`)
always end with `## Related documents`; node reports never get it. It lists the node reports, the numbered
detail references, the tickets of the day (created, open, ignored; Jira URLs are absolute) and the notification
files (`notifications.json`, `jira-issues.json`, `slack-messages.json`), or says why there is none (turned off,
skipped, failed). Paths are relative to `cluster/reports/`. It is written on every report run that has a
cluster summary (also when nothing is regenerated) and after every notification run, including
`--stage notify` and when notifications are off. `CLUSTER_SUMMARY_LINKS=false` only removes the small
numbered links to the node report sections in the summary text.

## Credentials
Notification credentials live in a separate secret (`NOTIFICATION_SECRET_ID`, on AWS Secrets Manager or GCP
Secret Manager), or in `NOTIFICATION_CONFIG_FILE` for local runs. Allowed keys: `jira_email` + `jira_api_token`
(Jira Cloud), `jira_pat` (Data Center), `slack_webhook_url`, `slack_bot_token`. See
`samples/secret.notifications.example.json`. The secret is read only when a `create`/`send` mode needs it. The
Atlas secret still accepts only Atlas keys.

Grant the runtime identity read access to the new secret (`secretsmanager:GetSecretValue` on AWS,
`roles/secretmanager.secretAccessor` on GCP) and allow outbound HTTPS to Jira and Slack.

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
