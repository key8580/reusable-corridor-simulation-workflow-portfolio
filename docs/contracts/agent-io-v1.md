# Agent I/O Contract v1

**Status:** Finalized for new agent executions
**Format:** JSON
**Schema version:** `1`

## Purpose and scope

This contract defines the manifest an agent emits and the references it uses
to consume and produce evidence. It connects a corridor configuration and
registered artifacts to a specific workflow execution.

Related contracts: [Corridor Configuration v1](corridor-configuration-v1.md)
and [Run and Artifact v2](run-artifact-v2.md).

The contract does not define each agent's domain algorithm or metric schema.
Those are defined by the agent and corridor profile. The manifest provides
common identity, I/O lineage, status, timing, warning, and error semantics.

## Required manifest fields

Every new agent manifest MUST contain:

| Field | Type | Meaning |
|---|---|---|
| `schema_version` | Integer | `1` |
| `workflow_id` | String | Workflow definition used |
| `execution_id` | String | One workflow execution attempt |
| `run_id` | String | Logical run key, matching the Run/Artifact manifest |
| `corridor_id` | String | Corridor identity |
| `agent` | String | Stable agent name |
| `status` | String | Agent lifecycle/result status |
| `started_at` | Timestamp or null | ISO 8601 timestamp with timezone |
| `completed_at` | Timestamp or null | Completion time; required for terminal statuses |
| `runtime_seconds` | Number or null | Elapsed runtime; required for terminal statuses |
| `inputs` | Array | Declared input references |
| `outputs` | Array | Produced artifact references |
| `warnings` | Array | Non-fatal, actionable warnings |
| `errors` | Array | Explicit errors; empty when none |

`started_at` is null while pending and is set when execution starts.
`completed_at` and `runtime_seconds` are required for terminal statuses and
must be null while pending or running. `scenario`, `direction`, `agent_version`,
`metrics`, and `accepted_shortfalls` are optional. `accepted_shortfalls` is a
metric map, not an acceptance decision.

Adding optional fields without changing established meanings is backward
compatible. Removing a field or changing its meaning requires a new
`schema_version`; readers MUST reject unsupported future versions explicitly.

## Input and output references

An input is one of:

- **Artifact input:** contains `kind: "artifact"`, `artifact_id`, artifact
  `name`, and `required`. Its identity, path, producer, and checksum resolve
  through the Run/Artifact manifest.
- **Baseline input:** contains `kind: "baseline_artifact"`, `artifact_id`,
  `source_run_id`, `required`, and an `acceptance_ref` identifying the
  applicable scope-specific decision.
- **Project input:** contains `kind: "project_input"`, a project-relative
  `path`, `required`, and a checksum when available.
- **External input:** contains `kind: "external_input"`, a path or URI,
  `required`, and provenance/checksum. External machine-specific paths must
  be identified explicitly; they are never served as run artifacts.
- **Legacy path:** used only during normalization when an old manifest has a
  path string but no artifact linkage. It MUST remain marked unlinked until a
  unique matching artifact is verified.

Each output contains `artifact_id` and `name`, and MUST resolve to exactly one
entry in the same execution's Run/Artifact manifest. The artifact entry owns
the path, checksum, media type, producer, and run scope; an agent must not
publish a second, conflicting copy of that metadata.

For example, a Validation Agent may consume the run's OD, route, and smoke
report artifact IDs and produce `validation_report`. It must not choose the
most recent artifact from another run if a declared input is missing.

## Lineage and execution rules

1. All agents in one workflow execution use the same `workflow_id`,
   `execution_id`, `run_id`, and `corridor_id`.
2. A generated artifact input must belong to that same execution unless it is
   explicitly declared as a baseline/external reference. Such a reference
   identifies its source run, artifact, and acceptance decision where
   applicable.
3. Every generated output is run-scoped and stored beneath `run_root`.
4. Required inputs are resolved by artifact identity, not by filename search.
   Missing or mismatched required inputs produce `BLOCKED` with an explicit
   error; there is no silent fallback to shared historical files.
5. Agent outputs are immutable evidence for that execution. A retry creates a
   new execution and new artifact IDs rather than overwriting accepted outputs.

## Status semantics

| Status | Meaning |
|---|---|
| `PENDING` | Manifest exists; execution has not started |
| `RUNNING` | Agent is executing |
| `PASS` | Agent completed and its checks passed |
| `CONDITIONAL_PASS` | Agent completed with explicit, recorded limitations |
| `FAIL` | Agent executed but failed its required operation or validation |
| `BLOCKED` | Agent could not execute because a prerequisite or required input was unavailable |

`CONDITIONAL_PASS` is not baseline acceptance. Only an explicit,
scope-specific acceptance record can mark a baseline accepted. Warnings do
not replace errors, and a failed or blocked operation must not return a
success-shaped manifest.

## Example

The IDs and digest in this example are illustrative.

```json
{
  "schema_version": 1,
  "workflow_id": "freeway-corridor-simulation",
  "execution_id": "exec-20261127-0001",
  "run_id": "20261127_v45_fresh_regression",
  "corridor_id": "i4",
  "agent": "Validation Agent",
  "status": "CONDITIONAL_PASS",
  "started_at": "2026-11-27T14:58:59.427Z",
  "completed_at": "2026-11-27T14:59:02.304Z",
  "runtime_seconds": 2.882,
  "inputs": [
    {
      "kind": "artifact",
      "artifact_id": "550e8400-e29b-41d4-a716-446655440001",
      "name": "route_summary",
      "required": true
    },
    {
      "kind": "project_input",
      "path": "configs/corridor.yaml",
      "required": true,
      "sha256": "0000000000000000000000000000000000000000000000000000000000000000"
    }
  ],
  "outputs": [
    {
      "artifact_id": "550e8400-e29b-41d4-a716-446655440002",
      "name": "validation_report"
    }
  ],
  "warnings": [
    "Configured network loaded and run-scoped OD, route, and smoke evidence validated."
  ],
  "accepted_shortfalls": {
    "EB_OD_unallocated_veh_h": 196.4285,
    "EB_route_veh_h": 233.766,
    "WB_route_veh_h": 440.559,
    "WB_destination_shortfall_veh_h": 125.8755
  },
  "errors": []
}
```

## Legacy manifest mapping

Current agent manifests use `run_id`, `corridor_id`, `agent`, `status`,
timestamps, `input_files`, `output_files`, `outputs`, `warnings`,
`accepted_shortfalls`, and `errors`; they generally have no schema version,
workflow ID, execution ID, or artifact IDs.

- Treat a missing `schema_version` as legacy, not as v1 proof.
- Map `input_files` to `inputs` as `legacy_path` references. Link an input to
  an artifact only when one unique manifest entry matches and passes the
  Run/Artifact path and identity checks.
- Map `output_files` to outputs using matching registered artifacts. The
  historical `outputs` field is an alias; if both lists exist and disagree,
  report a normalization conflict rather than choosing one silently.
- Preserve `accepted_shortfalls`, warnings, errors, scenario, and timing
  values without inferring baseline acceptance.
- Do not fabricate `workflow_id`, `execution_id`, checksums, or artifact IDs
  for historical records. A normalized read view marks such values
  unavailable or legacy-inferred; a newly written v1 manifest must provide
  the required identifiers.

The current `src/run_manifest.py` writer emits the legacy field set and does
not yet implement this contract. Migration is a separate implementation task;
the compatibility tests protect existing record behavior while that work is
planned.
