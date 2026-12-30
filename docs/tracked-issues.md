# Tracked issues: on the way or ignored

Mark an issue the team already knows about, so the reports stop presenting it as new. Nobody edits a file:
use the Jira ticket, the agent chat or the command line.

| Action | Jira (`JIRA_MODE=create`) | Say to the agent | Command |
|---|---|---|---|
| On the way | Move the ticket to In Progress | "Mark `8A3F21BC` as in progress, note: index planned" | `python -m agent.track start 8A3F21BC --note "index planned"` |
| Ignore | Close it as Ignored | "Ignore `DuplicateKey`" | `python -m agent.track ignore DuplicateKey` |
| Finished | Close it with another resolution | "`8A3F21BC` is done" | `python -m agent.track done 8A3F21BC` |
| List | | "Show the tracked issues" | `python -m agent.track list` |

Add `--cluster NAME` (or name the cluster in the chat) when the deployment covers several clusters.

## Track ID
The last column of the findings tables. It is the query hash, a fixed name (`high-cpu`, `high-memory`,
`disk-pressure`, `cache-pressure`, `write-contention`, `authentication-failures`, `authorization-failures`, `DuplicateKey`),
a CVE or an error name. `-` means the finding cannot be tracked. An ID that is not in the reports of the last
7 days is refused. An error is tracked by its name, so for every collection of the cluster.

A row about several queries is moved only when all of its IDs are tracked.

## What the reports show
| Issue still present | Node report | Cluster summary | Slack |
|---|---|---|---|
| On the way | *Things that are already on the way* | Same section | - |
| On the way, worsened | Same section, ⚠️ | Same section, ⚠️ and a small note | Small note |
| Ignored | *Things already ignored* | - | - |
| Ignored, worsened | Same section, ⚠️ | Small note | Small note |

*Worsened*: a higher priority than when the issue was marked. It never returns to the main findings and never
opens a ticket. Mark the issue again to accept its new priority. An issue that has just worsened sends the daily
Slack message once even when that message would be skipped, without mention.

## Good to know
- The change applies to the next report that is generated; `--force-report` rebuilds a stored one (model calls).
- Marks are in `<prefix>/notifications/<env>/<cluster>/tracked-issues.json`, written only by the tool. A mark is
  removed after 90 days without the issue (`MONGODB_LOG_DIAG_TRACK_EXPIRE_DAYS`).
- A mark made by chat or command wins over the ticket status. A mark that came from a ticket ends with the ticket.
- No prompt text and no model call are added to the reports: plain code moves the rows and removes the bullets
  that name only tracked issues. A sentence of the executive summary that paraphrases one without its ID can stay.
- Anyone who can chat with the agent can mark an issue; the mark keeps the date and, when known, the user.
