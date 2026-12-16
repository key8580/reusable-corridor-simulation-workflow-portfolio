# Run and Artifact Contract v2

**Status:** Finalized for new workflow executions
**Format:** JSON
**Schema version:** `2`

## Purpose and scope

This contract identifies a workflow execution independently from its physical
directory and defines the artifacts it produces. It establishes a stable
lineage boundary for the dashboard, registry, and downstream agents.

Related contracts: [Corridor Configuration v1](corridor-configuration-v1.md)
and [Agent I/O v1](agent-io-v1.md).

The API and artifact helper read artifact-manifest schema v1 and v2. Legacy v1
manifests are normalized into an in-memory read model; their source files are
not rewritten. The legacy `register_run_artifacts` helper still writes v1.
New controlled executions use `src/workflow_execution.py` to initialize and
update v2 manifests; this does not migrate historical manifests.
Backward-compatible additions retain the current schema version; a breaking
field or semantic change requires the next integer version. A reader must
reject an unsupported future version instead of interpreting it as v2.

## Identity model

| Identifier | Meaning |
|---|---|
| `workflow_id` | Stable identifier for the workflow definition |
| `execution_id` | Unique identifier for one attempt to execute that workflow |
| `run_id` | Caller-visible logical run key shared by its agent records |
| `corridor_id` | Stable corridor identity from `project.id` |
| `run_root` | Physical run directory, relative to the project root |
| `artifact_id` | Immutable identifier for one artifact within project history |

`run_id` MUST NOT be derived from `run_root` or replaced with a directory name.
This distinction is required for historical records such as the mapped I-75
run, whose logical ID is `i75_nb_mapped_20261127_1648` while its physical root
is `runs/20261127_i75_nb_mapped_1648`.
`run_root` MUST resolve beneath the configured run-output root and MUST NOT
contain a parent-directory traversal. `run_id` is an identifier, not a path;
it must not contain path separators, `.` or `..`.

All manifests in one workflow execution MUST agree on `workflow_id`,
`execution_id`, `run_id`, and `corridor_id`. A retry is a new
`execution_id`; the caller may retain or change the human-readable `run_id`,
but the relationship MUST be explicit.

## Artifact manifest

The v2 `artifacts.json` root MUST contain:

| Field | Requirement |
|---|---|
| `schema_version` | Integer `2` |
| `workflow_id` | Non-empty string |
| `execution_id` | Unique non-empty string |
| `run_id` | Non-empty logical run key |
| `corridor_id` | Non-empty corridor key |
| `run_root` | Project-relative path to the physical run directory |
| `artifacts` | Mapping of stable artifact names to artifact records |

Each artifact record MUST contain `artifact_id`, `path`, `producer`,
`media_type`, `sha256`, and `scope`. For generated run artifacts, `scope` is
`run`; `path` is relative to `run_root`, uses forward slashes, and resolves
inside that directory. The SHA-256 value is the digest of the stored bytes.
Optional `created_at` and `inputs` fields record creation time and upstream
artifact IDs.

An artifact name is a convenient lookup key, not its identity. Replacing an
artifact creates a new `artifact_id` and execution record. An accepted
baseline may advance only through a new explicit decision; prior decisions
and their evidence remain immutable and linked.

The IDs and digest in this example are illustrative.

```json
{
  "schema_version": 2,
  "workflow_id": "freeway-corridor-simulation",
  "execution_id": "exec-20261127-0001",
  "run_id": "i75_nb_mapped_20261127_1648",
  "corridor_id": "i75",
  "run_root": "runs/20261127_i75_nb_mapped_1648",
  "artifacts": {
    "baseline_acceptance": {
      "artifact_id": "550e8400-e29b-41d4-a716-446655440000",
      "path": "acceptance.json",
      "producer": "Baseline Acceptance",
      "media_type": "application/json",
      "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
      "scope": "run"
    }
  }
}
```

The example's logical `run_id` intentionally differs from the directory
segment in `run_root`.

## Controlled execution

`create_execution(project_root, config, run_id)` allocates a unique
`execution_id` and a physical run directory directly under `outputs.runs`.
Retries may retain the same logical `run_id`, but receive separate roots and
artifact manifests. The new execution is registered immediately so readiness
can resolve its physical root.

`run_gated_stage(execution, gate_id, agent, operation)` evaluates the readiness
report before invoking `operation(stage_output_root)`, a new directory scoped
to that gate. Every gate before the requested stage must be `PASS`; otherwise
the stage is recorded as `BLOCKED` and its operation is not called. A
`CONDITIONAL_PASS` is allowed only when it has no blockers or missing evidence,
which means the evaluator matched the required acceptance decision. After the
operation, output artifacts are registered with immutable IDs, SHA-256 digests,
and same-execution input links. The resulting gate is evaluated again, and a
non-passing gate raises an explicit error so callers cannot continue downstream.

Stage adapters must write outputs beneath the provided stage output root and
return an `ArtifactOutput` for each output required by the readiness contract.
They declare consumed project, external, and baseline inputs through
`input_references`; generated artifact dependencies are named in each
`ArtifactOutput.inputs`.
The runner rejects outputs outside that root and duplicate artifact names or
paths. It validates artifacts after an adapter runs; adapters must not write
to or overwrite shared accepted outputs as a side effect. In
`src/workflow_adapters.py`, G1 corridor definition, G2 data preparation,
G3 accepted-network baseline, G4 ramp-mapping validation, and G5 OD generation
are adapted. G6 route generation and G7 smoke simulation are also adapted.
G8 validation, G9 production simulation, and G10 traffic analysis/scenarios are
adapted. G11 report generation and execution-scoped run-registry indexing are
also adapted.

The G1-G6 entry point is:

```powershell
python src\workflow_runner.py --run-id i4-smoke-20261128
```

It creates and prints a new execution identity, runs G1-G6, and then prints
the smoke-readiness report. After G6 acceptance, G7 can run against the same
execution with:

```powershell
python src\workflow_runner.py --run-id i4-smoke-20261128 --execution-id <execution-id> --run-g7-smoke
```

G7 snapshots neither shared network nor route outputs: it reads the registered
G3 network and G6 combined route artifact directly, writes the generated SUMO
configuration and simulation outputs under that execution's G7 stage, and
records their exact artifact IDs in `smoke_simulation_report`. The G7 gate
requires the configured duration and complete required metrics, with zero
collisions and teleports by default.

After G7, G8 validation can run against the same execution:

```powershell
python src\workflow_runner.py --run-id i4-smoke-20261128 --execution-id <execution-id> --run-g8-validation
```

G8 consumes the registered G3 network, G5 OD summary, G6 route summary and
combined routes, and G7 smoke report. It stores `validation_report` and its
lineage under that execution's G8 stage. A conditional validation result
requires explicit approval of that exact report before G9 production is
authorized; see [Simulation Readiness Gates v2](simulation-readiness-v2.md).
Record that decision and reopen the same execution with:

```powershell
python src\workflow_runner.py --run-id i4-smoke-20261128 --execution-id <execution-id> --resume-g8-acceptance --accepted-artifact-id <validation-report-id> --accepted-sha256 <validation-report-sha256> --accepted-by user --acceptance-notes "Reviewed and accepted this exact G8 report."
```

This records acceptance only; it does not start G9.

After G8 acceptance, run the configured production simulation on that same
execution with:

```powershell
python src\workflow_runner.py --run-id i4-smoke-20261128 --execution-id <execution-id> --run-g9-production
```

G9 requires accepted G8 readiness, consumes that execution's network, combined
routes, and validation report, and writes the production report, SUMO
configuration, and statistics beneath its G9 stage.

After G9, traffic analysis and configured scenarios can run on the same
execution with:

```powershell
python src\workflow_runner.py --run-id i4-smoke-20261128 --execution-id <execution-id> --run-g10-analysis
```

G10 snapshots the selected execution's network, ramp mapping, OD pairs,
corridor sequence, and G6 directional-route constraints into an execution
configuration. Both agents' outputs and scenario runs remain beneath that
execution's G10 stage. Scenario demand multipliers greater than 1.0 use the
configured production duration; scenario routes must use the exact G6
directional constraints. G10 records G8/G9 lineage in its traffic and scenario
reports.

Conditional traffic limitations and scenario results require separate
scope-specific approval, each bound to the exact report ID and SHA-256. Resume
the same execution with the arguments for the scopes the G10 readiness report
identifies:

```powershell
python src\workflow_runner.py --run-id i4-smoke-20261128 --execution-id <execution-id> --resume-g10-acceptance --accepted-traffic-artifact-id <traffic-summary-id> --accepted-traffic-sha256 <traffic-summary-sha256> --accepted-scenario-artifact-id <scenario-comparison-id> --accepted-scenario-sha256 <scenario-comparison-sha256> --accepted-by user --acceptance-notes "Reviewed these exact G10 results."
```

Omit the traffic or scenario argument pair when readiness does not request that
scope's acceptance. This records acceptance only; it does not start G11.

After G10 readiness passes with any required acceptance, generate the report
and register the execution's report and scenario evidence with:

```powershell
python src\workflow_runner.py --run-id i4-smoke-20261128 --execution-id <execution-id> --run-g11-report
```

G11 writes the technical report and `report_status` beneath that execution's
G11 stage. The report records the selected execution, G8/G9/G10 artifact
lineage, reported limitations, scenario warnings, the G3 baseline decision,
and G5/G6/G8/G10 acceptance references. After the stage is finalized, the
report and status summary include the finalized G11 stage record and complete
registry summary. G11 registers the Report Agent manifest and configured
scenario comparison rows under the exact `run_id` and `execution_id`, then
verifies the indexed manifests and scenario values before the workflow can
complete. Publication remains local; G11 does not push or publish project
outputs.

G3 copies the configured accepted network into the
execution and verifies that SUMO can load it; it does not regenerate the
network. The G3 report records the copied network checksum, configured
directional boundary-edge checks, and any non-blocking SUMO load warnings. G4
snapshots the configured ramp inventory and mapping, checks them against the
execution's network, and emits an automated report plus a deterministic
reconciliation. Reviewable gaps and extra mappings produce
`CONDITIONAL_PASS` only when `inputs.ramp_mapping_review` supplies a valid
manual review tied to the exact input hashes and finding signature, and the
execution records an explicit `workflow_baseline` acceptance. Missing network
edges remain hard blockers. See
[Simulation Readiness Gates v2](simulation-readiness-v2.md) for the G4 evidence
contract. An invalid, stale, rejected, or missing review/acceptance blocks
progression. G5 runs the OD Agent using the execution's network and mapping
snapshots, records its generated configuration and directional OD outputs, and
keeps the agent's output isolated beneath the G5 stage. A configured
`accepted_shortfalls` limits apply to both unallocated origin demand and
unserved destination demand. A within-limit shortfall can qualify as
conditional, but the limit does not constitute user acceptance; a matching
explicit workflow-baseline decision is still required. G6 invokes the Route Agent with
`directed_breadth_first`, the execution's network and mapping snapshots, and
the G5 directional OD-pair artifacts. The adapter registers a
`route_direction_constraints` artifact containing per-direction allowed edges
and mainline edges; the Route Agent must use this snapshot and identify it in
its summary. G6 verifies and combines the directional route XML, and reports
the corridor-sequence, network, and mapping artifact identities used to derive
direction-specific mainline edges; configured corridor order and buffer govern
the geometric classification, while boundary and mapped-ramp edges remain
direction-specific access edges.
The route agent reports unroutable demand separately from route-constraint
violations. A route shortfall within the configured tolerance remains
conditional until its exact route summary receives explicit workflow-baseline
acceptance. An `INCOMPLETE` smoke-readiness report is expected until G7
produces the remaining smoke prerequisites.

## Acceptance is scope-specific

An acceptance record is an artifact with a separate decision for each scope.
It MUST NOT use one top-level `accepted` value to imply that the network,
simulation, scenarios, and entire workflow were all accepted.

Each decision identifies a `scope`, `status`, the accepted subject or evidence,
and (when applicable) `accepted_by` and `accepted_at`. Standard scopes are
`network_baseline`, `simulation_baseline`, `scenario_result`, and
`workflow_baseline`. Standard statuses are `accepted`, `rejected`, `pending`,
and `not_replaced`. `not_replaced` MUST identify the prior accepted record.
An `accepted` decision that supersedes a prior decision in the same scope
MUST identify that prior decision or its immutable evidence hash. Decisions in
one scope do not implicitly replace decisions in another scope.

An interactive G5 OD approval is registered as the separate
`workflow_baseline_acceptance_g5` artifact, with the exact `od_summary`
artifact ID and SHA-256 as its subject and input. This preserves the immutable
G3 `baseline_acceptance` evidence. The workflow controller may resume from
G5 only after readiness verifies that acceptance; the resume event and
acceptance artifact ID are retained in the controller manifest.

An interactive G6 route approval is registered separately as
`workflow_baseline_acceptance_g6`, bound to the exact `route_summary` artifact
ID and SHA-256. `workflow_runner.py --resume-g6-acceptance` verifies and records
that decision before reopening the controller after G6. G5 approval does not
transfer to route evidence.

Subsequent evidence is recorded separately from an acceptance decision. A
later scenario safety event MUST be retained as follow-up evidence and MUST
NOT silently rewrite the earlier production baseline decision. Likewise,
`accepted_shortfalls` in a validation report describe tolerated metrics; they
are not user acceptance.

Compatibility mapping for observed records:

- An explicit legacy `acceptance_scope: "network baseline only"` maps to a
  `network_baseline` decision. A legacy
  `simulation_acceptance.status: "not_replaced"` remains separate and retains
  its `previous_acceptance_run`.
- A legacy acceptance with `baseline_network` and
  `accepted_simulation_metrics` retains both evidence groups. A
  `post_acceptance_scenario_recheck` becomes follow-up evidence; its
  `production_baseline_changed: false` is preserved.
- If an old acceptance record has no explicit scope, the normalizer marks
  inferred scope as legacy-derived and preserves the original payload. It
  MUST NOT manufacture an explicit user decision not present in the record.

The following is a normalized acceptance-payload example for the accepted
I-75 network-only update. The scenario follow-up is evidence, not a replacement
of the production-simulation baseline:

```json
{
  "acceptance_version": 1,
  "run_id": "i75_nb_mapped_20261127_1648",
  "corridor_id": "i75",
  "decisions": [
    {
      "scope": "network_baseline",
      "status": "accepted",
      "accepted_by": "user",
      "accepted_at": "2026-11-27T17:17:52.823-05:00",
      "subject": {
        "sha256": "D9FBE762FA95E081600C5F16559E89C56D18ADA41DDE937B425839F2EBFB852A"
      },
      "supersedes": {
        "sha256": "3819734F7675AED5B3D8F1A6782D7403098FDB5E6CCE65BF764F53C830216D1C"
      }
    },
    {
      "scope": "simulation_baseline",
      "status": "not_replaced",
      "previous_acceptance_run": "20261127_i75_od_route_portability"
    }
  ],
  "follow_up_evidence": [
    {
      "scope": "scenario_result",
      "status": "SAFETY_EVENT_DETECTED",
      "reference": "paired_seed_scenario_comparison",
      "changes_accepted_baseline": false
    }
  ]
}
```

## Path containment and registry visibility

Every artifact path MUST resolve beneath its declared `run_root`. An
out-of-root or missing path is an explicit validation error; consumers MUST
NOT repair it by searching other run folders. External source files are
inputs, not run artifacts, and are described by Agent I/O.

Artifacts are visible through the read API only after the run has been
indexed in the SQLite registry. A run directory or manifest present on disk
does not by itself make a run API-visible. Indexing remains a separate
operation; the read service stays read-only.

Registry records are keyed by `run_id`, `execution_id`, and agent. Multiple
attempts may therefore share one logical `run_id` without replacing one
another. Read API requests for a logical run with multiple attempts MUST specify
`execution_id`; an omitted or unknown selection is rejected rather than
choosing the latest attempt. Run summaries expose each execution separately.

The registry writer migrates the former `(run_id, agent)` uniqueness key while
preserving existing rows. To migrate and reindex an existing database, run
`python src\registry_cli.py --index --database runs\runs.db --runs runs` from
the project root. Legacy records without execution identity remain explicitly
unidentified and cannot satisfy v2 lineage checks.

## Legacy v1 mapping

Historical artifact manifests use `schema_version: 1`, have no `run_root` or
`artifact_id`, and may omit per-entry `run_id` and `scope`. They also include
both flat and nested `records/` layouts.

1. Keep the legacy `run_id` as the logical ID.
2. Resolve `run_root` from the indexed manifest paths. All manifests for one
   logical run must identify one physical directory under the project `runs`
   root; ambiguity blocks normalization.
3. For an unscoped v1 entry, infer `scope: run` only after resolving and
   confirming that its path is inside the mapped `run_root`. Preserve that
   the scope was inferred.
4. Preserve explicit v1 `run_id` and `scope` values; reject mismatches.
5. Assign an `artifact_id` only when writing a new normalized v2 record. Do
   not pretend a legacy file already had one or mutate the historical file.

The four tested compatibility shapes are recorded in
[`contract_compatibility_cases.json`](../../tests/fixtures/contract_compatibility_cases.json)
and exercised by the API compatibility tests.

## Normalized read view

The readers expose a typed, in-memory normalized view of either supported
manifest version. It is not a serialized schema version and must not be written
back as if it were a v2 manifest.

- `run_id` remains the logical run identifier. For v1, the API derives the
  physical `run_root` from indexed agent-manifest paths; ambiguous roots block
  the read. A v2 `run_root` must resolve to that same indexed directory.
- For v1, `workflow_id` and `execution_id` remain unavailable. `corridor_id`
  comes from the registry only when indexed manifests agree. The normalizer
  does not fabricate IDs.
- For v2, the API requires indexed agent manifests marked Agent I/O v1 and
  verifies that their `workflow_id`, `execution_id`, `run_id`, and
  `corridor_id` match the artifact manifest. Missing identity data blocks the
  read; this identity check does not claim full Agent I/O normalization.
- Artifact paths resolve from the project root for v1 and from `run_root` for
  v2. Both must remain within the resolved physical run directory.
- Missing v1 metadata remains unavailable. An omitted v1 `scope` is marked as
  inferred only after its path passes containment validation.
- A selected v2 artifact's SHA-256 is checked against its stored bytes before
  the API serves it.

The API returns the artifact payload as before; normalization validates its
manifest and lineage without changing historical payloads or registry data.
