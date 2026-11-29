# AWS Storage Skill

This skill provides the AWS-side storage and secret access used by the diagnostic pipeline. It is an implementation adapter: the orchestration and diagnostic instructions are in the root project and the MongoDB diagnostic skill.

## Read first

- [Project overview and deployment profiles](../../README.md)
- [Detailed skill instructions](SKILL.md)
- [Architecture and configuration reference](../../architecture_and_agent_spec.md)

## Responsibilities

- Read and write the configured object-storage artifacts in AWS (S3).
- Retrieve configured secrets through the AWS secret integration where enabled.
- Apply the shared storage contract expected by the rest of the pipeline.

## Configuration and prerequisites

Use the AWS profile in [`../../env.example`](../../env.example) and the AWS configuration section in [`../../architecture_and_agent_spec.md`](../../architecture_and_agent_spec.md). Configure an AWS region, bucket/object locations, and an execution role with least-privilege access to the required input, output, and secret resources. Do not place production secrets in committed files.

The project-level AWS dependency set is `requirements-aws.txt`. AWS deployment assets are under [`../../deploy/aws/`](../../deploy/aws/); see the root README and review report for the currently undocumented invocation details.

## Validation

Run the repository's offline self-test from the root:

```bash
./samples/macos-local-atlas-folder-test.sh --mode selftest
```

That validates local checks, not AWS credentials or deployed S3 access. A separate credentialed AWS integration test should be run in a non-production account before rollout.

## Related skills

- [GCP storage](../gcp-storage/README.md)
- [Atlas log collection](../mongodb-atlas-logs/README.md)
- [MongoDB log diagnostics](../mongodb-log-diagnostic/README.md)
