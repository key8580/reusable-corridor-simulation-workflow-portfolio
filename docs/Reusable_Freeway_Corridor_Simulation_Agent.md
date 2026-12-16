# Reusable Freeway Corridor Simulation Agent

## Architecture Flowchart

```mermaid
flowchart TD
    A[Project Configuration] --> B[Project Setup and Validation]

    B --> C[Corridor Definition Agent]
    C --> D[Data Agent]
    D --> E[Network Agent]
    E --> F[Ramp Mapping Agent]
    F --> G[OD Agent]

    G --> H{OD and Ramp Validation}
    H -->|Pass| I[Route Agent]
    H -->|Accepted baseline shortfalls| I
    H -->|Missing mapping or invalid conservation| J[Stop and Correct Inputs]

    I --> K{Route Validation}
    K -->|Pass| L[Simulation Agent]
    K -->|Accepted route shortfalls| L
    K -->|Invalid route or opposite-direction traffic| J

    L --> M[600-Second Smoke Simulation]
    M --> N{Smoke Test}
    N -->|No collision or route violation| O[3600-Second Baseline Simulation]
    N -->|Failure| J

    O --> P[Traffic Analysis Agent]
    P --> Q[Baseline Performance Report]

    Q --> R{Run Scenarios}
    R -->|Yes| S[Scenario Agent]
    S --> T[Scale Demand or Change Capacity]
    T --> U[Scenario Route Generation]
    U --> V[Scenario SUMO Run]
    V --> W[Scenario Comparison]
    R -->|No| X[Report Agent]
    W --> X

    X --> Y[Technical Report]
    Y --> Z[Local Artifacts and Reproducible Manifest]
    Z --> AH[SQLite Run Registry]

    AA[Future Observed Data] --> AB[Calibration Agent]
    AB --> AC[GEH and Flow Error]
    AC --> AD[Calibrated Revalidation]
    AD --> P

    Z --> AE{Publish}
    AE -->|Authorized| AF[Git Commit and Push]
    AE -->|Not authorized| AG[Keep Local]
```

## Canonical Agent Sequence

| Gate | Agent / stage | Primary output |
|---|---|---|
| G0 | Project Setup and environment | Validated configuration and required inputs |
| G1 | Corridor Definition | Corridor endpoints and directional boundaries |
| G2 | Data preparation | AADT, truck, ramp, and directional demand tables |
| G3 | Network baseline | Accepted SUMO network and baseline evidence |
| G4 | Ramp Mapping | Reviewed GIS-to-SUMO on-ramp and off-ramp mapping |
| G5 | OD demand | Directional zones, matrices, pairs, and conservation reports |
| G6 | Route generation | Direction-constrained passenger/truck routes and validation |
| G7 | Smoke simulation | Short-run SUMO outputs |
| G8 | Smoke validation / production authorization | Validation evidence and exact-artifact approval when required |
| G9 | Production simulation | Full-duration SUMO outputs |
| G10 | Traffic analysis and scenarios | Performance, flow balance, and scenario comparisons |
| G11 | Report and run registry | Technical report and indexed, execution-scoped evidence |

Calibration is intentionally outside the current release scope. It is not a
workflow gate or a project-completion requirement.

## Reusable Input Contract

```yaml
project:
  name: "I-4 AI Simulation Assistant"
  corridor:
    west_boundary: "I-275"
    east_boundary: "Florida Turnpike"
    directions: ["EB", "WB"]

inputs:
  gis_aadt: "GIS data/aadt/aadt.shp"
  gis_truck: "GIS data/truck_volume/truck_volume.shp"
  corridor_sequence: "experiments/i4_corridor/data_agent_v2/connected_i4_corridor_sequence.geojson"
  source_network: "network_sources/source.net.xml"
  mapping: "experiments/i4_corridor/od_agent_v1/ramp_zone_mapping_derived.csv"

simulation:
  smoke_seconds: 600
  production_seconds: 3600
  step_length_seconds: 1
  truck_share: 0.09784312773606943

scenarios:
  demand_multipliers: [1.10, 1.20]
```

## Agent Output Contract

Every agent should produce:

```json
{
  "run_id": "run identifier",
  "corridor_id": "corridor identifier",
  "agent": "Agent name",
  "status": "PASS",
  "started_at": "ISO-8601 timestamp",
  "completed_at": "ISO-8601 timestamp or null",
  "runtime_seconds": 0.0,
  "input_files": [],
  "output_files": [],
  "outputs": [],
  "warnings": [],
  "accepted_shortfalls": {},
  "errors": []
}
```

`runtime_seconds` must be a number or `null`. Use `PASS`, `CONDITIONAL_PASS`,
`FAIL`, or `BLOCKED` consistently for completed manifest status.

The SQLite Run Registry indexes these manifests and the Scenario Agent's
`scenario_comparison.json`; scenario metadata is available only after indexing.

## Validation Gates

The staged readiness criteria and evidence semantics are defined in
[Simulation Readiness Gates v2](contracts/simulation-readiness-v2.md).
Proceed to production only after the same-run smoke validation gate authorizes
it.

The reusable workflow must stop on:

- Missing or duplicated boundary edges
- GIS ramp IDs without valid SUMO mappings
- Missing SUMO edge IDs
- Local-road routes
- Opposite-direction boundary contamination
- Ramp-link edges used to pass an interchange
- Negative or invalid demand values
- Network or route loading failure
- Scenario output overwriting baseline files

Accepted baseline shortfalls should be stored in a project baseline manifest rather than silently redistributed or removed.

## Local Dashboard and First-Class Lineage

The local browser dashboard is the user-facing workflow interface. It supports
corridor configuration and readiness checks, starting G1-G6, launching
subsequent stages through the existing gated runner, reviewing exact-artifact
acceptances, and inspecting saved run results. The dashboard does not replace
stage agents or bypass readiness decisions.

Execution lineage is a primary dashboard view. It must keep retries separate
and expose `workflow_id`, `run_id`, `execution_id`, `corridor_id`, stage
manifests, artifact IDs and checksums, artifact input links, and acceptance
decisions tied to their exact subject artifact. Missing legacy identity or
checksum information is shown as unavailable/unverified rather than inferred.
The dashboard is local-only; publication remains a separate, explicitly
authorized action.

## Reproducibility Rules

- Use one canonical implementation for each agent.
- Store mapping and boundary files outside agent code.
- Preserve one accepted network baseline.
- Never overwrite baseline outputs with scenario outputs.
- Regenerate all OD, route, simulation, and report artifacts from the same accepted network.
- Keep smoke validation separate from production simulation.
- Treat AADT/DDHV as demand inputs, not calibration observations; field
  calibration is out of scope for this project.
- Store intermediate and historical files in versioned folders.
- Do not commit or push until explicit publication confirmation is given.

## Minimum End-to-End Execution

```text
Setup
  -> Corridor
  -> Data
  -> Network
  -> Ramp Mapping
  -> OD
  -> Route
  -> Smoke Simulation
  -> Validation
  -> Production Simulation
  -> Traffic Analysis
  -> Scenarios
  -> Report
```
