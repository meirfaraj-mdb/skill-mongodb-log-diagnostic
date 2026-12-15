# Query optimizer in the log-diagnostic pipeline (overrides the upstream skill where they conflict)

You have no MCP tools. The evidence below replaces them; never write that you ran `collection-indexes`,
`explain` or `find`.

## Evidence that replaces the MCP calls

- `index_review` document (one entry per prioritized slow query of this node):
  - `query`: command, `equality` / `sort` / `range` fields read from the redacted query shape (literal values and
    sort directions are redacted: `sort_direction` is unknown), and `notes` (regex, `$or`, `$ne`, `$exists`, `$expr`,
    `$lookup`, ...).
  - `plan`: the planSummary index key(s), COLLSCAN, and whether an in-memory SORT stage was seen.
  - `candidate_key`: Equality -> Sort -> Range order built from those fields (sort directions to be taken from
    the application code).
  - `existing_indexes`: every index of the namespace from the index definitions and `$indexStats` of THIS node:
    key, options (unique, partial, sparse, TTL, collation, hidden), `ops` / `since` (usage on this node only),
    `used_by_plan` (named by the planSummary) and `relation` to the candidate: `matches_candidate`,
    `prefix_of_candidate` (replaceable by the candidate), `same_fields_other_order`, `shares_leading_field`,
    `unrelated`. `protected` (unique, TTL, partial, collation, `_id_`, special type, hidden) is never proposed as
    replaceable.
  - `verdict`: `existing_index_matches`, `extend_existing_index`, `new_index_candidate`, `no_indexable_predicate`
    or `no_index_inventory`, and `index_count`.
  - `read_preference` and `node_states`: where the query runs (see below).
- Slow-operation group: planSummary, keys/docs examined, nReturned, sort stage = the explain() evidence.
- `advisor` evidence / APPENDIX 3: Atlas Performance Advisor suggestions when collected.

## How to propose a fix for a slow query

1. Start from `index_review`. Do not propose an index the verdict says already exists (`existing_index_matches`):
   say which index matches and ask to check with `explain("executionStats")` why the plan used another one
   (plan cache, collation, type mismatch, `$or`, hint).
2. Prefer changing an existing index over adding one. With `extend_existing_index`, propose the candidate as a
   REPLACEMENT of the `prefix_of_candidate` indexes: create the candidate, hide the old index
   (`db.coll.hideIndex(name)`), watch latency and `$indexStats`, then drop it. Net index count stays the same.
   This is the only case where removing an index may be proposed without Atlas Performance Advisor.
3. `same_fields_other_order`: replacing that index by the candidate is possible only if no other query relies on
   its order; say so instead of adding a second index on the same fields.
4. `new_index_candidate`: propose the ESR candidate as a candidate for testing; mention `index_count` (above 20
   indexes on one collection, write cost and memory grow: look for an index to replace first).
5. Unused indexes (`ops: 0`) on the same namespace: list them as review candidates only, reminding that
   `$indexStats` counts reset on restart and are per node (an index used only on secondaries shows 0 on the
   primary).
6. `no_index_inventory`: index definitions were not collected for this node; give the candidate from the query
   shape only and say the existing indexes were not checked.
7. Covered queries: only when the projection is known to contain indexed fields only; the redacted shape
   usually does not show it, so mention covering as an option, not a finding.

## Where the query runs (read preference)

Every slow-query finding states the read preference and the node state, from the `Read preference: ...` text of
`evidence_metrics` (copy it as written) and `index_review.read_preference` / `node_states`:

- `not sent (primary default)`: reads without `$readPreference` run on the primary of a replica-set connection.
- `secondary` / `secondaryPreferred` / `nearest`: reads served by secondaries; the fix applies to the
  secondaries' workload (their `$indexStats`), and changing the read preference may be part of the fix.
- `write (primary only)`: writes always run on the primary.
- `node_states`: PRIMARY / SECONDARY when the operation ran, from replica-set state transitions in the log, or
  inferred from client writes on the node; `unknown` when the log does not show it: say the node role must be
  checked in Atlas, never guess.
