# AI-Assisted Corridor Simulation Workflow

## Project Scope

This project develops a reusable, data-driven workflow for freeway corridor traffic simulation using GIS data, FDOT transportation datasets, OpenStreetMap, and SUMO.

The framework is intended to automate:

- Corridor definition
- Transportation and ramp data processing
- SUMO network preparation
- Ramp and boundary GIS-to-SUMO mapping
- Directional origin-destination demand estimation
- Route assignment
- 600-second smoke and 3600-second production simulations
- Traffic performance and corridor-flow analysis
- Comparative corridor demand scenarios

The I-4 corridor in Florida between I-275 and the Florida Turnpike is the current proof-of-concept implementation.

The project supports separate eastbound and westbound traffic movement. Vehicles remain on I-4 mainline or valid motorway-link ramp infrastructure and are not allowed to use local roads or opposite-direction carriageways.

## Project Objective

The objective is to create a reusable corridor-simulation workflow that can be applied to other freeway corridors by changing the corridor boundary, GIS datasets, mapping files, and SUMO network.

The project aims to demonstrate:

- A reproducible method for converting GIS transportation data into SUMO demand
- Direction-specific EB/WB OD assignment
- Conservation of mainline, on-ramp, and off-ramp flow
- Detection of routing and connectivity failures
- Generation of simulated flow, speed, occupancy, delay, and bottleneck measures
- Comparison of baseline and increased-demand scenarios

This project produces an accepted simulation baseline, not a calibrated
real-world model. Field calibration is explicitly out of scope; observed field
data is not collected or used for calibration. Static AADT/DDHV data supports
demand inputs only.

## Method

### 1. Corridor Definition

The corridor definition agent validates the I-4 endpoints and directional boundaries:

- Eastbound origin: I-275 boundary
- Eastbound destination: Florida Turnpike boundary
- Westbound origin: Florida Turnpike boundary
- Westbound destination: I-275 boundary

The EB and WB carriageways remain separate throughout route generation.

### 2. GIS Data Processing

The Data Agent processes:

- AADT
- Truck AADT
- K-factor
- D-factor
- Ramp classifications
- Corridor interchange positions
- Mainline roadway sequences

Calculate demand separately for every selected GIS feature using its own AADT,
K-factor, and D-factor. For directional mainline demand, apply the D-factor to
the configured D-factor direction and its complement to the opposite
direction:

```text
Mainline, D-factor direction (veh/h) = AADT × (K-factor / 100) × (D-factor / 100)
Mainline, opposite direction (veh/h) = AADT × (K-factor / 100) × ((100 - D-factor) / 100)
```

Ramp demand, including on-ramps, off-ramps, and ramp boundary features, uses
the D-factor directly in both travel directions; do not apply the complement
to a ramp. Every boundary feature and ramp row retains its own GIS-based
demand. Do not divide residual demand among boundaries or ramps.

### 3. Ramp and Boundary Mapping

Identify internal ramps from the configured corridor's source GIS records:

- Confirm ramp membership using the ramp-classification source (for FDOT data,
  the `RAMPFC` roadway and `PFC` attributes).
- Identify an on-ramp when its AADT `DESC_TO` identifies the configured
  freeway and direction; identify an off-ramp when `DESC_FRM` does so.
- Use the explicitly configured GIS boundary roadway IDs and their positions
  along the corridor sequence. Keep only candidates strictly between the
  boundaries, and exclude boundary roadway IDs themselves. Do not substitute
  inferred interchange gore positions or include candidates beyond either
  boundary.
- Evaluate each travel direction independently. If source attributes conflict
  or do not establish the ramp role and direction, flag the candidate for
  review rather than guessing.
- Map each accepted GIS movement to a SUMO edge path and verify the edges exist
  and the path is geometrically and topologically plausible; nearest-edge
  proximity alone is not sufficient.
- Preserve the reviewed inventory and mapping as corridor-specific inputs and
  run artifacts.

On-ramp and off-ramp roles follow the movement direction:

- On-ramp: connecting ramp to the same-direction freeway mainline
- Off-ramp: the same-direction freeway mainline to the connecting ramp

### 4. Network Construction

The Network Agent loads the corridor and preserves continuous I-4 motorway geometry in `network_v1/network_buffered.net.xml`.

The accepted network:

- Is loaded successfully by SUMO
- Preserves separate EB/WB carriageways
- Excludes artificial connectors and local-road traffic from generated OD routes
- Restricts intermediate route edges to `highway.motorway`

### 5. OD Generation

The OD Agent creates:

- Boundary and internal origin/destination zones
- Directional OD pairs
- OD matrices
- Traffic events
- Conservation reports
- Accepted baseline shortfall reports

Mainline flow is checked using:

```text
Qdownstream = Qupstream + Qon-ramp - Qoff-ramp
```

### 6. Route Assignment

The Route Agent generates passenger and truck flows from OD demand.

It applies the following constraints:

- EB routes use EB origins and EB corridors
- WB routes use WB origins and WB corridors
- Intermediate motorway-link edges cannot be used to pass interchanges
- Opposite-direction boundary edges are blocked
- Local-road edges are not used
- Rejoining the mainline after leaving it is prohibited

The current accepted truck share is `788049 / 8054209 = 0.09784312773606943`.

### 7. SUMO Simulation

Two simulation durations are used:

- 600 seconds for smoke testing and rapid validation
- 3600 seconds for production and scenario analysis

SUMO outputs include:

- Trip information
- Vehicle routes
- Summary statistics
- Network statistics

### 8. Traffic and Performance Analysis

The Traffic Analysis Agent converts raw SUMO outputs into:

- Inserted and completed vehicle counts
- Average speed
- Average delay and waiting time
- Trip duration and route length
- Trip duration and waiting time
- Vehicle throughput

### 9. Scenario Analysis

The Scenario Agent creates isolated runs by uniformly scaling all positive EB/WB OD-pair demand.

The current scenario set consists of:

- 10% corridor-wide demand increase
- 20% corridor-wide demand increase

The passenger/truck split remains unchanged. Each scenario preserves its own OD pairs, routes, configuration, trip outputs, and statistics.

### 10. Validation and Accepted Limitations

The accepted baseline explicitly preserves the following existing shortfalls:

- EB OD unallocated: 196.4285 veh/h
- EB route shortfall: 233.766 veh/h
- WB route shortfall: 440.559 veh/h
- WB direct-destination shortfall: 125.8755 veh/h

These values are documented baseline limitations rather than corrected automatically.

## Current Status

The corridor proof-of-concept is implemented through the Corridor, Data, Network, Ramp Mapping, OD, Route, Simulation, Traffic Analysis, and Scenario Agents.

Field calibration is out of scope for this project and is not an active
milestone.

The next project phase is to:

- Generate the technical report
- Add an explicit report agent
- Add a project setup/orchestration agent
- Improve data provenance and agent manifests
