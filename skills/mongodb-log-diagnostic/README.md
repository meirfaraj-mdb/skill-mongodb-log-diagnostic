# MongoDB Log Diagnostic Skill

This is the core analysis skill for turning extracted MongoDB log and diagnostic evidence into a prioritized, evidence-based diagnostic report. The detailed operating rules live in [`SKILL.md`](SKILL.md); the reference files below define extraction and analysis behavior.

## Read first

- [Project overview](../../README.md)
- [Detailed skill instructions](SKILL.md)
- [Architecture and configuration reference](../../architecture_and_agent_spec.md)
- [Local sample and offline self-test](../../samples/README.md)

## Main components

- `scripts/` — parsers and extraction helpers used by the skill.
- `references/analysis-prompt.md` — analysis guidance.
- `references/extracted-signal-reference.md` — definitions and interpretation of extracted evidence.
- `references/multi-file-extraction.md` — handling multiple log files.
- `references/query-performance-rules.md` and `references/resource-investigation-rules.md` — focused investigation guidance.
- `tests/` — skill-level checks used by the repository test workflow.

The `analysis-prompt.offline-cve-overlay.md` and `scripts/prompt-ftdc.md` are specialized supporting material; follow the main skill instructions to determine when they apply.

## Configuration and safety

Use [`../../env.example`](../../env.example) for supported runtime settings and the architecture guide for defaults/profile behavior. Prefer bounded time windows, preserve source provenance, and avoid treating extracted signals as proof beyond the evidence. Logs, FTDC, extracted artifacts, and reports may include customer-sensitive data; use approved storage and access controls.

## Local validation

From the repository root, run the offline self-test:

```bash
./samples/macos-local-atlas-folder-test.sh --mode selftest
```

For the sample workflow and its other modes, see [`../../samples/README.md`](../../samples/README.md). The self-test is useful without a cloud platform, but it is not a deployment or live-provider integration test.

## Related skills

- [MongoDB observability](../mongodb-observability/README.md)
- [Atlas log collection](../mongodb-atlas-logs/README.md)
- [GCP storage](../gcp-storage/README.md)
- [AWS storage](../aws-storage/README.md)
