# Config-Driven Network and Data Preparation

## G0: Prepare a New Corridor

New-corridor configurations start with raw GIS/network sources and configured
roadway/edge IDs. G0 creates run-scoped candidate inputs before the existing
G1-G11 workflow:

### Dashboard workflow

1. In **Corridor setup**, configure the raw AADT, truck-volume, ramp-function,
   interchange, and SUMO/OSM source paths. Enter the ordered
   `inputs.sequence_roadways`, set `network.freeway_name`, and configure each
   enabled direction's origin/destination roadway and SUMO-edge lists.
2. Save this raw-source YAML under `configs/`. Its Project Setup readiness can
   remain blocked until G0 generates the required prepared inputs.
3. Open **G0 preparation**, select the raw-source YAML, enter a new G0 run ID,
   and choose **Generate candidates**. The dashboard runs the existing G0
   preparation tool as a background job and displays its output and candidate
   paths/checksums.
4. Review the sequence, demand, inventories, and ramp-mapping candidates.
   Open the displayed candidate network path in NetEdit; edit candidate files
   at their project paths if needed. Refresh the candidate checksums, enter
   review notes, confirm the review, and choose **Accept reviewed inputs and
   network**. This creates a separate `g0_accepted_<run-id>.yaml`; it does not
   overwrite the raw-source configuration.
5. In **Run workflow**, select the accepted YAML and start G1-G6. The existing
   backend gate independently checks that the required G0 acceptance records
   are present.

The browser does not edit GIS or network files. Candidate review and any
corrections remain explicit user actions; acceptance records checksums of the
files as they exist at acceptance time.

### CLI alternative

The same preparation and acceptance steps remain available from PowerShell:

```powershell
.\.venv\Scripts\python.exe src\corridor_input_preparation.py `
  --project-root . `
  --config configs\my_corridor.yaml `
  --run-id my-corridor-prep-01 `
  --prepared-config configs\my_corridor_prepared.yaml
```

Configure `inputs.gis_aadt`, `inputs.gis_truck_volume`,
`inputs.gis_ramp_function`, `inputs.gis_interchanges`, and
`inputs.source_network` with the raw FDOT GIS and SUMO/OSM source. Set
`inputs.sequence_roadways` to the roadway IDs for one connected mainline
carriageway. G0 orders the selected features by geometric connectivity and
orients the line to the first enabled direction's origin. For each enabled
direction, configure the boundary roadway IDs and their SUMO edge IDs as
one-to-one lists. Set `network.freeway_name` to the label used in GIS
`DESC_FRM`/`DESC_TO` values.

G0 writes the following under `runs/<run-id>/G0/candidates/` and creates a
prepared YAML configuration pointing at those files:

- `corridor_sequence.geojson`, assembled from the selected AADT line features.
  Generation fails if those features do not form one connected line; it does
  not invent connector geometry.
- `network/network_buffered.net.xml`, a candidate from the raw network and
  generated corridor sequence. It is not accepted automatically.
- `boundary_demand.csv`, calculated for the configured boundary roadway/edge
  pairs from AADT, K-factor, and D-factor.
- `ramp_inventory.csv` and `ramp_mapping.csv`, with movement candidates
  derived from the ramp-function and AADT descriptions. Unresolved movements
  are listed in `ramp_review_candidates.csv`; the mapping has no guessed SUMO
  edges.
- `interchange_inventory.csv`, selected from the interchange GIS near the
  generated corridor sequence.
- `preparation_manifest.json`, recording raw input and generated-output
  paths/checksums.

Review the candidate sequence, demand and inventories; resolve the ramp
candidate rows and map each accepted ramp to a verified SUMO edge path. Review
the candidate network in NetEdit. After reviewing and, where needed, editing
the candidates, explicitly accept the exact reviewed output set and network:

```powershell
.\.venv\Scripts\python.exe src\corridor_input_preparation.py `
  --project-root . `
  --config configs\my_corridor_prepared.yaml `
  --run-id my-corridor-prep-01 `
  --accept-network `
  --reviewer "Reviewer name" `
  --review-notes "Describe the GIS, demand, mapping, and NetEdit review." `
  --accepted-config configs\my_corridor_ready.yaml
```

The acceptance command writes checksum-bound G0 review and network-baseline
acceptance records and creates a separate accepted YAML; it never overwrites
the source or prepared configuration. Use `my_corridor_ready.yaml` in the dashboard.
G1 verifies the G0 acceptance and input checksums, G3 verifies the exact
network-baseline acceptance, and G4 still requires its own mapping audit and
artifact-scoped review. A generated candidate is never treated as accepted
merely because it exists.

## Generate a Network Candidate

The network agent can resolve its source network, corridor sequence, and
candidate output directory from a corridor configuration:

```powershell
py -3 experiments\i4_corridor\network_agent.py --config configs\i75_corridor.yaml
```

Paths in `inputs.source_network` and `inputs.corridor_sequence`, and
`outputs.network`, are resolved relative to the project root. Use
`--project-root` when running outside the repository root. `--output` can
override the configured candidate directory. The older standalone form using
`--source-net`, `--corridor`, and `--output` remains available.

For a clean-room rebuild, `inputs.source_network` must point to the raw
unbuffered SUMO network source, not the accepted corridor network. Decompress a
`.gz` source before passing it to the standalone agent. G0 accepts the
configured compressed network source directly.

The configured output must be separate from the source network. Generation
only creates a candidate; `network_summary.json` continues to mark manual
NetEdit validation as pending. Do not treat a generated candidate as an
accepted baseline without that review and explicit acceptance.

## Directional Demand Semantics

The Data Agent derives the D-factor demand and its complement from `AADT`,
`KFCTR`, and `DFCTR`. For EB/WB configurations it preserves the established
`eb_ddhv` and `wb_ddhv` fields. For NB/SB configurations it writes
`d_factor_ddhv` and `complement_ddhv` instead of assigning those values to
compass directions unless `data_agent.direction_factor_direction` is set. For
example, `direction_factor_direction: NB` assigns DFCTR to NB and its
complement to SB, emitting `nb_ddhv` and `sb_ddhv`. Without that setting, such
runs are marked `CONDITIONAL_PASS`; the manifest warning must be resolved
before treating the Data Agent output as direction-certified.

This directional split applies to **mainline** demand. For each mainline
boundary feature, assign the D-factor share to the configured D-factor
direction and the complement to the opposite direction. Calculate each
on-ramp, off-ramp, and ramp boundary feature using its own
`AADT * (KFCTR/100) * (DFCTR/100)` demand in both directions; do not complement
the ramp D-factor. Keep boundary features as separate rows and do not allocate
residual demand across them.

The run summary reports the configured sequence roadway IDs and the actual
configuration path used for boundary metadata.
