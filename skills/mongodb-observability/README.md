# MongoDB Observability Skill

This skill is intended to provide optional Atlas observability evidence that can enrich a log-based diagnostic. Its reference schema describes observability-related configuration and evidence such as performance, index, and resource signals.

## Read first

- [Project overview](../../README.md)
- [Detailed skill instructions](SKILL.md)
- [Observability configuration schema](references/config-schema.md)
- [Architecture and configuration reference](../../architecture_and_agent_spec.md)

## Configuration and use

Use the observability-related settings in [`../../env.example`](../../env.example) and the [configuration schema](references/config-schema.md). Enable only the data sources needed for the investigation, and grant the runtime identity only the Atlas/API permissions required to retrieve them. Observability data can contain customer and workload details; handle it with the same care as logs and reports.

The provider loader maps several observability settings, but a comment in `env.example` says otherwise. That comment and the complete supported-variable list should be reconciled before relying on it. The configuration schema also links to a root `OBSERVABILITY_USAGE.md` that is not present in the repository tree; use the architecture guide until that broken link is fixed.

## Important documentation caveat

The current `SKILL.md` front matter/heading appears to reuse the generic MongoDB Log Diagnostic description and title. Confirm the intended distinction between this skill and [`mongodb-log-diagnostic`](../mongodb-log-diagnostic/README.md), then update the skill metadata and examples so agent routing is unambiguous.

## Validation

The repository offline self-test is:

```bash
./samples/macos-local-atlas-folder-test.sh --mode selftest
```

This does not validate live Atlas observability API access. Test enabled data sources using a non-production or explicitly approved Atlas scope.

## Related skills

- [MongoDB log diagnostics](../mongodb-log-diagnostic/README.md)
- [Atlas log collection](../mongodb-atlas-logs/README.md)
