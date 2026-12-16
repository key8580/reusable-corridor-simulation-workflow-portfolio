# Corridor Configuration Contract v1

**Status:** Finalized for new workflow configurations
**Format:** YAML
**Schema version:** `1`

## Purpose and scope

This contract defines the portable inputs that describe a freeway corridor.
It separates corridor data from agent implementation: project identity,
boundaries, enabled travel directions, source files, simulation settings, and
output locations belong in configuration; routing and demand algorithms belong
in reusable agents.

The workflow demand convention is: calculate each GIS boundary feature from
its own AADT, K-factor, and D-factor; apply the configured D-factor split and
complement to mainline demand only; calculate each on-ramp, off-ramp, and ramp
boundary demand with the D-factor directly in both directions. Do not
redistribute residual demand among features. The direction assigned to the
D-factor share must be configured or validated for the corridor; an I-4
direction mapping must not silently become an I-75 mapping. Corridor-specific
overrides must be declared and validated. Calibration remains out of scope
unless separately approved.

Related contracts: [Run and Artifact v2](run-artifact-v2.md) and
[Agent I/O v1](agent-io-v1.md).

## Versioning and compatibility

New configurations MUST include the top-level integer `schema_version: 1`.
The existing `configs/corridor.yaml` predates versioning. A reader MAY accept
that unversioned form as a legacy input, but MUST identify it as unversioned in
the normalized view and MUST NOT rewrite the source file during a read.
Unknown corridor-specific properties belong under `extensions`; consumers
MUST preserve them when loading and saving a configuration.
Adding optional fields without changing existing meanings is backward
compatible. Removing a field or changing its meaning requires a new
`schema_version`; readers MUST reject unsupported future versions explicitly.

`src/corridor_config.py` normalizes an unversioned legacy file to
`schema_version: 1` in a copied in-memory mapping and records that it was
legacy. It does not modify the source file. Explicit schema versions other
than integer `1` are rejected, including unsupported future versions.
`load_corridor_config` retains its dictionary return type; callers that need
normalization provenance can use `load_corridor_config_document`.

The same module provides a readiness assessment with `READY`, `BLOCKED`, and
`INCOMPLETE` statuses, plus structured blockers and warnings. A workflow must
provide its required path-input keys before the report can return `READY`;
without those requirements the report is `INCOMPLETE`, not a false pass.
Relative required-input paths resolve from the project root and must exist as
files. The assessment is read-only and does not rewrite configuration.

## Top-level structure

| Field | Requirement | Meaning |
|---|---|---|
| `schema_version` | Required | Integer `1` for this contract |
| `project` | Required | Stable corridor identity: `id` and human-readable `name` |
| `network` | Required | Network type and optional network metadata |
| `boundaries` | Required | Named north, south, east, and west geographic boundaries |
| `directions` | Required | Direction-specific origins, destinations, and edge/roadway mappings |
| `inputs` | Required | Named source-data references; keys may vary by corridor |
| `simulation` | Required | Durations, step length, vehicle composition, and optional templates |
| `outputs` | Required | Output roots; run artifacts are isolated by the Run/Artifact contract |
| `agents` | Optional at load time; required by project setup | Project-relative workflow agent script paths |
| `baseline_acceptance` | Optional | Prior network acceptance status, source run ID, and acceptance record path |
| `od` | Optional | OD allocation settings |
| `analysis` | Optional | Analysis feature flags |
| `scenario` | Optional | Scenario multipliers and scenario-specific settings |
| `accepted_shortfalls` | Optional | Numeric, metric-keyed tolerances for validation |
| `extensions` | Optional | Namespaced corridor-specific policy or metadata |

`project.id` is the canonical `corridor_id` written to run and agent records.
It MUST be stable across runs of the same corridor. A changed network or a new
simulation baseline does not, by itself, create a new corridor ID.

## Boundaries and directions

`boundaries` MUST define `north`, `south`, `east`, and `west`. Each boundary
contains a boolean `active`; an active boundary also has a non-empty `name`.
Additional boundary metadata may be added without changing the four standard
keys.

Supported direction keys are `EB`, `WB`, `NB`, and `SB`. Missing direction
entries are disabled. An enabled direction MUST specify:

- `origin_boundary` and `destination_boundary`, each referencing a defined,
  active boundary;
- non-empty `origin_edges` and `destination_edges` arrays of SUMO edge IDs;
- non-empty `origin_roadways` and `destination_roadways` arrays;
- optional `corridor_order`, restricted to `ascending` or `descending`.

`source_demand_field` and other corridor-specific direction properties are
optional. Direction definitions MUST remain separate: an agent must not mix
opposite-direction origins, destinations, or route corridors merely because
they share a physical network file.

At least one direction MUST be enabled. Direction-specific constraints such as
which carriageway edges are valid belong to the corridor profile and its
validation evidence, not to an implicit global assumption.

## Inputs, paths, and simulation

`inputs` is a mapping of named source values. File references SHOULD be
project-relative and resolve from the project root. An absolute path MAY be
used for an external source, but it is machine-specific and MUST be recorded
as an external input with provenance and a content hash in the Agent I/O
record. Relative paths MUST NOT be resolved against the process working
directory.

The configuration loader validates the shape of the configuration; each agent
declares which named inputs it requires and verifies that those files exist
before execution. Missing required inputs block that agent rather than
triggering a search for a similarly named historical file.

The reusable workflow requires `inputs.boundary_demand` for G5 OD generation.
The Project Setup readiness profile verifies its presence alongside the other
required source files. `agents` may override workflow scripts using the keys
`corridor_definition`, `data_preparation`, `od_generation`, `route_generation`,
`simulation`, `validation`, `traffic_analysis`, `scenario_analysis`, and
`report`. Project setup requires all nine keys. Each configured path must be a
non-empty, project-relative path that stays within the project root and resolves
to an existing file in setup readiness. Corridors may share an agent
implementation when that implementation consumes the supplied corridor
configuration rather than relying on corridor-specific defaults.
Boundary-demand inputs must preserve each origin and destination GIS feature
as a separate demand row and use the workflow demand convention stated above.
The source AADT, K-factor, D-factor, direction mapping, and calculated veh/h
value must be traceable to the selected boundary feature.
When `baseline_acceptance` is configured, it must include `status`,
`run_id`, and a project-relative `acceptance_record` path under `outputs.runs`.
G3 verifies the prior record's corridor identity, accepted network path, and
network hash before recording the baseline in the new execution.
G4 accepts ramp mappings as CSV or as a JSON document containing a `ramps`
array and the validated network path. JSON mappings are preserved as source
evidence and normalized to the CSV format consumed by OD generation; every
edge in a multi-edge ramp path is checked against the execution network.
Normalized mapping rows use the matching inventory movement's `demand_veh_h`
or `demand_veh_per_hour` value, and use the first on-ramp or last off-ramp
path edge as the OD-zone edge.

`simulation` MUST include:

- `smoke_duration` and `production_duration`, in seconds;
- `step_length`, in seconds;
- `truck_share`, as a ratio from `0` through `1`.

An optional SUMO executable or simulation-template reference may be supplied.
`od.allocation_method`, when present, MUST be `event_sweep` or
`capped_proportional_downstream` in v1.
`scenario.multipliers` contains positive demand multipliers. Durations and
units MUST be explicit in field names or documented metadata.

`outputs` identifies output roots. For workflow executions, the Run/Artifact
contract's `run_root` is the authoritative location for generated artifacts;
legacy/manual output destinations must not be used as an implicit fallback.

`accepted_shortfalls` records configured validation tolerances; its presence
does not mean a user accepted a baseline. Acceptance is a separate,
scope-specific decision recorded under the Run/Artifact contract. Values are
numeric, and metric keys or associated metadata must make their units clear.

## Minimal direction example

This fragment illustrates the required shape; a runnable configuration also
needs the remaining top-level sections and simulation fields.

```yaml
schema_version: 1
project:
  id: i75
  name: I-75 Northbound/Southbound
network:
  type: freeway
boundaries:
  north: {name: "Northern limit", active: true}
  south: {name: "Southern limit", active: true}
  east: {name: "", active: false}
  west: {name: "", active: false}
directions:
  NB:
    enabled: true
    origin_boundary: south
    destination_boundary: north
    origin_edges: ["sumo-origin-edge"]
    destination_edges: ["sumo-destination-edge"]
    origin_roadways: ["roadway-origin"]
    destination_roadways: ["roadway-destination"]
    corridor_order: ascending
  SB:
    enabled: false
inputs: {}
simulation:
  smoke_duration: 600
  production_duration: 3600
  step_length: 1
  truck_share: 0.1
outputs:
  runs: runs
```

## Migration notes

The existing I-4 YAML has no `schema_version`, uses `project.id` as its
corridor identity, and stores corridor-specific paths under `inputs` and
`outputs`. It maps to v1 without changing its ID or field values; the
normalizer adds the version only to the in-memory representation.
I-4's accepted shortfalls and I-75's NB/SB direction mappings remain
corridor-specific data. They are not defaults for other corridors.
