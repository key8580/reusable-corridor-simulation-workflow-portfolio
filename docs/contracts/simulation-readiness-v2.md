# Simulation Readiness Gates v2

**Status:** Implemented for read-only schema-v2 evidence evaluation
**Scope:** Freeway-corridor readiness from project setup through run registration

## Relationship to v1

This version preserves the pipeline targets, gates, and evidence rules in
[Simulation Readiness Gates v1](simulation-readiness-v1.md), except for the G4
ramp-mapping policy and the readiness-report schema version. V1 remains
available as the historical contract. Evaluator reports conforming to this
contract use `schema_version: 2`.

## G0 corridor preparation

G0 is a pre-run preparation step and does not change the G1-G11 stage order.
`src/corridor_input_preparation.py` generates run-scoped candidates from raw
AADT, truck-volume, ramp-function, interchange, and source-network inputs.
Its manifest records source and candidate checksums. Before G1-G6 can start,
the prepared configuration must include the G0 acceptance record and the
network-baseline acceptance record. G1 verifies the reviewed G0 checksums;
G3 independently validates the exact accepted network; G4 independently
audits and requires review of the final ramp mapping. The pre-run acceptance
does not bypass any downstream artifact-scoped gate.

The local dashboard's G0 Preparation view runs the same preparation and
acceptance commands as background jobs. It displays candidate paths and
checksums, but GIS/network inspection and candidate edits remain explicit
reviewer actions before acceptance.

## G4 ramp-mapping qualification

Automated mapping audit findings do not have to be zero for a corridor to
qualify. G4 uses automated audit, deterministic reconciliation, hash-scoped
manual review, and recorded acceptance:

- Missing SUMO edges in the selected network are hard blockers and cannot be
  waived by a review.
- Unmapped inventory movements, mapping-only rows, duplicate keys, and invalid
  movement records are reviewable conditions. The audit reports each finding
  and emits `CONDITIONAL_PASS` when such findings exist without hard blockers.
- A `PASS` or `CONDITIONAL_PASS` report is not sufficient by itself. G4 also
  requires a reconciliation artifact, a manual review record, and a
  scope-specific acceptance artifact.
- Review records are valid only for the exact corridor, network, inventory,
  mapping, finding signature, and conditions recorded in the G4 report.
  Changes to any of these inputs/findings require a new review.
- Accepted conditions remain visible in readiness output and do not imply
  that every mapped edge was geometrically verified or that the mapping has
  zero discrepancies.

The report's `input_sha256` object identifies the hashes for `network`,
`ramp_mapping`, and `ramp_inventory`; when the configured mapping is JSON, it
also includes `ramp_mapping_source`. Its `finding_signature` is the SHA-256 of
the canonical JSON finding object: UTF-8 encoded JSON with sorted keys and
compact separators. The reconciliation artifact binds that signature and
input hashes to the exact report artifact ID and checksum.

A manual review record has this shape:

```json
{
  "schema_version": 1,
  "corridor_id": "i4",
  "review_scope": "G4_ramp_mapping",
  "reviewer": "reviewer identifier",
  "reviewed_at": "ISO-8601 timestamp",
  "decision": "accept_conditional_pass",
  "reviewed_input_sha256": {
    "network": "sha256",
    "ramp_mapping": "sha256",
    "ramp_inventory": "sha256"
  },
  "finding_signature": "sha256",
  "conditions": ["documented audit condition"],
  "review_notes": "Review scope and decision rationale."
}
```

For a clean report, the decision is `accept`; for a report with conditions it
must be `accept_conditional_pass`. A reviewer may use `reject` for either
result. The resulting `ramp_mapping_acceptance` artifact records an accepted
or rejected `workflow_baseline` decision referencing the exact report artifact
ID and checksum, review artifact ID, and finding signature.

The configured review file is supplied through
`inputs.ramp_mapping_review`. G4 registers these run-scoped artifacts:

- `ramp_mapping_input` and `ramp_inventory_input`: immutable input snapshots.
- `ramp_mapping_report`: automated audit result and conditions.
- `ramp_mapping_reconciliation`: report checksum, input hashes, findings, and
  deterministic signature.
- `ramp_mapping_review`: the hash-scoped manual review record.
- `ramp_mapping_acceptance`: the explicit workflow-baseline decision.

Required same-run artifact inputs:

| Output artifact | Required inputs |
|---|---|
| `ramp_mapping_report` | `network`, `data_summary`, `ramp_mapping_input`, `ramp_inventory_input` |
| `ramp_mapping_reconciliation` | `ramp_mapping_report`, `ramp_mapping_input`, `ramp_inventory_input` |
| `ramp_mapping_review` | `ramp_mapping_report`, `ramp_mapping_reconciliation` |
| `ramp_mapping_acceptance` | `ramp_mapping_report`, `ramp_mapping_review` |

G4 remains incomplete if the review or acceptance artifact is absent, and
blocked if the review is stale, mismatched, rejected, or the audit has a hard
blocker. A matching accepted decision allows the gate to pass or conditionally
pass according to the audit report.

For a clean `PASS` report generated without a configured review file, the
execution may pause after G4 and accept the exact report through
`workflow_runner.py --resume-g4-acceptance`. The command requires the report
artifact ID and SHA-256, reviewer, and review notes; it creates the review and
acceptance artifacts without changing the report, then resumes at G5. A
conditional report still requires its hash-scoped review before G4 can pass.
When review is recorded after the audit, the immutable report may retain
`manual_review_status: "MISSING"`; readiness validates the separately
registered review and acceptance against that exact report.

## G5 OD demand qualification

G5 runs the OD Agent against the exact network and ramp-mapping snapshots
accepted by G3 and G4 in the same execution. It also records the generated OD
execution configuration, the directional summary, and one OD-pair CSV for
each enabled direction:

| Output artifact | Required same-run inputs |
|---|---|
| `od_execution_config` | `network`, `data_summary`, `ramp_mapping_report`, `ramp_mapping_input` |
| `od_summary` | `network`, `data_summary`, `ramp_mapping_report`, `ramp_mapping_input`, `od_execution_config` |
| `od_pairs_{direction}` | `network`, `data_summary`, `ramp_mapping_report`, `ramp_mapping_input`, `od_execution_config` |

The execution config points to the immutable network and mapping snapshots and
to the configured AADT and boundary-demand inputs. Optional ramp-attachment
input is passed through when configured. Agent output is isolated beneath the
execution's G5 stage; it does not overwrite shared OD-agent outputs.

Each enabled direction must have an OD summary and pair file. G5 validates
both `unallocated_origin_demand_veh_h` against
`{direction}_OD_unallocated_veh_h` and
`unserved_destination_demand_veh_h` against
`{direction}_destination_shortfall_veh_h`. Missing, malformed, non-finite, or
negative values block G5. A positive shortfall is conditional only when it
does not exceed its configured `accepted_shortfalls` limit; an over-limit
shortfall blocks progression. A limit is a tolerance, not user approval:
readiness still requires an explicit accepted `workflow_baseline` decision
referencing the exact `od_summary` artifact. The decision is recorded as the
separate, immutable `workflow_baseline_acceptance_g5` artifact, which depends
on that OD summary; the G3 `baseline_acceptance` artifact is not rewritten.
Without that decision, G5 remains incomplete. Prior OD acceptance records do
not automatically apply to new execution outputs. After the decision is
verified, `workflow_runner.py --resume-g5-acceptance` resumes that same
execution at G6 using the registered G5 outputs.

## G6 route qualification

G6 runs the Route Agent from the same execution's network, accepted G4 mapping,
OD summary, and one G5 OD-pair artifact per enabled direction. Before invoking
the agent, the adapter classifies mainline edges by their geometry relative to
the ordered `corridor_sequence`, configured positive `mainline_corridor_buffer_m`,
and each direction's `corridor_order`. Configured boundary and mapped-ramp edges
are kept as direction-specific access edges, not treated as mainline. The
adapter registers the corridor sequence, network, and mapping identities with
the resulting `route_direction_constraints`; the Route Agent must use and
identify that exact artifact for each direction. Directional edge allowlists
must be disjoint. G6 requires the configured `route.path_method` to be
`directed_breadth_first`; shortest-distance routing is rejected. The adapter
verifies the emitted route XML against the directional validation CSVs,
network, and constraint sets, then combines the directional route files while
deduplicating identical vehicle-type definitions.

| Output artifact | Required same-run inputs |
|---|---|
| `route_direction_constraints` | `network`, `ramp_mapping_input`, `route_corridor_sequence_input` |
| `route_execution_config` | `network`, `od_summary`, `ramp_mapping_input`, `route_direction_constraints`, `route_corridor_sequence_input`, `od_pairs_{direction}` |
| `route_summary` | `network`, `od_summary`, `ramp_mapping_input`, `route_execution_config`, `route_direction_constraints`, `route_corridor_sequence_input`, `od_pairs_{direction}` |
| `combined_route_file` | `network`, `od_summary`, `ramp_mapping_input`, `route_execution_config`, `route_direction_constraints`, `route_corridor_sequence_input`, `od_pairs_{direction}` |
| `route_validation_report` | `network`, `od_summary`, `ramp_mapping_input`, `route_execution_config`, `route_direction_constraints`, `route_corridor_sequence_input`, `route_summary`, `combined_route_file`, `od_pairs_{direction}` |

The per-direction pair inputs expand to one artifact for every enabled
direction. The corridor sequence is required and snapshotted in the G6 stage.
Optional ramp-attachment inputs are also snapshotted and linked when configured.

G6 reports local-road paths, opposite-direction contamination, invalid
generated routes, and interchange-bypass paths as separate constraint counts.
Unroutable OD pairs and their demand are reported separately from unsafe
generated routes. A positive unrouted-demand difference may be conditional
only when it is within the configured direction-specific route limit; the
limit is not acceptance. Readiness still requires an explicit accepted
`workflow_baseline` decision bound to the exact `route_summary`. Constraint
violations and over-limit demand block G6. The decision is recorded as a
separate, immutable `workflow_baseline_acceptance_g6` artifact, with the exact
route-summary artifact ID and SHA-256 as its subject and input. The G5 OD
acceptance does not implicitly accept G6 route shortfalls.

## G7 smoke simulation

The G7 adapter runs the configured smoke duration using only the accepted
execution's registered `network` and `combined_route_file` artifacts. It
writes the SUMO configuration, statistics, and smoke report beneath the same
execution's G7 stage. The report binds its metrics to the exact network and
route artifact IDs; readiness requires the configured duration and the
`loaded`, `inserted`, `completed_trips`, `collisions`, and `teleports` metrics.
Collisions and teleports must be zero unless a scope-specific decision
explicitly accepts the exact smoke evidence.

## G8 validation

The G8 adapter loads the execution's registered network and evaluates its
registered OD summary, route summary, combined route file, and smoke report.
It writes `validation_report` only beneath that execution's G8 stage and
records the artifact IDs for every consumed input. The report must confirm
that the network loaded, smoke checks passed, and its lineage matches the
selected execution.

Configured shortfall limits are tolerances, not approval. If G8 reports
`CONDITIONAL_PASS`, readiness requires an explicit `workflow_baseline`
decision for that exact `validation_report` artifact and checksum before G9
production can run. Prior G5/G6 acceptances do not implicitly accept G8
validation. The decision is recorded as the immutable
`workflow_baseline_acceptance_g8` artifact, which depends on the report. The
`workflow_runner.py --resume-g8-acceptance` option verifies and records an
explicit decision and reopens that execution; it does not start G9.

## G9 production simulation

The G9 adapter runs only after G8 readiness passes with its required
acceptance. It uses the same execution's registered network, combined route
file, and validation report; the production report records all three artifact
IDs and must match the configured production duration. The SUMO configuration
and statistics are stored beside the report in the execution's G9 stage.
Collisions and teleports must be zero for G9 to pass directly. Non-zero safety
metrics make G9 conditional and require a matching `simulation_baseline`
decision before downstream analysis.

## G10 traffic analysis and scenarios

The G10 adapter consumes the selected execution's G8 validation and G9
production report/statistics, accepted G3 network, G4 mapping, G5 directional
OD pairs, and G6 corridor sequence and directional-route constraints. It
rewrites the agent configuration so both analysis agents and every generated
scenario route, SUMO configuration, and result stay under the selected
execution's G10 stage; it does not write into shared legacy run outputs.
Scenario multipliers greater than 1.0 run at the configured production
duration. Scenario routes must identify the exact G6 directional-constraint
artifact, and the reports bind their results to the G8/G9 artifact IDs.
Unconfigured scenarios are explicitly reported as skipped.

| Output artifact | Required same-run inputs |
|---|---|
| `analysis_execution_config` | `network`, `ramp_mapping_input`, `route_direction_constraints`, `route_corridor_sequence_input`, `od_pairs_{direction}` |
| `traffic_analysis_summary` | `analysis_execution_config`, `production_simulation_report`, `production_simulation_statistics`, `validation_report`, `ramp_mapping_input` |
| `scenario_analysis_summary` | `analysis_execution_config`, `production_simulation_report`, `production_simulation_statistics`, `validation_report`, `network`, `ramp_mapping_input`, `route_direction_constraints`, `route_corridor_sequence_input`, `od_pairs_{direction}` |
| `scenario_comparison` | `analysis_execution_config`, `production_simulation_report`, `production_simulation_statistics`, `validation_report`, `network`, `ramp_mapping_input`, `route_direction_constraints`, `route_corridor_sequence_input`, `od_pairs_{direction}` |

Traffic-analysis limitations require an explicit `workflow_baseline` decision
bound to the exact `traffic_analysis_summary`; conditional scenario rows
require an explicit `scenario_result` decision bound to the exact
`scenario_comparison`. These decisions are recorded in the
`workflow_acceptance_g10` artifact. The
`workflow_runner.py --resume-g10-acceptance` option verifies the supplied
artifact IDs and SHA-256 values before reopening the execution. A G8
acceptance does not implicitly accept G10 results.

## G11 report and run registry

The G11 adapter generates a technical report from the selected execution's
registered validation, production, traffic-analysis, and scenario evidence.
The report remains inside that execution's G11 stage and records its
`workflow_id`, `run_id`, `execution_id`, artifact lineage, limitations,
scenario warnings, the G3 network-baseline decision, and all recorded G5/G6/G8/G10
acceptance decisions. Its `report_status` identifies the baseline acceptance
status and references each acceptance artifact and accepted subject by ID and
SHA-256. G11 also registers a
`technical_report` artifact and a `report_status` artifact whose `artifact_ids`
cover the required pipeline evidence, including the report itself.

The Report Agent manifest is indexed with the same workflow and execution
identity. For configured scenarios, G11 indexes the matching Scenario Analysis
Agent manifest and the scenario rows from `scenario_comparison`; registry
scenario names, multipliers, durations, and statuses must match that artifact.
After finalizing G11, the report and status summary include the finalized G11
stage record and the complete execution-scoped registry summary. The registry
check requires the execution-scoped G1-G10 stage manifests and Report Agent
record to be terminal and consistent with their on-disk manifests.
G11 is incomplete when report or registry evidence is missing and blocked when
identity, manifest, or scenario data disagree.

Run G11 on the accepted execution with:

```powershell
python src\workflow_runner.py --run-id i4-smoke-20261128 --execution-id <execution-id> --run-g11-report
```
