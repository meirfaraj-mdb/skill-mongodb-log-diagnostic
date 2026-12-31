# MongoDB Log Diagnostic Agent

A modular agent and toolchain for collecting MongoDB Atlas or staged log/diagnostic data, extracting useful signals, analyzing them with a configured model provider, and producing shareable diagnostic reports. The repository separates collection, cloud storage, diagnostic analysis, observability evidence, and deployment adapters into skills and scripts.

> **Documentation note:** This is a replacement draft for the repository-root README. The existing root README contains offline CVE-refresh instructions; preserve those in a dedicated maintenance document before replacing it.

## What the project does

At a high level, a run can:

1. Obtain MongoDB logs from Atlas or use files already staged locally or in cloud storage.
2. Extract and normalize log/diagnostic evidence using the diagnostic scripts and skills.
3. Optionally enrich the evidence with Atlas observability data such as performance, index, or resource signals.
4. Analyze the evidence using the configured model provider.
5. Save reports and intermediate artifacts to local storage, Google Cloud Storage, or Amazon S3, and optionally send notifications.

The exact pipeline depends on the chosen input mode, provider, and deployment profile. See [Architecture and Agent Specification](architecture_and_agent_spec.md) for the system design and configuration reference, and [Agent Specification](docs/mongodb_log_diagnostic_agent_spec.md) for the narrower GCS-oriented agent contract.

## Choose how to use it

| Goal | Entry point | Notes |
|---|---|---|
| Validate locally without a cloud agent/platform | [`samples/macos-local-atlas-folder-test.sh`](samples/macos-local-atlas-folder-test.sh) | `--mode selftest` runs offline checks and does not require Atlas credentials or a deployed agent. |
| Analyze a local Atlas log folder | [Sample guide](samples/README.md) | Requires the dependencies and credentials appropriate to the selected model/input mode; it is not the same as the offline self-test. |
| Use files staged in a cloud bucket | [Sample guide](samples/README.md) and [architecture](architecture_and_agent_spec.md) | Configure the cloud provider, storage backend, bucket, and IAM access. |
| Deploy to GCP Agent Engine with the gateway | [`redeploy_agent.sh`](redeploy_agent.sh) | The architecture guide documents the managed Agent Engine redeploy flow. |
| Deploy to GCP Agent Engine without the gateway | [`redeploy_agent_no_gateway.sh`](redeploy_agent_no_gateway.sh) | Use this variant when the managed gateway is intentionally omitted; review the corresponding identity and network permissions. |
| Deploy to AWS | [`deploy/aws/deploy.sh`](deploy/aws/deploy.sh) | AWS deployment assets are present. The exact invocation and resource prerequisites should be documented from the script before running it; see the review notes in [`DOCUMENTATION_REVIEW.md`](DOCUMENTATION_REVIEW.md). |
| Run reports and/or the ADK agent on a local model (e.g. Gemma), no server | [Local models](#local-models-eg-gemma-no-server) | Opt-in; every cloud provider keeps working unchanged. |
| Collect data manually for a customer-controlled environment | [Manual collection guide](scripts/manual_collection/README.md) | The guide explains the customer-run collection flow and its security boundary. |

### Local self-test

From the repository root:

```bash
./samples/macos-local-atlas-folder-test.sh --mode selftest
```

This is the platform-independent/offline validation path documented by the sample. It does not deploy an agent. For the sample's bucket and Atlas-backed modes, see [`samples/README.md`](samples/README.md) and configure credentials only for the selected mode.

## Deployment

### GCP Agent Engine

The documented managed deployment flow uses an environment file and the two top-level redeploy scripts. Start from [`env.example`](env.example), create a private deployment env file, and configure the project, region, engine, identity, input/storage, and model settings required by your deployment. Install the GCP dependencies with `requirements-gcp.txt` if the deployment workflow does not do so for you.

With the gateway:

```bash
PROJECT="YOUR_GCP_PROJECT" \
REGION="YOUR_REGION" \
ENGINE_ID="YOUR_ENGINE_ID" \
DISPLAY_NAME="MongoDB Log Diagnostic" \
ENV_FILE="$PWD/mongodb_log_diagnostic_deploy.env" \
  sh ./redeploy_agent.sh
```

Without the gateway, use the same deployment values and replace the last line with:

```bash
  sh ./redeploy_agent_no_gateway.sh
```

`ENV_FILE` defaults to `$PWD/mongodb_log_diagnostic_deploy.env`. If that file is missing, both scripts recover the previous one before deploying: first from the environment variables of the deployed engine (`spec.deploymentSpec.env`), otherwise from the private copy saved after the last successful redeploy (`$ENV_BACKUP_DIR/<PROJECT>-<REGION>-<ENGINE_ID>.env`; default directory `~/.config/mongodb-log-diagnostic`, set `ENV_BACKUP_DIR=` to disable the copy). The recovered file is written with mode 600, only the names of plain variables are printed (never values), and Secret Manager variables (`secretEnv`) are only counted (no names) because an env file cannot hold them; re-add them from the engine configuration. An existing `ENV_FILE` is always used unchanged; with nothing to recover the deploy stops.

Before deployment, confirm that the runtime identity can read only the required input objects/secrets and write only the intended report locations. The architecture guide is the source of truth for gateway settings and the complete deployment configuration.

The repository also contains `deploy/gcp/deploy.sh` and `deploy/gcp/deploy-adk-agent-engine.sh`. The current Markdown does not clearly explain how those entry points relate to the top-level Agent Engine redeploy scripts. Treat them as separate deployment paths until their target and invocation are explicitly documented; do not combine their instructions by assumption.

### AWS

The AWS profile uses the AWS region, S3 storage, and the configured model provider (including Bedrock where selected). Atlas API credentials should be supplied through the configured secret mechanism rather than committed in an env file. Install the AWS dependency set from `requirements-aws.txt`, configure the required IAM permissions, and use [`deploy/aws/deploy.sh`](deploy/aws/deploy.sh) as the deployment entry point.

The checked-in Markdown does not currently give a verified command line or a complete AWS resource/permission checklist for that script. Inspect its usage and prerequisites before running it; this is an identified documentation gap, not a command to guess. See [`DOCUMENTATION_REVIEW.md`](DOCUMENTATION_REVIEW.md).

## Local models (e.g. Gemma, no server)

Both parts can run on a local model. By default the model runs **inside the Python process** (llama.cpp via `llama-cpp-python`): no Ollama, no server, nothing listens on a port, and prompts never leave the machine. Both options are opt-in and independent; nothing changes unless you set them.

| Part | Setting | Default when set |
|---|---|---|
| Node reports and cluster summary | `MONGODB_LOG_DIAG_LLM_PROVIDER=local` | in-process Gemma 4 12B instruct, Q4_K_M GGUF (~7.7 GB, downloaded once from Hugging Face) |
| ADK orchestration agent | `MONGODB_LOG_DIAG_ADK_PROVIDER=local` | the same in-process model, loaded once and shared with the reports |

```bash
pip install -r requirements-local-llm.txt       # llama-cpp-python (+ Metal on Apple Silicon), huggingface-hub

# Reports through the sample runner: choose report provider "local", runtime "embedded".
./samples/macos-local-atlas-folder-test.sh

# Reports with the pipeline CLI.
export MONGODB_LOG_DIAG_LLM_PROVIDER=local
export MONGODB_LOG_DIAG_REPORT_MAX_INPUT_CHARS=60000 MONGODB_LOG_DIAG_REPORT_MAX_TOKENS=16000
python -m agent.handler --stage report --log-date 2026-11-28

# ADK agent and reports both on the local model, local storage, no Google Cloud.
pip install google-adk==1.39.1
export CLOUD_PROVIDER=local MONGODB_LOG_DIAG_ADK_PROVIDER=local MONGODB_LOG_DIAG_LLM_PROVIDER=local
export MONGODB_LOG_DIAG_BUCKET=file://$HOME/mongodb-logs ATLAS_CONFIG_FILE=$PWD/secret.json   # keys-only file
adk web    # from the repository root; select google_adk_agent
```

* `MONGODB_LOG_DIAG_LOCAL_LLM_MODEL` is a `.gguf` path or `<huggingface-repo>:<file>`; `MONGODB_LOG_DIAG_LOCAL_LLM_NUM_CTX` (default 65536) is the context window. The report system prompt alone is about 25k tokens; the output budget is capped to what the context still holds.
* The agent's tool calls are constrained to JSON by a llama.cpp grammar, so they do not depend on the model's own tool-call template.
* Memory: about 8 GB for the 12B Q4 model plus the context. On a smaller machine use a smaller GGUF (for example Gemma 4 E4B) and a lower context.
* Optional external servers still work: `MONGODB_LOG_DIAG_LOCAL_LLM_API=ollama` or `openai` (vLLM, LM Studio, llama.cpp server, LiteLLM) with `MONGODB_LOG_DIAG_LOCAL_LLM_BASE_URL`; for the agent, `MONGODB_LOG_DIAG_ADK_MODEL=ollama_chat/<model>` (needs `litellm`).
* Report quality depends on the model size. Compare a local run with a cloud run on the same day before relying on it.

## Configuration

Use [`env.example`](env.example) as the variable-name catalogue. Copy it to a private runtime env file and set only the variables needed by the selected profile. Do not commit real credentials, secret values, customer logs, or generated reports.

Configuration is grouped by purpose:

- **Execution and providers:** cloud/runtime selection, input mode, storage backend, LLM provider, and model.
- **Input and storage:** local path or bucket, object prefix, region/project, and report/output locations.
- **Atlas:** group/cluster selection and API credentials; use Secret Manager or AWS Secrets Manager when supported by the deployment.
- **Analysis:** extraction limits, time windows, model parameters, output controls, and optional FTDC/observability settings.
- **Gateway and agent runtime:** gateway enablement, CA/fingerprint settings, engine identity, and deployment-specific values.
- **Notifications:** notification settings documented in [`docs/notifications.md`](docs/notifications.md).

For exact names, defaults, and profile-specific requirements, use the configuration tables in [`architecture_and_agent_spec.md`](architecture_and_agent_spec.md) together with [`env.example`](env.example). Some comments in `env.example` need reconciliation with the provider loader; see the audit findings before relying on those comments.

## Skills

The project is organized around seven skills. Each new skill README gives a short purpose, entry points, links, and relevant validation guidance; the corresponding `SKILL.md` remains the detailed agent instruction.

| Skill | Purpose | Guide |
|---|---|---|
| AWS storage | S3/object-storage and AWS secret integration | [`skills/aws-storage/README.md`](skills/aws-storage/README.md) · [`SKILL.md`](skills/aws-storage/SKILL.md) |
| GCP storage | Google Cloud Storage and Secret Manager integration | [`skills/gcp-storage/README.md`](skills/gcp-storage/README.md) · [`SKILL.md`](skills/gcp-storage/SKILL.md) |
| Atlas logs | Atlas log collection and API configuration | [`skills/mongodb-atlas-logs/README.md`](skills/mongodb-atlas-logs/README.md) · [`SKILL.md`](skills/mongodb-atlas-logs/SKILL.md) |
| MongoDB observability | Optional Atlas observability evidence and configuration | [`skills/mongodb-observability/README.md`](skills/mongodb-observability/README.md) · [`SKILL.md`](skills/mongodb-observability/SKILL.md) |
| MongoDB log diagnostic | Log/FTDC extraction, evidence, and diagnostic analysis | [`skills/mongodb-log-diagnostic/README.md`](skills/mongodb-log-diagnostic/README.md) · [`SKILL.md`](skills/mongodb-log-diagnostic/SKILL.md) |
| Notification preview | PNG previews of the Slack message and Jira issues | [`skills/notification-preview/README.md`](skills/notification-preview/README.md) · [`SKILL.md`](skills/notification-preview/SKILL.md) |
| Report PDF | PDF copies of all reports in `<day>/cluster/reports/pdf/`, with links between the PDFs (`MONGODB_LOG_DIAG_PDF_EXPORT`, default on) | [`skills/report-pdf/README.md`](skills/report-pdf/README.md) · [`SKILL.md`](skills/report-pdf/SKILL.md) |

## Project summary

When no cluster is selected and the project has more than one, the run ends with one short status page for the whole project:

- `<prefix>/<day>/project/reports/project-summary.md`
- `<prefix>/<day>/project/reports/project-summary.pdf` (skipped with `MONGODB_LOG_DIAG_PDF_EXPORT=false`)

It shows three statuses (green OK, orange warning, red critical), for the project and for each cluster:

| Status | Critical | Warning |
|---|---|---|
| Global | a resource over its limit, or a P0 | the cache near a limit |
| Hardware | CPU, memory, cache or disk over its limit | the cache near a limit |
| Workload | a P0 | a P1, no P0 |

A P1 never changes the global status. When nothing is found but data is missing, the status is Unknown, not OK. The page also has the P0 and P1 counts, CPU, memory, cache and disk of each cluster, with links to the cluster summaries. P0 findings are named; P1 are only counted. When at least two of the last 8 days have reports, it also shows the P0 evolution day by day, for the project and for each cluster. With metrics for at least two of these days, it shows the resource evolution too: the highest peak of each resource against its limit, and the hardware status of each cluster. Atlas keeps 5-minute metrics for 48 hours: older days, marked `~`, are judged on hourly data and are not directly comparable with recent ones, unless they were collected while recent. A day without data is shown as missing, not as 0 or OK. It is built from the stored results, with no extra model or Atlas call. Run `--stage cluster-summary` to write it again for a day already reported.

## Documentation map

- [Architecture and Agent Specification](architecture_and_agent_spec.md) — architecture, deployment profiles, and configuration reference.
- [Agent Specification](docs/mongodb_log_diagnostic_agent_spec.md) — agent contract and deployment assumptions for its stated scope.
- [Notifications](docs/notifications.md) — notification configuration and behavior.
- [Tracked issues](docs/tracked-issues.md) — mark an issue as on the way or ignored (Jira, agent chat or command line).
- [Local sample instructions](samples/README.md) — local, bucket, and Atlas sample modes.
- [Manual collection](scripts/manual_collection/README.md) — customer-run collection workflow and security boundaries.
- [Compressed-log splitting](scripts/split_gz_usage.md) — usage notes for the gzip splitting utility.

## Security and operational boundaries

- Keep secrets in a secret manager where the deployment supports it; keep local env files private and out of version control.
- Treat raw MongoDB logs, Atlas API responses, extracted artifacts, and generated reports as customer-sensitive data.
- Grant least-privilege read/write access to the selected source and output locations.
- The offline self-test is not a substitute for a credentialed integration test or a cloud deployment validation.
- Review the source scripts and their required permissions before deploying; this README does not claim that unverified deployment commands have been executed.
