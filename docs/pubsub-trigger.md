# Pub/Sub trigger

Instead of a schedule, a worker waits on a GCP Pub/Sub subscription. By default the worker runs the diagnostic for **the day before the message's publish time**, so a plain trigger message is enough. A message can also name a date explicitly (backfill / re-run). Each run covers node reports, cluster summary, index health, then Jira/Slack.

```
publisher ──► topic mldiag-run-dates ──► subscription ──► python -m agent.pubsub_trigger ──► pipeline --date <publish date - 1 day>
                                              │ 5 failed attempts
                                              ▼
                                   topic mldiag-run-dates-dlq (inspect, then republish)
```

## Message

**Which date runs:** the publish time of the message, converted to `MONGODB_LOG_DIAG_TIMEZONE`, minus 1 day (`PUBSUB_DATE_OFFSET_DAYS`). Pub/Sub sets the publish time once, so a retry after midnight, or a message that waited in the subscription, still runs the same day.

Example with `MONGODB_LOG_DIAG_TIMEZONE=Asia/Jerusalem`: published `2026-11-06T08:00Z` → runs `2026-11-05`; published `2026-11-05T22:30Z` (00:30 on Nov 6 in Jerusalem) → runs `2026-11-05`.


| Body / attribute                                         | Meaning                                                  |
| -------------------------------------------------------- | -------------------------------------------------------- |
| `{}`, empty body, or any JSON object without a date key  | **publish date - 1 day** (default trigger)               |
| `{"date": "2026-11-05"}` or `{"log_date": "2026-11-05"}` | explicit date, wins over publish time                    |
| `{"dates": ["2026-11-04", "2026-11-05"]}`                | several dates (max 31), run oldest first                 |
| `2026-11-05` (plain text) or attribute `date=2026-11-05` | explicit date (an attribute wins over the body)          |
| `today` / `yesterday`                                    | relative to the publish date (`yesterday` = the default) |
| `"force": true` or attribute `force=true`                | re-run a date that already completed                     |


Set `PUBSUB_DATE_SOURCE=publish_time` to ignore any date in the message and always use publish date - 1 day.


| Outcome                                                        | Message                              |
| -------------------------------------------------------------- | ------------------------------------ |
| every date completed (or already completed)                    | acked                                |
| bad date format, future date, older than `PUBSUB_MAX_AGE_DAYS` | acked + error log (never retried)    |
| pipeline failed, timed out, or worker shut down mid-run        | nacked → retried → dead-letter topic |
| date currently being run by another worker                     | nacked (retried later)               |


Each date gets a marker `gs://<BUCKET>/<RESULTS_PREFIX>/pubsub-runs/<date>.json` (`running`, `done`, `failed`, `interrupted`, with timings, message id, publish time and error). The marker is claimed atomically, so a duplicate delivery or a second worker never runs the same date twice.

## One-time setup

```bash
PROJECT=REPLACE_ME_gcp_project
SA=mldiag-agent@$PROJECT.iam.gserviceaccount.com      # service account the agent runs as
PN=$(gcloud projects describe $PROJECT --format='value(projectNumber)')

gcloud pubsub topics create mldiag-run-dates --project $PROJECT
gcloud pubsub topics create mldiag-run-dates-dlq --project $PROJECT
gcloud pubsub subscriptions create mldiag-run-dates-dlq-hold --topic mldiag-run-dates-dlq --project $PROJECT
gcloud pubsub subscriptions create mldiag-run-dates-sub --project $PROJECT \
  --topic mldiag-run-dates --ack-deadline 600 --message-retention-duration 7d \
  --min-retry-delay 60s --max-retry-delay 600s \
  --dead-letter-topic mldiag-run-dates-dlq --max-delivery-attempts 5

gcloud pubsub subscriptions add-iam-policy-binding mldiag-run-dates-sub --project $PROJECT \
  --member serviceAccount:$SA --role roles/pubsub.subscriber
# Dead-lettering is done by the Pub/Sub service agent:
gcloud pubsub topics add-iam-policy-binding mldiag-run-dates-dlq --project $PROJECT \
  --member serviceAccount:service-$PN@gcp-sa-pubsub.iam.gserviceaccount.com --role roles/pubsub.publisher
gcloud pubsub subscriptions add-iam-policy-binding mldiag-run-dates-sub --project $PROJECT \
  --member serviceAccount:service-$PN@gcp-sa-pubsub.iam.gserviceaccount.com --role roles/pubsub.subscriber
```

The service account also needs to create and read objects in `MONGODB_LOG_DIAG_BUCKET` for the run markers (the agent already writes its reports there).

## Run the worker

```bash
pip install "google-cloud-pubsub>=2.10" google-cloud-storage
set -a; . ./mongodb_log_diagnostic_deploy.env; set +a
python -m agent.pubsub_trigger                       # waits for messages until SIGTERM / Ctrl-C
python -m agent.pubsub_trigger --date 2026-11-05     # one date through the same path, no Pub/Sub
```

Run it where a long-lived process is allowed: a Compute Engine VM (systemd, `Restart=always`, `TimeoutStopSec=60`) or GKE (`terminationGracePeriodSeconds: 60`). Cloud Run only works with CPU always allocated and `min-instances=1`; its 10-second shutdown window is too short to stop a run cleanly, but the marker and the redelivery still recover it. The worker exits non-zero if the subscriber dies, so the platform restarts it.

## Trigger a run

```bash
# Default: report for the day before the publish time (Pub/Sub needs a non-empty body, so send {})
gcloud pubsub topics publish mldiag-run-dates --project $PROJECT --message '{}'

# Explicit date / re-run / backfill
gcloud pubsub topics publish mldiag-run-dates --project $PROJECT --message '{"date": "2026-11-05"}'
gcloud pubsub topics publish mldiag-run-dates --project $PROJECT --message '{"date": "2026-11-05", "force": true}'
gcloud pubsub topics publish mldiag-run-dates --project $PROJECT --message '{"dates": ["2026-11-01", "2026-11-02"]}'

# Optional daily trigger at 02:30 local time; publish time - 1 day = the previous day:
gcloud scheduler jobs create pubsub mldiag-daily --project $PROJECT --location europe-west1 \
  --schedule '30 2 * * *' --time-zone 'Asia/Jerusalem' --topic mldiag-run-dates --message-body '{}'
```

Python publisher: `pubsub_v1.PublisherClient().publish(topic_path, b'{}').result()` (or `b'{"date": "2026-11-05"}'`).

## Settings


| Variable (`MONGODB_LOG_DIAG_` prefix) | Default                 | &nbsp;                                                                                                           |
| ------------------------------------- | ----------------------- | ---------------------------------------------------------------------------------------------------------------- |
| `PUBSUB_SUBSCRIPTION`                 | —                       | `projects/<p>/subscriptions/<s>`, or `<s>` with `PUBSUB_PROJECT`                                                 |
| `PUBSUB_RUN_COMMAND`                  | —                       | command run per date; `{date}` is replaced, also exported as `MONGODB_LOG_DIAG_RUN_DATE`                         |
| `PUBSUB_RUN_CALLABLE`                 | —                       | alternative: `module:function` called with the date (no timeout/interrupt)                                       |
| `PUBSUB_DATE_SOURCE`                  | `auto`                  | `auto`: date in the message if present, else publish date - offset; `publish_time`: always publish date - offset |
| `PUBSUB_DATE_OFFSET_DAYS`             | 1                       | days subtracted from the publish date (in `TIMEZONE`)                                                            |
| `PUBSUB_MAX_RUN_MINUTES`              | 180                     | the run is stopped after this and the message nacked                                                             |
| `PUBSUB_MAX_AGE_DAYS`                 | 90                      | older dates are rejected                                                                                         |
| `PUBSUB_SKIP_COMPLETED`               | true                    | a completed date is skipped unless `force`                                                                       |
| `PUBSUB_MARKERS`                      | `gcs` when `BUCKET` set | `off` disables markers (no duplicate protection)                                                                 |
