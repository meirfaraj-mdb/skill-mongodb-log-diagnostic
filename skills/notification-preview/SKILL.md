---
name: notification-preview
description: Render PNG preview images of the Slack message and the Jira issues produced by the MongoDB log diagnostic notification step, from the exact JSON payloads (Slack chat.postMessage/webhook blocks, Jira REST fields or the slack-messages.json / jira-issues.json exports), and build a Markdown section that embeds them as base64 images at the end of the cluster summary. Use when Jira and/or Slack notifications are active and a visual preview is wanted in the report.
---

# Notification Preview

Draws what the notification readers will see — a Slack message and Jira issue cards — from the JSON the
pipeline sends or exports, and returns a Markdown section with the images embedded as
`data:image/png;base64,...` (the report stays a single self-contained file).

## Operating contract
- Pure rendering: no network, no credentials, no Slack/Jira API call. Input is JSON already built by
  `agent/notifications.py`.
- Requires `matplotlib` (Agg backend; already in the runtime requirements for the metric graphs). Pillow,
  installed with matplotlib, palette-compresses the PNGs (~4x smaller). Without matplotlib the render
  functions return `False` and the section says the preview is unavailable — never an exception.
- Images are approximations, labelled "not a screenshot".
- Section headings and captions never contain `P0`..`P3`, so the notification parser never reads the
  preview section as a finding (the pipeline also strips the section before parsing).

## Inputs accepted
| Channel | Accepted JSON |
|---|---|
| Slack | one payload `{"text","blocks","channel"?}`, a list of payloads, or `{"messages":[...]}` (`slack-messages.json`) |
| Jira | one `fields` object, a list of `{"key","fields"}` (issues created through the API), or `{"issueUpdates":[{"fields"}]}` (`jira-issues.json`) |

Rendered Slack blocks: `header`, `section` (text and fields), `context`, `divider`; mrkdwn `*bold*`,
`_italic_`, `` `code` ``, `<@U..>`, `<!subteam^..|name>`, `<url|label>`. Jira: summary, issue type,
priority, status (`To Do` when a key exists, otherwise "Not created yet"), assignee, labels, components,
parent/epic, and the wiki-markup description (`*bold*`, `{{mono}}`, `h3.`, bullets, `----`). At most 3
issues are drawn per image (`max_issues`), with "+N more".

## Python API (`scripts/notification_preview.py`)
| Function | Purpose |
|---|---|
| `render_slack_preview(payload, png_path, channel=None, bot_name=..., timestamp=None, mode_note=None) -> bool` | Slack message PNG |
| `render_jira_preview(issues, png_path, base_url=None, mode_note=None, max_issues=3) -> bool` | Jira cards PNG |
| `section_markdown([{title, image, caption?, reason?}]) -> str` | `## Notification previews` section between markers |
| `append_section(markdown, section) -> str` / `strip_section(markdown) -> str` | idempotent placement at the end |
| `data_uri(png_path) -> str` | base64 data URI |

## CLI
```bash
python3 skills/notification-preview/scripts/notification_preview.py \
  --slack slack-messages.json --jira jira-issues.json --out-dir previews \
  --jira-base-url https://your-org.atlassian.net \
  --append-to cluster-summary.md          # or --markdown previews.md
```

## Pipeline integration
`notifications.run` captures the payload of each active channel (`json`, `create` or `send` mode), renders
it through this skill, stores the images per channel in
`<prefix>/<day>/cluster/reports/notification-previews.json`, and writes the section as the **last section**
of `cluster-summary.md` / `cluster-summary.from-node-reports.md` (after `## Related documents`).
A re-run that produces nothing new for a channel keeps that channel's previous preview of the day.
Disable with `MONGODB_LOG_DIAG_NOTIFY_PREVIEW_IMAGES=false` (also overridable per environment in
`NOTIFY_ENV_OVERRIDES`).
