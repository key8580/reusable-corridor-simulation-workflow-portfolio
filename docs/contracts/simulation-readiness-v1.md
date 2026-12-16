# Simulation Readiness Gates v1

**Status:** Implemented for read-only schema-v2 evidence evaluation
**Scope:** Uncalibrated freeway-corridor workflow, from project setup through run registration

## Purpose and related contracts

This specification defines the evidence required before each stage of the
reusable corridor workflow may proceed. It does not itself execute agents or
certify a run. The readiness evaluator must use the existing agent checks and
run-scoped artifacts rather than infer success from file presence alone.

Related contracts:

- [Corridor Configuration v1](corridor-configuration-v1.md)
- [Run and Artifact v2](run-artifact-v2.md)
- [Agent I/O v1](agent-io-v1.md)
- [Reusable freeway workflow](../Reusable_Freeway_Corridor_Simulation_Agent.md)

Calibration is outside this readiness profile. It remains blocked until
observed field data is supplied and explicitly brought into scope. A workflow
can be ready and complete as an uncalibrated simulation without claiming
field-calibrated accuracy. Publishing is also separate and always requires
explicit authorization.

## Readiness targets

The evaluator reports whether the next requested target is allowed:

| Target | Required evidence |
|---|---|
| `smoke` | Gates G0-G6 pass; authorizes only the configured smoke run |
| `production` | Gates G0-G8 pass; includes a successful smoke run and its validation |
| `workflow_complete` | Gates G0-G11 complete; includes production, configured downstream work, report, and registry evidence |

Gate statuses are `PASS`, `CONDITIONAL_PASS`, `BLOCKED`, and `NOT_RUN`.
Aggregate status is:

- `BLOCKED` when a required gate has a hard failure or an unresolved required
  condition.
- `INCOMPLETE` when required evidence has not yet been produced or a required
  profile/acceptance decision is unknown.
- `READY` when all prerequisites for the requested next target are satisfied.
- `COMPLETE` only when all required stages for `workflow_complete` have
  actually finished. `COMPLETE` is not a prediction that a future run will
  succeed.

An accepted condition can satisfy a gate only when its metric is within the
declared tolerance and there is a scope-specific acceptance decision
referencing the applicable evidence. `CONDITIONAL_PASS`, a configured
`accepted_shortfalls` value, or a historical file alone does not establish
acceptance.

## Readiness report minimum shape

The evaluator's report MUST identify the profile and requested target, explain
the aggregate status, list every applicable gate, and provide actionable
blockers, missing evidence, conditions, and the next allowed action. Evidence
references MUST use artifact identities when available; file paths alone are
not run lineage.
Before orchestration assigns an execution, `execution_id` and `run_id` may be
null; they become required once an agent starts.

```json
{
  "schema_version": 1,
  "profile": "freeway-corridor-full-pipeline",
  "target": "production",
  "status": "INCOMPLETE",
  "ready_for": null,
  "workflow_id": "freeway-corridor-simulation",
  "execution_id": "execution identifier",
  "run_id": "logical run identifier",
  "corridor_id": "corridor identifier",
  "gates": [
    {
      "id": "G7",
      "stage": "Smoke simulation",
      "status": "NOT_RUN",
      "evidence": [],
      "conditions": [],
      "blockers": [],
      "missing_evidence": ["Smoke report is not available for this execution."]
    }
  ],
  "next_action": "Run the configured smoke simulation after G0-G6 pass."
}
```

The example is illustrative, not evidence for an actual execution. A
`BLOCKED` report MUST name the failed gate and reason; an `INCOMPLETE` report
MUST identify the missing evidence or profile decision.

## Pipeline gates

| Gate | Stage | Minimum evidence to pass |
|---|---|---|
| **G0** | Configuration and environment | Configuration normalizes to supported schema v1 and passes structural validation. The selected corridor profile supplies its required input keys; each required file exists and can be read. The configured SUMO executable resolves to a file, and the project-relative run root is contained and writable. This read-only evaluator does not invoke SUMO or create/claim a unique run directory; execution readiness is verified by the smoke stage. |
| **G1** | Corridor definition | Corridor Definition Agent passes. Configured boundaries and enabled directions agree with the resulting corridor definition; required boundary edges exist in the selected network. Direction-specific origins and destinations remain separate. |
| **G2** | Data preparation | Data Agent outputs exist for the same execution and pass the corridor-specific schema, units, coverage, and value checks. Directional demand semantics are resolved; an unresolved `CONDITIONAL_PASS` is not sufficient. |
| **G3** | Network | The selected network parses and loads in SUMO, matches the corridor/profile geometry, and is either already accepted by matching immutable identity or has completed required review and acceptance. A generated candidate alone is not an accepted network baseline. |
| **G4** | Ramp mapping | Every required on-ramp and off-ramp movement maps to valid edge(s) in the selected network. The mapping report has no missing SUMO edges, invalid movement roles, or unexplained inventory gaps. |
| **G5** | OD demand | OD outputs cover every enabled direction and pass schema, finite/non-negative demand, boundary, and conservation checks. Any shortfall is within the corridor's declared limit and has the required scope-specific acceptance. No unapproved redistribution or cross-direction mixing is allowed. |
| **G6** | Route generation | Routes are generated from the same execution's OD and network evidence and load against that network. Direction constraints pass: no local-road traffic, opposite-direction contamination, invalid edges, or prohibited interchange bypasses. Unrouted demand must be within an explicitly accepted corridor limit. |
| **G7** | Smoke simulation | The configured smoke duration completes and reports the expected network/routes and complete simulation metrics. The default safety threshold is zero collisions and zero teleports. Any nonzero value blocks progression unless a scope-specific acceptance explicitly covers that metric and evidence. |
| **G8** | Smoke validation / production authorization | Validation consumes the same execution's network, OD, route, and smoke artifacts; confirms network loading and configured limits; and returns `PASS` or an explicitly accepted conditional result. Only this gate authorizes the production run. |
| **G9** | Production simulation | The configured production duration completes with a valid report and metrics. Network, routes, configuration, and run identity match the validated smoke execution. Collisions and teleports remain zero by default; any exception requires explicit acceptance. |
| **G10** | Traffic analysis and scenarios | Traffic Analysis consumes production and validation evidence from the same execution and checks duration consistency. If scenarios are configured, each configured scenario completes in an isolated output location and has a comparison result; no scenario may overwrite baseline evidence. Unconfigured scenarios are explicitly reported as skipped. |
| **G11** | Report and run registry | The technical report resolves to the current execution's registered artifacts and preserves warnings, limitations, and acceptance references. Agent manifests and configured scenario results are indexed successfully for the same logical run. |

## Run lineage and evidence rules

1. Evidence generated within a workflow MUST agree on `workflow_id`,
   `execution_id`, `run_id`, and `corridor_id`.
2. A required generated input MUST resolve by artifact identity from the same
   execution. Filename similarity, latest-file lookup, or a historical
   artifact from another run is not a substitute.
3. Reused baseline evidence MUST be declared as a baseline input and identify
   its source run, immutable artifact, and applicable acceptance decision.
4. A retry creates a new execution and new artifact identities. It MUST NOT
   overwrite evidence from a prior or accepted run.
5. A missing stage result is `NOT_RUN` / aggregate `INCOMPLETE`, not a pass.
   An agent's `FAIL` or `BLOCKED` is a blocker for every target that depends on
   that stage.

When a logical `run_id` has multiple executions, readiness requires an
explicit `execution_id`; without one the result is `INCOMPLETE`, not an
arbitrary choice of the latest attempt. The wizard accepts both identifiers.

## Evaluator evidence payloads

The evaluator uses these stable artifact names in a schema-v2 `artifacts.json`:
`corridor_definition_report`, `data_summary`, `network_summary`, `network`,
`ramp_mapping_report`, `od_summary`, `route_summary`,
`route_validation_report`, `combined_route_file`, `baseline_acceptance`,
`smoke_simulation_report`, `validation_report`,
`production_simulation_report`, `traffic_analysis_summary`, and
`scenario_comparison`, and `report_status`. The scenario artifact is required
even when scenarios are unconfigured so the workflow can explicitly report
`SKIPPED`. Every consumed artifact must be inside the declared run root, have
v2 metadata, and pass its SHA-256 check.

The report payloads must use the following fields for the evaluator to verify
identity and configured thresholds:

- Corridor definition: `status`, `corridor_id`, and `enabled_directions`.
- Data summary: `status` and a passing or conditional `status` for each
  enabled direction.
- Network summary: `status` and `network_artifact_id`; the matching network
  artifact must have explicit `network_baseline` acceptance.
- Ramp mapping: `status`, empty `missing_sumo_edges`, and
  `unmapped_movements: 0`.
- OD and route summaries: per-direction `status` and respectively
  `unallocated_origin_demand_veh_h` or `demand_difference_veh_h`.
- Route validation: `status`, zero counts for `local_road_routes`,
  `opposite_direction_contamination`, `invalid_routes`, and
  `interchange_bypass_routes`; plus matching `network_artifact_id`,
  `od_artifact_id`, and `route_artifact_id`.
- Smoke and production reports: `status`, configured `duration_s`, complete
  non-negative `loaded`, `inserted`, `completed_trips`, `collisions`, and
  `teleports` metrics, and matching artifact IDs for their inputs. Smoke
  additionally requires `network_artifact_id` and `route_artifact_id`;
  production additionally requires `validation_artifact_id`.
- Validation report: `status`, `network_loaded: true`, a passing
  `smoke_validation.status`, and matching network, OD, route, and smoke
  artifact IDs.
- Traffic analysis: `status`, matching `simulation_end_s`,
  `production_artifact_id`, and `validation_artifact_id`.
- Scenario comparison: `production_artifact_id` and exactly one uniquely named
  result per configured non-baseline multiplier, each with matching
  `demand_multiplier`, `duration_seconds`, and passing status. When none are
  configured, it must contain `status: SKIPPED` and an empty `scenarios` array.
- Report status: `status: PASS`, matching `project_id`, and `artifact_ids`
  covering all required artifacts. The read-only registry at
  `outputs.runs/runs.db` must contain the required agent records and configured
  scenario records. The registry scenario names, demand multipliers, durations,
  and statuses must match the comparison artifact exactly; missing records are
  incomplete, while extra or mismatched records block completion. Required
  agent rows, their stored manifest JSON, and the corresponding on-disk manifest
  must agree on run, corridor, workflow, and execution identity; failed/blocked
  rows or identity drift block completion.

For v2 artifact-manifest `inputs`, each value is an upstream `artifact_id`
from the same manifest. The evaluator requires these dependencies:

| Output artifact | Required same-run inputs |
|---|---|
| `data_summary` | `corridor_definition_report` |
| `ramp_mapping_report` | `network`, `data_summary` |
| `od_summary` | `data_summary`, `ramp_mapping_report` |
| `route_summary`, `combined_route_file` | `network`, `od_summary` |
| `route_validation_report` | `network`, `od_summary`, `combined_route_file` |
| `smoke_simulation_report` | `network`, `combined_route_file` |
| `validation_report` | `network`, `od_summary`, `combined_route_file`, `smoke_simulation_report` |
| `production_simulation_report` | `network`, `combined_route_file`, `validation_report` |
| `traffic_analysis_summary` | `production_simulation_report`, `validation_report` |
| `scenario_comparison` | `production_simulation_report` |
| `report_status` | Every required pipeline artifact other than itself |

These are required generated-artifact links; separately accepted baseline
artifacts remain governed by their explicit acceptance decision. A missing
upstream artifact is incomplete evidence; a declared input ID that does not
match the selected run's upstream artifact blocks that gate.

The evaluator does not create runs, artifacts, output directories, registry
records, or acceptance decisions. It reports missing or unverifiable evidence
as incomplete or blocked.

## Threshold and acceptance policy

- Use the durations and corridor-specific metrics configured for the run;
  this contract does not invent universal thresholds for speed, delay,
  throughput, or other performance outcomes.
- Smoke and production collisions/teleports must be zero unless explicitly
  accepted for the appropriate simulation-baseline scope. Numeric tolerance
  fields are not acceptance decisions.
- The I-4 configuration records existing limitations of 196.4285 veh/h EB OD
  unallocated demand, 233.766 veh/h EB route shortfall, 440.559 veh/h WB route
  shortfall, and 125.8755 veh/h WB direct-destination shortfall. Preserve
  these values as visible conditions; do not redistribute or erase them.
  Their use as pass limits in a new execution still requires the applicable
  explicit acceptance reference.
- An accepted network decision does not accept a simulation, scenario, or
  whole workflow. Each acceptance scope remains separate as defined by the
  Run and Artifact contract.

## Current implementation boundary

`assess_corridor_readiness()` and the wizard's Project Setup profile continue
to report configuration/input-file readiness only. The separate Full pipeline
profile evaluates the gates above from a selected run's schema-v2 manifest; it
does not execute agents or simulations. Historical v1 manifests cannot prove
workflow/execution identity and therefore cannot satisfy full-pipeline gates.
`src/workflow_execution.py` now allocates isolated v2 execution roots and
provides a callback-based stage gate. `src/workflow_adapters.py` connects G1
and G2 to execution-scoped outputs; G3-G11 are not yet adapted.
