# v4.0 Generic Corridor Configuration Layer

## Milestone

Version 4.0 begins the conversion of the I-4 prototype into a reusable freeway corridor simulation framework.

The critical design separates:

- Geographic boundaries: north, south, east, and west
- Operational directions: NB, SB, EB, and WB
- Corridor-specific values: names, edges, GIS paths, ramp mappings, and demand settings
- Agent logic: reusable and configuration-driven

## Versioned Workflow Contracts

The finalized target contracts for new reusable workflows are:

- [Corridor Configuration v1](contracts/corridor-configuration-v1.md)
- [Run and Artifact v2](contracts/run-artifact-v2.md)
- [Agent I/O v1](contracts/agent-io-v1.md)

The staged workflow criteria are defined separately in
[Simulation Readiness Gates v2](contracts/simulation-readiness-v2.md);
the read-only evaluator and execution runner implement them. The corridor
setup wizard's `READY` status remains specific to the setup profile.

These contracts define the versioned target format. Unversioned corridor YAML
is normalized to v1 in memory without rewriting its source. Artifact readers
support v1 and v2, while artifact registration and agent-manifest writing
remain legacy/v1 work. Historical files are not rewritten during reads.

The shared configuration loader reports legacy provenance through
`load_corridor_config_document`; `assess_corridor_readiness` returns structured
blockers and warnings. Readiness is `INCOMPLETE` until the selected workflow
provides its required path-input keys, and `READY` only when those files and
the configuration checks pass.

## Local Browser Dashboard

The local dashboard serves the corridor setup wizard, run registry, execution
lineage, and gated workflow controls in one browser interface:

```powershell
.\.venv\Scripts\python.exe src\corridor_setup_wizard.py
```

Open `http://127.0.0.1:8001`. The setup view can load existing YAML, edit
corridor identity, boundaries, directions, inputs, and simulation settings,
and preview the normalized v1 document. Saving requires a new `.yaml` filename
and never overwrites an existing file; drafts are written only under `configs/`.
Unsupported schema versions are rejected when loading or saving.

The Run workflow view starts G1-G6 only when Project Setup readiness is
`READY`, then lets the user launch G7-G11 separately. It reads readiness from
the saved execution configuration and delegates all gate and exact-artifact
acceptance checks to the existing workflow runner. The Run lineage view is a
first-class screen for run/execution identity, stage history, artifact IDs,
checksums, dependency links, and acceptance decisions. Legacy or unverified
evidence is identified rather than inferred. Dashboard state and configuration
snapshots are stored locally under `runs/.dashboard/`; the service binds to
localhost.

The `project_setup` readiness profile checks the prepared inputs used by
`src/project_setup_agent.py`. For a new corridor, run G0 first from the raw GIS
and source network; its prepared YAML supplies those derived paths. A `READY`
result certifies only this setup profile, not downstream-agent or end-to-end
simulation readiness. Incomplete drafts may still be saved, with blockers
shown in the report.

The full pipeline gates are defined in
[Simulation Readiness Gates v2](contracts/simulation-readiness-v2.md). A
Project Setup `READY` status still certifies only that setup profile; the
dashboard uses the full-pipeline evaluator and run-scoped evidence for later
stages.

### Starting a new corridor

Copy `configs/corridor.template.yaml` to a new corridor-specific YAML file.
Configure its corridor identity, enabled directions, active boundaries,
direction-specific boundary roadway IDs and SUMO edges,
`inputs.sequence_roadways` for one connected mainline carriageway, and
raw-source paths. G0 orders and orients selected features from their geometry
and the first enabled direction's origin. Keep paths project-relative.
The new-corridor raw source package is:

- FDOT AADT and truck-volume GIS
- FDOT ramp-function GIS and interchange GIS
- Raw SUMO/OSM source network

Set `network.freeway_name` to the freeway label present in the GIS descriptions.
Run G0 to generate the connected corridor sequence, candidate SUMO network,
boundary demand, ramp inventory/mapping candidates, and interchange inventory.
G0 writes these under a run-scoped `runs/<run-id>/G0/candidates/` directory.
Review the candidates, resolve ambiguous ramp movements, and manually map
ramps; review the network in NetEdit. Explicitly record G0 acceptance with the
preparation command, then load its accepted YAML in the dashboard. The
dashboard's Project Setup `READY` status is not a substitute for G0 acceptance.

Set `simulation.sumo_executable: sumo` and make sure SUMO's `bin` directory is
on `PATH`; absolute paths are supported but machine-specific. Set shortfall
limits only for corridor-approved tolerances. Run setup readiness first, then
the G1–G11 workflow; review and approve each exact-artifact gate separately.
G1 verifies the G0 checksum-bound review, G3 verifies network acceptance, and
G4 still requires its own mapping audit and exact-artifact acceptance.

## I-4 Configuration

The I-4 configuration instance is stored at:

```text
configs/corridor.yaml
```

It enables only EB and WB for the I-4 east-west corridor:

```yaml
directions:
  EB:
    enabled: true
  WB:
    enabled: true
  NB:
    enabled: false
  SB:
    enabled: false
```

The I-4 configuration points `source_network` to the bundled
`network_sources/osm.net.xml.gz`. Its decompressed content was verified
byte-for-byte against the original `osm.net.xml` used to generate v45. The
Network Agent reads the compressed source directly. The configured v45 network
remains the current accepted baseline. `experiments/i4_corridor/network_v1/`
is the previous baseline, not an equivalent substitute: regenerating from it
produced a different candidate that requires separate NetEdit review and
acceptance.

OD and Route Agents now consume the configured enabled-direction set and
boundary edge lists, rather than assuming EB/WB. Each direction may specify
`corridor_order` (`ascending` or `descending`) to define how corridor station
positions progress with travel. The OD configuration also selects an
allocation method: `event_sweep` preserves the accepted I-4 allocation, while
`capped_proportional_downstream` supports capped downstream allocation and
requires finite `along_corridor_m` positions on the ramp mapping input. G4
copies these positions from the matching ramp inventory rows so OD pairing
does not silently treat every internal ramp as station zero.
Boundary demand may be provided through `inputs.boundary_demand` as either
the established JSON structure or a CSV with `sumo_edge_id` and
`demand_veh_per_hour` columns.
Simulation templates can be selected with `simulation.config_template` or
mode-specific `simulation.smoke_config_template` and
`simulation.production_config_template`; when omitted, the Simulation Agent
keeps using the current output-directory template defaults.

The OD and Route Agents have now been run on I-75 with its mapped ramp-edge
sequences and corridor-filtered mainline. The full configuration-driven I-75
pipeline run and its conditional safety results are recorded below.

## Four-Boundary Schema

```yaml
boundaries:
  north:
    name: ""
    active: false
  south:
    name: ""
    active: false
  east:
    name: ""
    active: false
  west:
    name: ""
    active: false
```

Each enabled direction references one origin boundary and one destination boundary:

```yaml
directions:
  EB:
    enabled: true
    origin_boundary: west
    destination_boundary: east
    origin_edges: []
    destination_edges: []
```

## Reusable Configuration Fields

The configuration includes:

- Project and network identity
- Four geographic boundaries
- Enabled operational directions
- Origin/destination SUMO edges
- AADT, truck, corridor, and ramp inputs
- Corridor-network and mapping paths
- Simulation durations and step length
- Passenger/truck split
- Detector switches; the calibration flag is retained for compatibility but
  remains disabled and out of scope
- Demand scenario multipliers
- Accepted baseline shortfalls
- Configured output roots for templates and legacy/manual modes; config-mode
  run artifacts are isolated beneath `outputs.runs/<run_id>`

## Configuration Loader

The generic loader is:

```text
src/corridor_config.py
```

It validates:

- Required top-level sections
- Project ID and name
- Boundary mappings
- Enabled directions
- Origin/destination boundary references
- Non-empty origin/destination edge lists
- Smoke and production durations
- Truck-share range

## Run Manifest

The standardized run-manifest implementation is:

```text
src/run_manifest.py
```

Each agent run can record:

- Run ID
- Corridor ID
- Agent name
- Status
- Start and completion time
- Runtime
- Input and output files
- Warnings
- Accepted shortfalls
- Errors

### Same-Run Artifact Handoff

Config-driven agents share run artifacts through:

```text
runs/<run_id>/artifacts.json
```

Config-mode outputs are isolated beneath `runs/<run_id>/`: OD files in `od/`,
route files in `routes/`, scenario outputs in `scenario/`, report outputs in
`report/`, and simulation/validation/traffic outputs in their run directory.
The Simulation Agent consumes routes generated for that run and does not fall
back to a shared historical route file.

The manifest stores named artifacts with their producing agent, run ID, and
run scope. Registration and resolution reject paths outside the matching run
directory, including unscoped legacy entries that point elsewhere. The
Simulation Agent registers `production_simulation_report`; the validation
stage registers `validation_report`; the Traffic Analysis Agent registers
`traffic_analysis_summary`; the Scenario Agent registers
`scenario_comparison`; and the Report Agent registers `report_status`.
Validation, Traffic Analysis, Scenario, and Report config modes resolve their
required inputs from the supplied run ID and fail explicitly when a required
artifact is absent.

The traffic-analysis config invocation uses the production outputs and
validation report from the same run, and checks that statistics duration
matches the registered production report:

```powershell
py -3 experiments\i4_corridor\traffic_analysis_agent_v1\traffic_analysis_agent.py `
  --config configs\corridor.yaml --run-id <run_id>
```

Traffic Analysis uses the enabled direction set from configuration and
prefers `inputs.ramp_attachments` for directional ramp-flow balances, with
support for both `along_corridor_m` / `demand_veh_h` and
`sequence_position_m` / `demand_veh_per_hour` input columns. When
`inputs.boundary_demand` is configured, its direct origin demand initializes
mainline flow and its direct destination demand is compared with the
origin-plus-on-ramp-minus-off-ramp total.

Run the OD and Route Agents, then a smoke Simulation Agent run, before
generating validation:

```powershell
py -3 experiments\i4_corridor\od_agent_v1\od_agent.py `
  --config configs\corridor.yaml --run-id <run_id>
py -3 experiments\i4_corridor\route_agent_v1\route_agent.py `
  --config configs\corridor.yaml --run-id <run_id>
py -3 experiments\i4_corridor\simulation_v1\simulation_agent.py `
  --config configs\corridor.yaml --run-id <run_id> --mode smoke
py -3 experiments\i4_corridor\simulation_v1\validation_agent.py `
  --config configs\corridor.yaml --run-id <run_id>
```

The Validation Agent reads only the summaries registered for that run. It
reports measured OD, route, and destination shortfalls (separately from their
configured limits), and treats nonzero smoke collision/teleport counts within
`accepted_simulation_metrics` as `CONDITIONAL_PASS`. It fails when measured
shortfalls or simulation metrics exceed their configured acceptance. For
example:

```yaml
accepted_simulation_metrics:
  smoke_collisions: 1
  smoke_teleports: 1
```

It writes and registers
`runs/<run_id>/validation_report.json`; it does not substitute historical
reports.

## Project Setup Agent

The first implementation is:

```text
src/project_setup_agent.py
```

It:

1. Loads `configs/corridor.yaml`
2. Validates the configuration
3. Verifies required I-4 input files
4. Reports enabled directions
5. Writes a standardized run manifest

The first I-4 setup run used run ID `20261123_v4_001` and returned `PASS` with:

- Enabled directions: EB and WB
- Corridor ID: i4
- Required existing inputs confirmed

## Next Refactoring Steps

1. For future I-75 network changes, rerun the accepted fixed-seed production
   set and compare throughput with this baseline.
2. Validate historical manifest compatibility and schema evolution.

## Current Status

The generic configuration layer and configuration-aware Project Setup, Corridor
Definition, Data, Ramp Mapping/OD, Route, and Simulation agents are implemented.
Scenario, Traffic Analysis, and Report configuration modes have also been
exercised with I-75 NB/SB directions in the isolated run documented below. A
focused I-4 configured run exercised setup, corridor definition, data, OD,
routes, smoke simulation, scenarios, report generation, and SQLite indexing.
It reused the accepted network, production baseline, and traffic analysis
outputs rather than rebuilding/rerunning them. Simulation Agent now
combines direction-specific Route Agent outputs into the isolated run folder
when no combined route file is present, avoiding fallback to a stale route
artifact. The OD and Route Agents now support configured NB/SB direction sets,
boundary groups, station ordering, explicit boundary-demand files, and mapped
multi-edge ramp paths. Route Agent can constrain mainline edges to a configured
corridor buffer and use directed breadth-first routing.

## I-75 OD and Route Portability Check

The reusable I-75 input configuration is `configs/i75_corridor.yaml`. The
isolated execution configuration and outputs are under
`runs/20261127_i75_od_route_portability/`. It uses the reviewed I-75 network,
the existing ramp-demand and attachment mappings, direct boundary demand, and
the NB/SB direction-specific station ordering.

- OD: NB 52 candidate pairs and SB 69; both preserve all origin demand.
- Destination demand left unserved: NB 49.1085 veh/h and SB 175.932 veh/h,
  matching the accepted I-75 imbalance without residual allocation.
- Routes: NB 52/52 and SB 69/69 valid, with zero routed-demand difference.
- All 121 generated route edge sequences match the previously validated I-75
  route paths exactly.
- The I-4 check in `runs/20261127_i4_directional_generalization_check/`
  reproduced the accepted OD flows and route paths exactly, including the
  existing accepted route shortfalls.

The original portability check covered OD and route generation only; the
subsequent full pipeline execution is recorded below.

## I-75 Configuration-Driven Pipeline Run (Historical)

The isolated run configuration at
`runs/20261127_i75_od_route_portability/corridor.yaml` now completes the
smoke, validation, production, traffic-analysis, scenario, and reporting
stages from the regenerated NB/SB OD and route artifacts. The single-run
smoke and production metrics below predate restoration of the canonical
network; they are retained as historical outputs and are not the current
accepted safety baseline.

- Validation: `CONDITIONAL_PASS`. NB/SB OD and route checks pass with 52/52
  NB and 69/69 SB routes. The historical 600-second smoke had 1 collision and
  1 teleport.
- Production: 3,600 seconds; 30,609 loaded, 24,161 inserted, 17,192 completed;
  mean speed 22.74 m/s; 5 collisions and 5 teleports. These metrics remain in
  the original production report but are superseded for current baseline use.
- Direct boundary and ramp demand balance:
  - NB: expected destination 9,258.332 veh/h; observed 9,307.44 veh/h;
    difference +49.108 veh/h.
  - SB: expected destination 4,167.828 veh/h; observed 4,343.76 veh/h;
    difference +175.932 veh/h.
  No residual adjustment was applied.
- Demand scenarios: the +10% and +20% runs both routed all OD demand; they
  recorded 8 collisions and 8 teleports, then 2 collisions and 2 teleports,
  respectively, so both were `CONDITIONAL_PASS`.
- Report generation passed and remained local-only. Its run artifact is not
  included in the repository:
  `runs/20261127_i75_od_route_portability/report/20261127_i75_od_route_portability/I75_Technical_Report.md`.

The original production report and scenario outputs remain unchanged. Current
baseline acceptance is recorded in
`runs/20261127_i75_od_route_portability/acceptance.json`.

### Restored-Network Scenario Rerun

The canonical I-75 network was reconstructed from its recorded OSM source and
the same 5 km corridor sequence after SUMO rejected the prior file because of a
malformed edge. The prior file was preserved under
`experiments/i75_corridor/network_v1/backups/`. The restored network loads in
SUMO; all 9 existing route files and all 7 configured boundary edges resolve.
The network hash and restoration checks are recorded in
`experiments/i75_corridor/network_v1/network_summary.json`.

The initial single-run 3,600-second demand scenarios against the restored
network returned `PASS` with 0 collisions and 0 teleports:

- +10% demand: 33,647 loaded, 24,424 inserted, 17,186 completed; mean speed
  22.10 m/s.
- +20% demand: 36,707 loaded, 25,661 inserted, 17,751 completed; mean speed
  21.46 m/s.

These initial results are retained as single-run outputs. A later paired-seed
rerun compared five 3,600-second runs per demand multiplier against the same
seeds in the accepted production baseline:

- +10%: 0 collisions and 0 teleports across all five seeds.
- +20%: 1 collision and 1 collision-associated teleport on seed 303, at
  1,633 seconds on lane `1046100914#1-AddedOffRampEdge_2`.

The +20% paired result exceeds the configured zero-event limit. The event
details and per-seed deltas are in
`runs/20261127_i75_od_route_portability/scenario_paired_multiseed/paired_scenario_comparison.json`.
The historical smoke and production event counts are not current limits; the
accepted event limits remain zero in `configs/i75_corridor.yaml`.

### Accepted Restored-Network Baseline

Accepted on 2026-11-27. The baseline network is
`experiments/i75_corridor/network_v1/network_buffered.net.xml`, SHA-256
`3819734F7675AED5B3D8F1A6782D7403098FDB5E6CCE65BF764F53C830216D1C`.

- Smoke: five 600-second runs with seeds 101, 202, 303, 404, and 505; all
  recorded zero collisions and zero teleports.
- Production: five 3,600-second runs with the same seeds; all recorded zero
  collisions, zero teleports, and zero emergency braking. Inserted vehicles
  ranged from 23,017 to 23,189; arrivals ranged from 16,349 to 16,516.
- A separate 3,600-second pilot run with seed 20261127 also recorded zero
  collisions and zero teleports.
- The original single-run restored-network +10% and +20% scenarios recorded
  zero collisions and zero teleports; their comparison deltas reference the
  historical single-run production baseline. A subsequent paired-seed rerun
  had no events at +10%, but +20% recorded one collision and one teleport on
  seed 303. This follow-up does not change the accepted production baseline or
  the configured zero-event limits.

The user accepts the lower throughput relative to the historical production
report as part of this new baseline. No valid pre-restoration network snapshot
was available for a controlled A/B replay, so the cause of the historical
events is not established. The detailed run matrix is recorded in
`runs/20261127_i75_od_route_portability/production_multiseed_baseline.json`;
the acceptance record is
`runs/20261127_i75_od_route_portability/acceptance.json`.

The paired-seed scenario comparison is registered separately in
`runs/20261127_i75_od_route_portability/artifacts.json`; it does not overwrite
the original scenario report or alter the accepted production baseline.

The Scenario Agent now resolves its network, OD, mapping, simulation template,
baseline, route-agent, and output paths from configuration or explicit CLI
inputs. Scenario routing follows the configured enabled directions (including
NB/SB), and the simulation template can be provided by
`simulation.config_template` or `simulation.production_config_template`.
Configured multipliers are validated, outputs are isolated by run ID, and
scenario manifests record the files used and produced. Scenario comparisons
omit baseline deltas when scenario and baseline durations differ.

The Report Agent now uses configured project and boundary names, output paths,
accepted shortfalls, calibration settings, and same-run scenario comparisons.
Its run manifest records actual inputs and outputs. Config mode requires the
same-run validation, production simulation, and traffic-analysis artifacts.
The earlier 60-second configured smoke (`20261127_v43_config_agents`) predates
this strict artifact contract; its results remain a smoke test, not a
production scenario run.

Configuration-driven Data Agent validation for I-4 confirmed:

- Enabled directions: EB and WB
- Selected segment count: 56 in each direction
- Unmatched truck records: 0
- Runtime: approximately 2.47 seconds
- Accepted shortfalls are propagated into the run manifest

OD Agent validation confirmed:

- EB zones: 64
- WB zones: 64
- EB OD unallocated demand: 196.4285 veh/h
- WB OD unallocated demand: 0 veh/h

Route Agent validation confirmed:

- EB: 62/63 valid routes
- EB route shortfall: 233.766 veh/h
- WB: 67/69 valid routes
- WB route shortfall: 440.559 veh/h

Simulation Agent validation confirmed:

- Configuration mode: smoke
- Duration: 600 seconds
- Status: PASS
- Loaded: 11,313 vehicles
- Inserted: 10,774 vehicles
- Completed trips: 1,716
- Collisions: 0
- Teleports: 0
- Runtime: approximately 43.105 seconds

## Fresh I-4 Regression

Run `20261127_v45_fresh_regression` exercised the configured pipeline through
Report Agent using isolated outputs under `runs/20261127_v45_fresh_regression`.
A new network was generated at
`experiments/i4_corridor/network_v45_fresh_regression/network_buffered.net.xml`;
the user reviewed it in SUMO NetEdit and confirmed it passed. It loads with
38,542 edges and includes all eight configured boundary edges. It differs from
the previously accepted network file, which remains untouched.

The regression regenerated corridor data, OD demand, and routes, then ran a
600-second smoke simulation, 3,600-second production simulation, 10% and 20%
3,600-second scenarios, traffic analysis, validation, and report generation.
The existing ramp-zone mapping and boundary-demand JSON were used as source
inputs; generated data and run outputs were isolated to this run ID.

- Data: 56 segments per direction; 0 unmatched truck records.
- OD: EB unallocated 196.4285 veh/h; WB 0 veh/h.
- Routes: EB 62/63 valid, 233.766 veh/h shortfall; WB 67/69 valid,
  440.559 veh/h shortfall.
- Smoke: 11,313 loaded, 10,707 inserted, 1,720 completed; 0 collisions and
  0 teleports. Validation returned `CONDITIONAL_PASS` for the accepted OD/route
  shortfalls.
- Production: 3,600 seconds; 67,368 loaded, 60,701 inserted, 38,665 completed;
  mean speed 19.76 m/s; 0 collisions and 0 teleports.
- Demand scenarios: both returned `CONDITIONAL_PASS` for accepted route
  shortfalls; both had 0 collisions and 0 teleports. They matched the baseline
  duration, so comparison status is `COMPARABLE`; mean-speed changes were
  -0.67 m/s at +10% demand and -0.96 m/s at +20%.
- Report Agent returned `PASS`; field calibration is out of scope and remains
  disabled by configuration.
- Seven agent manifests and both scenario rows were indexed into the local
  SQLite registry.

The report is at
`runs/20261127_v45_fresh_regression/report/20261127_v45_fresh_regression/I4_Technical_Report.md`.
The user accepted this run as the new I-4 baseline. The canonical
`configs/corridor.yaml` now points to the reviewed v45 network, and the previous
network and run artifacts remain preserved.

No GitHub commit or push has been performed.

## Validation and API Status

- Historical manifest compatibility was validated by indexing all 36
  recognized archived and current I-4/I-75 manifests under `runs` into a
  temporary registry using the current schema. The read-only `/runs`,
  `/agents`, and `/scenarios` endpoints returned expected legacy and current
  data.
- The local FastAPI service remains read-only; API unit and live endpoint
  validation have passed.
- Config-mode artifact isolation was verified in run
  `20261127_handoff_integrity_1833`: OD, route, smoke, and validation artifacts
  resolve beneath that run directory. The 600-second smoke had zero collisions
  and teleports; validation returned `CONDITIONAL_PASS` for the accepted I-4
  OD/route shortfalls. All 60 unit tests passed. This smoke stopped after
  validation; it did not run production, traffic analysis, scenarios, or the
  Report Agent.
- I-75 network restoration and same-duration scenario reruns are complete.
  The restored-network baseline is accepted; the former conditional
  validation results and collision counts remain historical.

## Calibration Scope

- Field calibration is not an active deliverable. Keep the compatibility
  setting disabled; any future calibration work requires a separately approved
  project scope change.
