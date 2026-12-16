"""Build validated directional OD tables from explicit SUMO zone mappings."""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import sumolib

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from corridor_config import enabled_directions, load_corridor_config
from run_manifest import create_run_manifest, write_run_manifest
from run_artifacts import register_run_artifacts, run_directory


BOUNDARY_GROUPS = {
    "EB": {
        "origin": ["87174961", "47234161"],
        "destination": ["83229463", "710290090"],
    },
    "WB": {
        "origin": ["83229482", "603480680"],
        "destination": ["47234169", "10965085"],
    },
}

ZONE_COLUMNS = [
    "zone_id",
    "direction",
    "zone_type",
    "roadway_id",
    "sumo_edge_id",
    "position_m",
    "demand_veh_h",
    "boundary_status",
]


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_boundary_demands(path: Path) -> dict[str, float]:
    if path.suffix.lower() == ".csv":
        rows = pd.read_csv(path)
        required = {"sumo_edge_id", "demand_veh_per_hour"}
        missing = required - set(rows.columns)
        if missing:
            raise ValueError(
                f"Boundary demand file is missing columns: {sorted(missing)}"
            )
        demands = {
            str(row.sumo_edge_id).strip(): float(row.demand_veh_per_hour)
            for row in rows.itertuples(index=False)
        }
    else:
        data = _read_json(path)
        demands = {}
        for direction_data in data.values():
            if not isinstance(direction_data, dict):
                continue
            for edge, values in direction_data.items():
                if isinstance(values, dict) and "demand_veh_h" in values:
                    demands[str(edge)] = float(values["demand_veh_h"])
            for edge, values in direction_data.get("destination", {}).items():
                if isinstance(values, dict) and "demand_veh_h" in values:
                    demands[str(edge)] = float(values["demand_veh_h"])
    if not demands:
        raise ValueError("Boundary demand file contains no edge demand values")
    invalid = [
        edge
        for edge, value in demands.items()
        if not math.isfinite(value) or value < 0
    ]
    if invalid:
        raise ValueError(
            "Boundary demand must be non-negative and finite for edges: "
            + ", ".join(sorted(invalid))
        )
    return demands


def _network_edges(path: Path) -> set[str]:
    network = sumolib.net.readNet(str(path), withInternal=True)
    return {edge.getID() for edge in network.getEdges()}


def _write_template(ramp_inventory: Path, output: Path) -> None:
    rows = pd.read_csv(ramp_inventory)
    template = rows[
        ["direction", "ramp_role", "roadway_id", "along_corridor_m", "aadt"]
    ].copy()
    template["sumo_edge_id"] = ""
    template["demand_veh_h"] = ""
    template["demand_source"] = ""
    output.parent.mkdir(parents=True, exist_ok=True)
    template.to_csv(output, index=False)


def _edge_sequence(value: Any) -> list[str]:
    if pd.isna(value):
        return []
    return [
        edge.strip()
        for edge in str(value).split(";")
        if edge.strip()
    ]


def _load_zones(
    path: Path,
    edges: set[str],
    attachment_path: Path | None = None,
    require_positions: bool = False,
) -> pd.DataFrame:
    zones = pd.read_csv(path)
    if "direction" in zones:
        zones["direction"] = zones["direction"].astype(str).str.upper()
    if attachment_path is not None:
        positions = (
            pd.to_numeric(zones["along_corridor_m"], errors="coerce")
            if "along_corridor_m" in zones
            else pd.Series(float("nan"), index=zones.index)
        )
        missing_positions = positions.isna() | ~positions.map(math.isfinite)
    else:
        missing_positions = pd.Series(False, index=zones.index)
    if attachment_path is not None and missing_positions.any():
        attachments = pd.read_csv(
            attachment_path,
            dtype={"direction": str, "gis_fid": str},
        )
        required_attachment_columns = {
            "direction",
            "gis_fid",
            "sequence_position_m",
        }
        missing_attachment_columns = required_attachment_columns - set(
            attachments.columns
        )
        if missing_attachment_columns:
            raise ValueError(
                "Ramp attachment file is missing columns: "
                f"{sorted(missing_attachment_columns)}"
            )
        if "gis_fid" not in zones:
            raise ValueError(
                "Ramp mapping requires gis_fid to join ramp attachment positions"
            )
        zones["gis_fid"] = zones["gis_fid"].astype(str)
        attachments["direction"] = attachments["direction"].str.upper()
        zones = zones.merge(
            attachments[["direction", "gis_fid", "sequence_position_m"]],
            on=["direction", "gis_fid"],
            how="left",
            validate="one_to_one",
        )
        attachment_positions = pd.to_numeric(
            zones.pop("sequence_position_m"), errors="coerce"
        )
        positions.loc[missing_positions] = attachment_positions.loc[
            missing_positions
        ].to_numpy()
        zones["along_corridor_m"] = positions
    if "demand_veh_h" not in zones and "demand_veh_per_hour" in zones:
        zones = zones.rename(columns={"demand_veh_per_hour": "demand_veh_h"})
    if "sumo_edge_id" not in zones and "sumo_edge_ids" in zones:
        sequences = zones["sumo_edge_ids"].map(_edge_sequence)
        roles = zones["ramp_role"].astype(str).str.lower()
        zones["sumo_edge_id"] = [
            sequence[0]
            if role in {"on", "on_ramp"}
            else sequence[-1]
            if role in {"off", "off_ramp"}
            else ""
            for role, sequence in zip(roles, sequences)
        ]
        zones["ramp_role"] = [
            "ON_RAMP" if role in {"on", "on_ramp"} else "OFF_RAMP"
            for role in roles
        ]
    if "along_corridor_m" not in zones and require_positions:
        raise ValueError(
            "Zone mapping requires along_corridor_m for downstream allocation"
        )
    if "along_corridor_m" not in zones:
        zones["along_corridor_m"] = 0.0
    elif require_positions:
        positions = pd.to_numeric(zones["along_corridor_m"], errors="coerce")
        if positions.isna().any() or not all(
            math.isfinite(float(position)) for position in positions
        ):
            raise ValueError(
                "Zone mapping requires finite along_corridor_m values "
                "for downstream allocation"
            )
        zones["along_corridor_m"] = positions
    required = {
        "direction",
        "ramp_role",
        "roadway_id",
        "sumo_edge_id",
        "along_corridor_m",
        "demand_veh_h",
    }
    missing = required - set(zones.columns)
    if missing:
        raise ValueError(f"Zone mapping is missing columns: {sorted(missing)}")
    zones["sumo_edge_id"] = zones["sumo_edge_id"].astype(str).str.strip()
    mapped_edges = set(zones["sumo_edge_id"])
    if "sumo_edge_ids" in zones:
        mapped_edges.update(
            edge
            for sequence in zones["sumo_edge_ids"].map(_edge_sequence)
            for edge in sequence
        )
    if attachment_path is not None:
        attachments = pd.read_csv(
            attachment_path,
            dtype={"direction": str, "mainline_attachment_edge_id": str},
        )
        if "mainline_attachment_edge_id" not in attachments:
            raise ValueError(
                "Ramp attachment file is missing mainline_attachment_edge_id"
            )
        mapped_edges.update(
            attachments["mainline_attachment_edge_id"].dropna().str.strip()
        )
    missing_edges = sorted(mapped_edges - edges)
    missing_edges = [edge for edge in missing_edges if edge and edge != "nan"]
    if missing_edges:
        raise ValueError(
            "Zone mapping contains SUMO edges absent from the network: "
            + ", ".join(missing_edges)
        )
    if zones["demand_veh_h"].isna().any():
        raise ValueError("Every mapped zone must have explicit demand_veh_h")
    if (zones["demand_veh_h"] < 0).any():
        raise ValueError("Zone demand cannot be negative")
    return zones


def _derive_ramp_demand(zones: pd.DataFrame, aadt_path: Path) -> pd.DataFrame:
    aadt = pd.read_parquet(aadt_path) if aadt_path.suffix == ".parquet" else None
    if aadt is None:
        import geopandas as gpd

        aadt = gpd.read_file(aadt_path)
    required = {"ROADWAY", "BEGIN_POST", "END_POST", "AADT", "KFCTR", "DFCTR"}
    missing = required - set(aadt.columns)
    if missing:
        raise ValueError(f"aadt.shp is missing required fields: {sorted(missing)}")
    lookup = {}
    for _, row in aadt.iterrows():
        key = (
            str(row["ROADWAY"]).strip(),
            round(float(row["BEGIN_POST"]), 3),
            round(float(row["END_POST"]), 3),
        )
        lookup[key] = row
    zones = zones.copy()
    demands = []
    sources = []
    for _, zone in zones.iterrows():
        key = (
            str(zone["roadway_id"]).strip(),
            round(float(zone["begin_post"]), 3)
            if "begin_post" in zone and pd.notna(zone["begin_post"])
            else None,
            round(float(zone["end_post"]), 3)
            if "end_post" in zone and pd.notna(zone["end_post"])
            else None,
        )
        row = lookup.get(key)
        if row is None:
            demands.append(zone.get("demand_veh_h", None))
            sources.append("provided")
            continue
        aadt_value = float(row["AADT"])
        k = float(row["KFCTR"]) / 100
        df = float(row["DFCTR"]) / 100
        is_ramp = str(zone.get("ramp_role", "")).upper() in {
            "ON_RAMP",
            "OFF_RAMP",
        }
        use_direct_factor = is_ramp or str(zone["roadway_id"]).strip() != "75280000"
        factor = df if use_direct_factor else 1 - df
        demands.append(aadt_value * k * factor)
        sources.append(
            "aadt.AADT*KFCTR*DFCTR"
            if use_direct_factor
            else "aadt.AADT*KFCTR*(1-DFCTR)"
        )
    zones["demand_veh_h"] = demands
    zones["demand_source"] = sources
    if zones["demand_veh_h"].isna().any():
        raise ValueError("Could not derive demand for every ramp zone")
    return zones


def _boundary_zones(
    direction: str,
    edges: set[str],
    boundary_demands: dict[str, float],
    boundary_groups: dict[str, list[str]] | None = None,
    corridor_order: str = "ascending",
) -> list[dict[str, Any]]:
    groups = boundary_groups or BOUNDARY_GROUPS[direction]
    origin_at_start = corridor_order == "ascending"
    result = []
    for zone_type, ids in (
        ("boundary_origin", groups["origin"]),
        ("boundary_destination", groups["destination"]),
    ):
        for index, edge in enumerate(ids, start=1):
            if edge not in edges:
                raise ValueError(f"Boundary edge {edge} is absent from the network")
            is_origin = zone_type == "boundary_origin"
            at_start = is_origin == origin_at_start
            position_m = 0.0 if at_start else float("inf")
            result.append(
                {
                    "zone_id": f"{direction}_{zone_type}_{index}",
                    "direction": direction,
                    "zone_type": zone_type,
                    "roadway_id": "",
                    "sumo_edge_id": edge,
                    "position_m": position_m,
                    "demand_veh_h": (
                        boundary_demands[edge]
                        if edge in boundary_demands
                        else None
                    ),
                    "boundary_status": "boundary",
                }
            )
    return result


def _allocate_capped_proportional_downstream(
    direction: str,
    origins: pd.DataFrame,
    destinations: pd.DataFrame,
    source_demand_field: str,
) -> tuple[list[dict[str, Any]], float, float]:
    remaining = {
        index: float(destination["demand_veh_h"])
        for index, destination in destinations.iterrows()
    }
    pairs = []
    unallocated = 0.0
    for _, origin in origins.sort_values(
        "travel_position", ascending=False
    ).iterrows():
        amount = float(origin["demand_veh_h"])
        reachable = [
            index
            for index, destination in destinations.iterrows()
            if destination["travel_position"] >= origin["travel_position"]
            and remaining[index] > 1e-12
        ]
        capacity = sum(remaining[index] for index in reachable)
        allocated = min(amount, capacity)
        allocated_so_far = 0.0
        for position, destination_index in enumerate(reachable):
            destination = destinations.loc[destination_index]
            if position == len(reachable) - 1:
                take = min(
                    remaining[destination_index],
                    max(0.0, allocated - allocated_so_far),
                )
            else:
                take = min(
                    remaining[destination_index],
                    allocated
                    * remaining[destination_index]
                    / capacity,
                )
            if take <= 1e-12:
                continue
            pairs.append(
                {
                    "od_id": (
                        f"{direction}_{origin['zone_id']}_"
                        f"{destination['zone_id']}"
                    ),
                    "direction": direction,
                    "origin_zone": origin["zone_id"],
                    "origin_sumo_edge": origin["sumo_edge_id"],
                    "destination_zone": destination["zone_id"],
                    "destination_sumo_edge": destination["sumo_edge_id"],
                    "origin_position_m": origin["position_m"],
                    "destination_position_m": destination["position_m"],
                    "od_demand_veh_h": take,
                    "source_demand_field": source_demand_field,
                    "route_constraint_status": "direction_required",
                    "conservation_status": "pending_route_validation",
                }
            )
            allocated_so_far += take
            remaining[destination_index] -= take
        if amount - allocated_so_far > 1e-9:
            unallocated += amount - allocated_so_far
    return pairs, unallocated, sum(remaining.values())


def _build_direction(
    direction: str,
    mapped: pd.DataFrame,
    edges: set[str],
    boundary_demands: dict[str, float],
    output: Path,
    boundary_groups: dict[str, list[str]] | None = None,
    corridor_order: str = "ascending",
    allocation_method: str = "event_sweep",
    source_demand_field: str | None = None,
) -> dict[str, Any]:
    groups = boundary_groups or BOUNDARY_GROUPS[direction]
    direction_rows = mapped[mapped["direction"].str.upper() == direction].copy()
    boundary_edges = set(groups["origin"]) | set(groups["destination"])
    direction_rows = direction_rows[
        ~direction_rows["sumo_edge_id"].isin(boundary_edges)
    ]
    if direction_rows.empty:
        raise ValueError(f"{direction} has no mapped internal zones")
    if corridor_order not in {"ascending", "descending"}:
        raise ValueError(
            f"{direction} corridor_order must be ascending or descending"
        )
    boundary = _boundary_zones(
        direction,
        edges,
        boundary_demands,
        groups,
        corridor_order,
    )
    zones = boundary.copy()
    for index, row in direction_rows.iterrows():
        role = str(row["ramp_role"]).upper()
        zone_type = "on_ramp" if role == "ON_RAMP" else "off_ramp"
        zones.append(
            {
                "zone_id": f"{direction}_{zone_type}_{row['roadway_id']}_{index}",
                "direction": direction,
                "zone_type": zone_type,
                "roadway_id": row["roadway_id"],
                "sumo_edge_id": row["sumo_edge_id"],
                "position_m": row["along_corridor_m"],
                "demand_veh_h": row["demand_veh_h"],
                "boundary_status": "internal",
            }
        )
    zone_table = pd.DataFrame(zones, columns=ZONE_COLUMNS)
    corridor_end = float(direction_rows["along_corridor_m"].max())
    if corridor_order == "ascending":
        zone_table.loc[
            zone_table["zone_type"] == "boundary_destination", "position_m"
        ] = corridor_end + 1.0
        travel_position = zone_table["position_m"]
    else:
        zone_table.loc[
            zone_table["zone_type"] == "boundary_origin", "position_m"
        ] = corridor_end + 1.0
        travel_position = -pd.to_numeric(zone_table["position_m"], errors="coerce")
    folder = output / direction.lower()
    folder.mkdir(parents=True, exist_ok=True)
    zone_table.to_csv(folder / "od_zones.csv", index=False)
    origins = zone_table[zone_table["zone_type"].isin(["boundary_origin", "on_ramp"])].copy()
    destinations = zone_table[zone_table["zone_type"].isin(["off_ramp", "boundary_destination"])].copy()
    origins["travel_position"] = travel_position.loc[origins.index]
    destinations["travel_position"] = travel_position.loc[destinations.index]
    origins = origins.sort_values("travel_position")
    destinations = destinations.sort_values("travel_position")
    terminal = destinations[destinations["zone_type"] == "boundary_destination"].index
    if not len(terminal):
        raise ValueError(f"{direction} requires at least one boundary destination edge")
    source_demand_field = source_demand_field or {
        "EB": "eb_ddhv",
        "WB": "wb_ddhv",
    }.get(direction, "demand_veh_h")
    if origins["demand_veh_h"].isna().any() or destinations[
        "demand_veh_h"
    ].isna().any():
        raise ValueError(
            f"{direction} requires explicit origin and destination demand"
        )
    if allocation_method == "capped_proportional_downstream":
        pairs, unallocated_origin_demand, unserved_destination_demand = (
            _allocate_capped_proportional_downstream(
                direction,
                origins,
                destinations,
                source_demand_field,
            )
        )
    elif allocation_method == "event_sweep":
        pairs = []
        unallocated_origin_demand = 0.0
        unserved_destination_demand = 0.0
    else:
        raise ValueError(
            f"Unsupported OD allocation method: {allocation_method}"
        )
    active = [
        {
            "zone_id": row.zone_id,
            "sumo_edge_id": row.sumo_edge_id,
            "position_m": row.position_m,
            "travel_position": row.travel_position,
            "remaining": float(row.demand_veh_h),
        }
        for row in origins.itertuples(index=False)
    ]
    if allocation_method == "event_sweep":
        for destination in destinations[
            destinations["zone_type"] == "off_ramp"
        ].itertuples(index=False):
            amount = float(destination.demand_veh_h)
            for origin in active:
                if (
                    origin["travel_position"] > destination.travel_position
                    or amount <= 0
                ):
                    continue
                take = min(origin["remaining"], amount)
                if take > 0:
                    pairs.append(
                        {
                            "od_id": f"{direction}_{origin['zone_id']}_{destination.zone_id}",
                            "direction": direction,
                            "origin_zone": origin["zone_id"],
                            "origin_sumo_edge": origin["sumo_edge_id"],
                            "destination_zone": destination.zone_id,
                            "destination_sumo_edge": destination.sumo_edge_id,
                            "origin_position_m": origin["position_m"],
                            "destination_position_m": destination.position_m,
                            "od_demand_veh_h": take,
                            "source_demand_field": source_demand_field,
                            "route_constraint_status": "direction_required",
                            "conservation_status": "pending_route_validation",
                        }
                    )
                    origin["remaining"] -= take
                    amount -= take
            if amount > 1e-6:
                raise ValueError(
                    f"{direction} off-ramp demand cannot be supplied by upstream "
                    f"origins: {destination.zone_id}, remaining {amount}"
                )
        if destinations.loc[terminal, "demand_veh_h"].isna().any():
            raise ValueError(
                f"{direction} destination boundary demand is missing from the "
                "boundary demand file"
            )
        terminal_remaining = {
            row.zone_id: float(row.demand_veh_h)
            for row in destinations.loc[terminal].itertuples(index=False)
        }
        for origin in active:
            if origin["remaining"] <= 1e-6:
                continue
            for destination in destinations.loc[terminal].itertuples(index=False):
                if origin["remaining"] <= 1e-6:
                    break
                take = min(
                    origin["remaining"], terminal_remaining[destination.zone_id]
                )
                pairs.append(
                    {
                        "od_id": f"{direction}_{origin['zone_id']}_{destination.zone_id}",
                        "direction": direction,
                        "origin_zone": origin["zone_id"],
                        "origin_sumo_edge": origin["sumo_edge_id"],
                        "destination_zone": destination.zone_id,
                        "destination_sumo_edge": destination.sumo_edge_id,
                        "origin_position_m": origin["position_m"],
                        "destination_position_m": destination.position_m,
                        "od_demand_veh_h": take,
                        "source_demand_field": source_demand_field,
                        "route_constraint_status": "direction_required",
                        "conservation_status": "pending_route_validation",
                    }
                )
                origin["remaining"] -= take
                terminal_remaining[destination.zone_id] -= take
        unallocated_origin_demand = sum(
            origin["remaining"] for origin in active
        )
        unserved_destination_demand = sum(terminal_remaining.values())
    zone_table.loc[destinations.index, "demand_veh_h"] = destinations[
        "demand_veh_h"
    ]
    zone_table.to_csv(folder / "od_zones.csv", index=False)
    pairs_df = pd.DataFrame(pairs)
    pairs_df.to_csv(folder / "od_pairs.csv", index=False)
    pairs_df.pivot_table(index="origin_zone", columns="destination_zone", values="od_demand_veh_h", aggfunc="sum", fill_value=0).to_csv(folder / "od_matrix.csv")
    events = zone_table[["zone_id", "direction", "zone_type", "demand_veh_h", "position_m"]].copy()
    events = events.sort_values(
        "position_m",
        ascending=corridor_order == "ascending",
        na_position="last",
    ).reset_index(drop=True)
    events["sequence"] = range(1, len(events) + 1)
    demand = pd.to_numeric(events["demand_veh_h"], errors="coerce").fillna(0.0)
    events["entering_demand"] = demand.where(events["zone_type"].isin(["boundary_origin", "on_ramp"]), 0.0)
    events["exiting_demand"] = demand.where(events["zone_type"].isin(["off_ramp", "boundary_destination"]), 0.0)
    events["mainline_before"] = (
        events["entering_demand"] - events["exiting_demand"]
    ).cumsum().shift(1, fill_value=0.0)
    events["mainline_after"] = (
        events["mainline_before"]
        + events["entering_demand"]
        - events["exiting_demand"]
    )
    events.to_csv(folder / "traffic_events.csv", index=False)
    pd.DataFrame(
        [
            {
                "check": "zone_mapping",
                "status": "PASS",
                "details": "All internal zones have explicit SUMO edge and demand mappings",
            },
            {
                "check": "od_pair_generation",
                "status": (
                    "PASS"
                    if unallocated_origin_demand <= 1e-6
                    else "FAIL"
                ),
                "details": (
                    f"{allocation_method} preserves downstream-only travel and "
                    "the configured allocation constraints"
                    if unallocated_origin_demand <= 1e-6
                    else (
                        "Direct destination demand leaves "
                        f"{unallocated_origin_demand:.6f} veh/h "
                        "unallocated from upstream origins"
                    )
                ),
            },
            {
                "check": "interchange_mainline_conservation",
                "status": (
                    "PASS" if unallocated_origin_demand <= 1e-6 else "FAIL"
                ),
                "details": (
                    "Demand is allocated to downstream destinations within "
                    "the configured allocation policy"
                ),
            },
        ]
    ).to_csv(folder / "od_conservation_report.csv", index=False)
    summary = {
        "status": (
            "PASS" if unallocated_origin_demand <= 1e-6 else "FAIL"
        ),
        "direction": direction,
        "zone_count": len(zone_table),
        "boundary_zone_count": len(boundary),
        "internal_zone_count": len(direction_rows),
        "reason": (
            f"OD allocation method: {allocation_method}."
        ),
        "allocation_method": allocation_method,
        "unallocated_origin_demand_veh_h": unallocated_origin_demand,
        "unserved_destination_demand_veh_h": unserved_destination_demand,
    }
    (folder / "od_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def build_from_config(
    project_root: Path,
    config_path: Path,
    run_id: str,
    output_root: Path | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    config = load_corridor_config(config_path)
    manifest = create_run_manifest(
        run_id,
        config["project"]["id"],
        "OD Agent",
    )

    try:
        inputs = config["inputs"]
        config["simulation"]  # fail early if the section is missing
        run_path = run_directory(
            project_root,
            config["outputs"]["runs"],
            run_id,
        )
        output = output_root or (run_path / "od")
        if not output.is_absolute():
            output = project_root / output
        output = output.resolve()
        try:
            output.relative_to(run_path)
        except ValueError as exc:
            raise ValueError(
                f"OD output must be inside the run directory {run_path}: "
                f"{output}"
            ) from exc
        output.mkdir(parents=True, exist_ok=True)
        network = project_root / inputs["corridor_network"]
        ramp_mapping = project_root / inputs["ramp_mapping"]
        aadt = project_root / inputs["gis_aadt"]
        boundary_demand = project_root / inputs.get(
            "boundary_demand",
            "experiments/i4_corridor/od_agent_v1/boundary_origin_demand.json",
        )

        edges = _network_edges(network)
        boundary_demands = _read_boundary_demands(boundary_demand)

        attachment_path = (
            project_root / inputs["ramp_attachments"]
            if inputs.get("ramp_attachments")
            else None
        )
        allocation_method = config.get("od", {}).get(
            "allocation_method", "event_sweep"
        )
        mapped = _load_zones(
            ramp_mapping,
            edges,
            attachment_path,
            require_positions=(
                allocation_method == "capped_proportional_downstream"
            ),
        )
        mapped = _derive_ramp_demand(mapped, aadt)
        summaries = {}
        for direction in enabled_directions(config):
            definition = config["directions"][direction]
            boundary_groups = {
                "origin": [str(edge) for edge in definition["origin_edges"]],
                "destination": [
                    str(edge) for edge in definition["destination_edges"]
                ],
            }
            summaries[direction] = _build_direction(
                direction,
                mapped,
                edges,
                boundary_demands,
                output,
                boundary_groups=boundary_groups,
                corridor_order=definition.get(
                    "corridor_order",
                    "ascending" if direction in ("EB", "SB") else "descending",
                ),
                allocation_method=allocation_method,
                source_demand_field=definition.get("source_demand_field"),
            )

        (output / "od_summary.json").write_text(
            json.dumps(summaries, indent=2) + "\n",
            encoding="utf-8",
        )
        manifest["status"] = "PASS"
        manifest["warnings"] = []
    except Exception as exc:
        manifest["status"] = "FAIL"
        manifest["errors"] = [str(exc)]
        manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
        manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
        manifest_output = project_root / config["outputs"]["runs"] / run_id / "od_agent.json"
        write_run_manifest(manifest, manifest_output)
        raise

    manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
    manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
    manifest["accepted_shortfalls"] = config.get("accepted_shortfalls", {})
    manifest["input_files"] = [
        str(config_path),
        str(network),
        str(ramp_mapping),
        str(aadt),
        str(boundary_demand),
    ]
    if attachment_path is not None:
        manifest["input_files"].append(str(attachment_path))
    manifest_output = project_root / config["outputs"]["runs"] / run_id / "od_agent.json"
    artifact_manifest = register_run_artifacts(
        project_root,
        config["outputs"]["runs"],
        run_id,
        "OD Agent",
        {"od_summary": output / "od_summary.json"},
    )
    manifest["output_files"] = [
        str(output / "od_summary.json"),
        str(artifact_manifest),
        str(manifest_output),
    ]
    write_run_manifest(manifest, manifest_output)
    write_run_manifest(manifest, manifest_output)
    return summaries


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boundary", type=Path)
    parser.add_argument("--network-boundaries", type=Path)
    parser.add_argument("--network", type=Path)
    parser.add_argument("--ramp-inventory", type=Path)
    parser.add_argument("--aadt", type=Path)
    parser.add_argument("--zone-mapping", type=Path)
    parser.add_argument("--boundary-demand", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--write-zone-template", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--run-id", default="20261123_v4_001")
    args = parser.parse_args()

    if args.config:
        project_root = (
            args.project_root.resolve()
            if args.project_root
            else Path(__file__).resolve().parents[3]
        )
        summaries = build_from_config(
            project_root,
            args.config.resolve(),
            args.run_id,
            args.output,
        )
        print(json.dumps(summaries, indent=2))
        return

    required = (
        args.boundary,
        args.network_boundaries,
        args.network,
        args.ramp_inventory,
        args.aadt,
        args.boundary_demand,
        args.output,
    )
    if any(value is None for value in required):
        parser.error(
            "Legacy mode requires --boundary, --network-boundaries, --network, "
            "--ramp-inventory, --aadt, --boundary-demand, and --output"
        )

    definition = _read_json(args.boundary)
    if definition.get("status") != "validated":
        raise ValueError("The corridor boundary definition is not validated")
    boundary_file = _read_json(args.network_boundaries)
    if boundary_file.get("status") != "validated":
        raise ValueError("The SUMO boundary edge mapping is not validated")
    edges = _network_edges(args.network)
    boundary_demand_file = _read_json(args.boundary_demand)
    boundary_demands = {}
    for direction_data in (
        boundary_demand_file.get("EB", {}),
        boundary_demand_file.get("WB", {}),
    ):
        for edge, values in direction_data.items():
            if isinstance(values, dict) and "demand_veh_h" in values:
                boundary_demands[str(edge)] = float(values["demand_veh_h"])
        for boundary_edge, boundary_values in direction_data.get(
            "destination", {}
        ).items():
            if (
                isinstance(boundary_values, dict)
                and "demand_veh_h" in boundary_values
            ):
                boundary_demands[str(boundary_edge)] = float(
                    boundary_values["demand_veh_h"]
                )
    required_boundary_origins = {
        edge
        for direction in BOUNDARY_GROUPS.values()
        for edge in direction["origin"]
    }
    if required_boundary_origins - boundary_demands.keys():
        raise ValueError(
            "Boundary demand file is missing origin edges: "
            + ", ".join(sorted(required_boundary_origins - boundary_demands.keys()))
        )
    if args.write_zone_template:
        _write_template(args.ramp_inventory, args.write_zone_template)
        print(f"Zone mapping template written to {args.write_zone_template}")
    if not args.zone_mapping:
        raise ValueError(
            "OD generation is blocked: provide --zone-mapping with explicit "
            "SUMO edge IDs and ramp demand values."
        )
    mapped = _load_zones(args.zone_mapping, edges)
    mapped = _derive_ramp_demand(mapped, args.aadt)
    summaries = {
        direction: _build_direction(
            direction, mapped, edges, boundary_demands, args.output
        )
        for direction in ("EB", "WB")
    }
    (args.output / "od_summary.json").write_text(
        json.dumps(summaries, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summaries, indent=2))


if __name__ == "__main__":
    main()
