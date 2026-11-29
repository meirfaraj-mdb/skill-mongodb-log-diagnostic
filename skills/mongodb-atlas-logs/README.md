# MongoDB Atlas Logs Skill

This skill handles Atlas log collection through the Atlas API and prepares the collected data for the rest of the diagnostic pipeline. It complements, but does not replace, the log extraction and analysis skill.

## Read first

- [Project overview](../../README.md)
- [Detailed skill instructions](SKILL.md)
- [Atlas configuration schema](references/config-schema.md)
- [Architecture and configuration reference](../../architecture_and_agent_spec.md)

## Responsibilities

- Select the configured Atlas project/group, cluster, host, and requested log types.
- Authenticate to the Atlas API using the configured credentials/secret source.
- Collect and stage the requested files using the selected storage adapter.

## Configuration and prerequisites

Use the Atlas-related names and defaults in [`../../env.example`](../../env.example) and the dedicated [configuration schema](references/config-schema.md). The Atlas API key must have the required log-download permissions and should be supplied through the configured secret mechanism for deployed environments. Confirm the cluster/host and log window before collection; log collection can retrieve sensitive customer information.

## Validation

The offline project self-test is:

```bash
./samples/macos-local-atlas-folder-test.sh --mode selftest
```

It does not call the Atlas API. The sample's Atlas mode and any live collection validation require valid Atlas API credentials and a deliberate test scope; see [`../../samples/README.md`](../../samples/README.md).

## Related skills

- [AWS storage](../aws-storage/README.md)
- [GCP storage](../gcp-storage/README.md)
- [MongoDB log diagnostics](../mongodb-log-diagnostic/README.md)
- [MongoDB observability](../mongodb-observability/README.md)
