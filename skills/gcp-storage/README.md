# GCP Storage Skill

This skill provides Google Cloud Storage and secret access for the diagnostic pipeline. It is the GCP storage adapter, not the complete Agent Engine deployment guide.

## Read first

- [Project overview and deployment profiles](../../README.md)
- [Detailed skill instructions](SKILL.md)
- [Architecture and configuration reference](../../architecture_and_agent_spec.md)

## Responsibilities

- Read and write configured artifacts in Google Cloud Storage.
- Retrieve configured secrets through Google Cloud Secret Manager when enabled.
- Expose the shared storage contract used by collection and diagnostic steps.

## Configuration and prerequisites

Use the GCP profile in [`../../env.example`](../../env.example) and the GCP sections in [`../../architecture_and_agent_spec.md`](../../architecture_and_agent_spec.md). Configure the project, region, bucket/object locations, and runtime identity with least-privilege access to the required source, destination, and secrets. Keep credentials out of committed files.

The project-level GCP dependency set is `requirements-gcp.txt`. The managed Agent Engine flows are documented in the root README and the top-level `redeploy_agent*.sh` scripts. The separate `deploy/gcp/` scripts need a clear statement of their target and relationship to those flows.

## Validation

Run the repository's offline self-test from the root:

```bash
./samples/macos-local-atlas-folder-test.sh --mode selftest
```

This does not validate GCP credentials, IAM, bucket access, gateway routing, or an Agent Engine deployment. Test those separately in a non-production project.

## Related skills

- [AWS storage](../aws-storage/README.md)
- [Atlas log collection](../mongodb-atlas-logs/README.md)
- [MongoDB log diagnostics](../mongodb-log-diagnostic/README.md)
