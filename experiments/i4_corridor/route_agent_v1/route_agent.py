"""Generate direction-constrained SUMO routes from validated OD pairs."""

from __future__ import annotations

import argparse
import csv
import heapq
import json
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import sumolib
from shapely.geometry import LineString, shape

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from corridor_config import enabled_directions, load_corridor_config
from run_manifest import create_run_manifest, write_run_manifest
from run_artifacts import register_run_artifacts, run_directory


BOUNDARY_GROUPS = {
    "EB": {
        "origins": {"87174961", "47234161"},
        "destinations": {"83229463", "710290090"},
    },
    "WB": {
        "origins": {"83229482", "603480680"},
        "destinations": {"47234169", "10965085"},
    },
}


def _read_pairs(path: Path, direction: str) -> pd.DataFrame:
    pairs = pd.read_csv(path)
    required = {
        "od_id",
        "direction",
        "origin_sumo_edge",
        "destination_sumo_edge",
        "od_demand_veh_h",
    }
    missing = required - set(pairs.columns)
    if missing:
        raise ValueError(f"OD pairs are missing columns: {sorted(missing)}")
    pairs = pairs[pairs["direction"].str.upper() == direction].copy()
    if pairs.empty:
        raise ValueError(f"No {direction} OD pairs were found")
    pairs["od_demand_veh_h"] = pd.to_numeric(
        pairs["od_demand_veh_h"], errors="raise"
    )
    if (pairs["od_demand_veh_h"] < 0).any():
        raise ValueError("OD demand cannot be negative")
    return pairs


def _read_ramp_records(
    path: Path,
    attachment_path: Path | None = None,
) -> list[dict[str, Any]]:
    mapping = pd.read_csv(
        path,
        dtype={
            "direction": str,
            "gis_fid": str,
            "sumo_edge_id": str,
            "sumo_edge_ids": str,
        },
    )
    required = {"direction", "ramp_role"}
    missing = required - set(mapping.columns)
    if missing:
        raise ValueError(f"Zone mapping is missing columns: {sorted(missing)}")
    mapping["direction"] = mapping["direction"].astype(str).str.upper()
    if "sumo_edge_ids" not in mapping and "sumo_edge_id" not in mapping:
        raise ValueError(
            "Zone mapping requires sumo_edge_id or sumo_edge_ids"
        )
    attachments: dict[tuple[str, str], str] = {}
    if attachment_path is not None:
        attachment_table = pd.read_csv(
            attachment_path,
            dtype={
                "direction": str,
                "gis_fid": str,
                "mainline_attachment_edge_id": str,
            },
        )
        required_attachment_columns = {
            "direction",
            "gis_fid",
            "mainline_attachment_edge_id",
        }
        missing_attachment_columns = required_attachment_columns - set(
            attachment_table.columns
        )
        if missing_attachment_columns:
            raise ValueError(
                "Ramp attachment file is missing columns: "
                f"{sorted(missing_attachment_columns)}"
            )
        if "gis_fid" not in mapping:
            raise ValueError(
                "Zone mapping requires gis_fid to join ramp attachments"
            )
        attachment_table["direction"] = (
            attachment_table["direction"].str.upper()
        )
        for row in attachment_table.itertuples(index=False):
            key = (row.direction, row.gis_fid)
            if key in attachments:
                raise ValueError(f"Duplicate ramp attachment mapping: {key}")
            attachments[key] = row.mainline_attachment_edge_id.strip()

    records = []
    for row in mapping.itertuples(index=False):
        direction = str(row.direction).upper()
        role = str(row.ramp_role).strip().lower()
        if hasattr(row, "sumo_edge_ids"):
            sequence = [
                edge.strip()
                for edge in str(row.sumo_edge_ids).split(";")
                if edge.strip() and edge.strip().lower() != "nan"
            ]
        else:
            sequence = []
        if not sequence and hasattr(row, "sumo_edge_id"):
            edge = str(row.sumo_edge_id).strip()
            if edge and edge.lower() != "nan":
                sequence = [edge]
        if not sequence:
            raise ValueError(
                f"{direction} {role} ramp mapping has no SUMO edges"
            )
        if role in {"on", "on_ramp"}:
            route_role = "origin"
            endpoint = sequence[0]
        elif role in {"off", "off_ramp"}:
            route_role = "destination"
            endpoint = sequence[-1]
        else:
            raise ValueError(
                f"Unsupported ramp role in zone mapping: {row.ramp_role}"
            )
        attachment = None
        if attachment_path is not None:
            fid = str(row.gis_fid)
            attachment = attachments.get((direction, fid))
            if not attachment:
                raise ValueError(
                    f"Missing {direction} ramp attachment for GIS FID {fid}"
                )
        records.append(
            {
                "direction": direction,
                "role": route_role,
                "endpoint": endpoint,
                "sequence": sequence,
                "attachment": attachment,
            }
        )
    return records


def _read_access_edges(
    path: Path,
    attachment_path: Path | None = None,
) -> dict[str, set[str]]:
    access_edges: dict[str, set[str]] = {}
    for record in _read_ramp_records(path, attachment_path):
        direction_edges = access_edges.setdefault(record["direction"], set())
        direction_edges.update(record["sequence"])
        if record["attachment"]:
            direction_edges.add(record["attachment"])
    return access_edges


def _mapped_edge_path(
    network: Any,
    origin_id: str,
    destination_id: str,
    allowed_edges: set[str],
) -> list[str] | None:
    origin = network.getEdge(origin_id)
    destination = network.getEdge(destination_id)
    if origin is None or destination is None:
        return None
    queue = deque([origin])
    previous = {origin: None}
    while queue:
        edge = queue.popleft()
        if edge is destination:
            path = [edge.getID()]
            while previous[edge] is not None:
                edge = previous[edge]
                path.append(edge.getID())
            return list(reversed(path))
        for next_edge in edge.getOutgoing():
            if (
                next_edge.getID() not in allowed_edges
                or next_edge in previous
            ):
                continue
            previous[next_edge] = edge
            queue.append(next_edge)
    return None


def _build_ramp_paths(
    network: Any,
    records: list[dict[str, Any]],
) -> dict[str, dict[str, dict[str, list[str]]]]:
    access_edges: dict[str, set[str]] = {}
    for record in records:
        direction_edges = access_edges.setdefault(record["direction"], set())
        direction_edges.update(record["sequence"])
        if record["attachment"]:
            direction_edges.add(record["attachment"])

    paths: dict[str, dict[str, dict[str, list[str]]]] = {}
    for record in records:
        direction = record["direction"]
        role = record["role"]
        endpoint = record["endpoint"]
        sequence = record["sequence"]
        attachment = record["attachment"]
        direction_paths = paths.setdefault(
            direction, {"origins": {}, "destinations": {}}
        )
        path_group = direction_paths[
            "origins" if role == "origin" else "destinations"
        ]
        if attachment is None:
            route_path = sequence
        else:
            start, end = (
                (sequence[0], attachment)
                if role == "origin"
                else (attachment, sequence[-1])
            )
            route_path = _mapped_edge_path(
                network,
                start,
                end,
                access_edges[direction],
            )
            sequence_is_preserved = (
                route_path is not None
                and (
                    route_path[: len(sequence)] == sequence
                    if role == "origin"
                    else route_path[-len(sequence) :] == sequence
                )
            )
            if not sequence_is_preserved:
                raise ValueError(
                    f"Mapped {direction} {role} ramp sequence does not "
                    f"connect to attachment edge {attachment}: {endpoint}"
                )
        if endpoint in path_group and path_group[endpoint] != route_path:
            raise ValueError(
                f"Conflicting mapped ramp paths for {direction} {endpoint}"
            )
        path_group[endpoint] = route_path
    return paths


def _corridor_mainline_edges(
    network: Any,
    corridor_sequence: Path,
    buffer_m: float,
) -> set[str]:
    if buffer_m <= 0:
        raise ValueError("mainline corridor buffer must be greater than zero")
    data = json.loads(corridor_sequence.read_text(encoding="utf-8"))
    if data.get("type") == "FeatureCollection":
        geometries = [
            shape(feature["geometry"])
            for feature in data.get("features", [])
            if feature.get("geometry")
        ]
        if not geometries:
            raise ValueError("Corridor sequence contains no geometry")
        corridor = geometries[0]
        for geometry in geometries[1:]:
            corridor = corridor.union(geometry)
    elif data.get("type") == "Feature":
        corridor = shape(data["geometry"])
    else:
        corridor = shape(data)
    corridor_buffer = corridor.buffer(buffer_m)
    offset_x, offset_y = network.getLocationOffset()
    mainline_edges = set()
    for edge in network.getEdges():
        if edge.getType() != "highway.motorway":
            continue
        edge_shape = edge.getShape()
        if len(edge_shape) < 2:
            continue
        geometry = LineString(
            [
                (x - offset_x, y - offset_y)
                for x, y in edge_shape
            ]
        )
        if geometry.intersects(corridor_buffer):
            mainline_edges.add(edge.getID())
    if not mainline_edges:
        raise ValueError(
            "No motorway edges intersect the configured corridor buffer"
        )
    return mainline_edges


def _read_directional_route_constraints(
    path: Path,
    network: Any,
    directions: list[str],
    corridor_id: str,
) -> tuple[str, dict[str, dict[str, set[str]]]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or data.get("corridor_id") != corridor_id
        or data.get("enabled_directions") != directions
        or not isinstance(data.get("artifact_id"), str)
        or not data["artifact_id"].strip()
        or not isinstance(data.get("network_artifact_id"), str)
        or not data["network_artifact_id"].strip()
        or not isinstance(data.get("ramp_mapping_artifact_id"), str)
        or not data["ramp_mapping_artifact_id"].strip()
        or not isinstance(data.get("corridor_sequence_artifact_id"), str)
        or not data["corridor_sequence_artifact_id"].strip()
    ):
        raise ValueError("Directional route constraints have invalid identity.")
    raw_directions = data.get("directions")
    if not isinstance(raw_directions, dict) or set(raw_directions) != set(
        directions
    ):
        raise ValueError(
            "Directional route constraints must match the enabled directions."
        )

    constraints: dict[str, dict[str, set[str]]] = {}
    for direction in directions:
        raw_constraint = raw_directions[direction]
        if not isinstance(raw_constraint, dict):
            raise ValueError(f"{direction} route constraints must be an object.")
        values: dict[str, set[str]] = {}
        for key in ("allowed_edges", "mainline_edges"):
            raw_edges = raw_constraint.get(key)
            if (
                not isinstance(raw_edges, list)
                or not raw_edges
                or any(not isinstance(edge, str) or not edge.strip() for edge in raw_edges)
                or len(raw_edges) != len(set(raw_edges))
            ):
                raise ValueError(
                    f"{direction} {key} must contain unique non-empty edge IDs."
                )
            values[key] = set(raw_edges)
            if any(network.getEdge(edge) is None for edge in values[key]):
                raise ValueError(
                    f"{direction} route constraints reference an edge outside the network."
                )
        if not values["mainline_edges"].issubset(values["allowed_edges"]):
            raise ValueError(
                f"{direction} mainline edges must be included in allowed_edges."
            )
        if any(
            network.getEdge(edge).getType() != "highway.motorway"
            for edge in values["mainline_edges"]
        ):
            raise ValueError(
                f"{direction} mainline constraints contain a non-motorway edge."
            )
        constraints[direction] = values

    for index, direction in enumerate(directions):
        for other_direction in directions[index + 1 :]:
            if constraints[direction]["mainline_edges"] & constraints[
                other_direction
            ]["mainline_edges"]:
                raise ValueError(
                    "Directional route constraints share mainline edges between "
                    f"{direction} and {other_direction}."
                )
    return data["artifact_id"], constraints


def _shortest_path(
    network: Any,
    origin_id: str,
    destination_id: str,
    blocked: set[str],
    allowed: set[str],
    mainline_edges: set[str],
) -> list[Any] | None:
    origin = network.getEdge(origin_id)
    destination = network.getEdge(destination_id)
    if origin is None or destination is None:
        return None
    initial_phase = 1 if origin_id in mainline_edges else 0
    distances = {(origin, initial_phase): 0.0}
    previous: dict[tuple[Any, int], tuple[Any, int]] = {}
    queue = [(0.0, origin.getID(), origin, initial_phase)]
    while queue:
        distance, _, edge, phase = heapq.heappop(queue)
        state = (edge, phase)
        if distance != distances.get(state):
            continue
        if edge is destination and phase > 0:
            path = [edge]
            while state in previous:
                state = previous[state]
                edge = state[0]
                path.append(edge)
            return list(reversed(path))
        for next_edge in edge.getOutgoing():
            next_id = next_edge.getID()
            if next_id in blocked or next_id not in allowed:
                continue
            next_is_mainline = next_id in mainline_edges
            if phase == 0:
                next_phase = 1 if next_is_mainline else 0
            elif next_is_mainline:
                next_phase = 1
            else:
                next_phase = 2
            if phase == 2 and next_is_mainline:
                continue
            next_state = (next_edge, next_phase)
            next_distance = distance + max(next_edge.getLength(), 0.01)
            if next_distance < distances.get(next_state, float("inf")):
                distances[next_state] = next_distance
                previous[next_state] = state
                heapq.heappush(
                    queue, (next_distance, next_edge.getID(), next_edge, next_phase)
                )
    return None


def _directed_breadth_first_path(
    network: Any,
    origin_id: str,
    destination_id: str,
    blocked: set[str],
    allowed: set[str],
    mainline_edges: set[str],
) -> list[Any] | None:
    origin = network.getEdge(origin_id)
    destination = network.getEdge(destination_id)
    if origin is None or destination is None:
        return None
    initial_phase = 1 if origin_id in mainline_edges else 0
    initial_state = (origin, initial_phase)
    previous: dict[tuple[Any, int], tuple[Any, int] | None] = {
        initial_state: None
    }
    queue = deque([initial_state])
    while queue:
        edge, phase = queue.popleft()
        state = (edge, phase)
        if edge is destination and phase > 0:
            path = [edge]
            while previous[state] is not None:
                state = previous[state]
                edge = state[0]
                path.append(edge)
            return list(reversed(path))
        for next_edge in edge.getOutgoing():
            next_id = next_edge.getID()
            if next_id in blocked or next_id not in allowed:
                continue
            next_is_mainline = next_id in mainline_edges
            if phase == 0:
                next_phase = 1 if next_is_mainline else 0
            elif next_is_mainline:
                next_phase = 1
            else:
                next_phase = 2
            if phase == 2 and next_is_mainline:
                continue
            next_state = (next_edge, next_phase)
            if next_state in previous:
                continue
            previous[next_state] = state
            queue.append(next_state)
    return None


def _route_xml(
    routes: list[dict[str, Any]], output: Path, truck_share: float
) -> None:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<routes>',
        '    <vType id="passenger" vClass="passenger" />',
        '    <vType id="truck" vClass="truck" length="12" '
        'minGap="2.5" accel="1.0" decel="4.0" sigma="0.5" '
        'maxSpeed="25" />',
    ]
    for route in routes:
        edges = " ".join(route["edges"])
        passenger_demand = route["demand_veh_h"] * (1.0 - truck_share)
        truck_demand = route["demand_veh_h"] * truck_share
        lines.append(
            f'    <route id="{route["route_id"]}" edges="{edges}" />'
        )
        if passenger_demand > 0:
            lines.append(
                f'    <flow id="{route["flow_id"]}_passenger" type="passenger" '
                f'route="{route["route_id"]}" begin="0" end="3600" '
                f'vehsPerHour="{passenger_demand:.12g}" />'
            )
        if truck_demand > 0:
            lines.append(
                f'    <flow id="{route["flow_id"]}_truck" type="truck" '
                f'route="{route["route_id"]}" begin="0" end="3600" '
                f'vehsPerHour="{truck_demand:.12g}" />'
            )
    lines.extend(["</routes>", ""])
    output.write_text("\n".join(lines), encoding="utf-8")


def build_direction(
    direction: str,
    pairs: pd.DataFrame,
    network: Any,
    output: Path,
    mainline_edges: set[str],
    access_edges: set[str],
    truck_share: float,
    boundary_groups: dict[str, set[str]] | None = None,
    all_boundary_groups: dict[str, dict[str, set[str]]] | None = None,
    ramp_paths: dict[str, dict[str, list[str]]] | None = None,
    all_access_edges: set[str] | None = None,
    all_boundary_edges: set[str] | None = None,
    allowed_edges: set[str] | None = None,
    path_method: str = "shortest_distance",
    directional_mainline_edges: set[str] | None = None,
) -> dict[str, Any]:
    groups_by_direction = all_boundary_groups or BOUNDARY_GROUPS
    groups = boundary_groups or groups_by_direction[direction]
    ramp_paths = ramp_paths or {"origins": {}, "destinations": {}}
    blocked = set()
    for other_direction, other_groups in groups_by_direction.items():
        if other_direction != direction:
            blocked.update(other_groups["origins"])
            blocked.update(other_groups["destinations"])
    configured_boundary_edges = all_boundary_edges or set().union(
        *(
            group["origins"] | group["destinations"]
            for group in groups_by_direction.values()
        )
    )
    if path_method not in {"shortest_distance", "directed_breadth_first"}:
        raise ValueError(f"Unsupported route path method: {path_method}")
    selected_mainline_edges = (
        directional_mainline_edges
        if directional_mainline_edges is not None
        else mainline_edges
    )
    allowed = (
        allowed_edges
        if allowed_edges is not None
        else {
            edge.getID()
            for edge in network.getEdges()
            if edge.getType() in {"highway.motorway", "highway.motorway_link"}
        }
    )
    access_edge_set = all_access_edges or access_edges
    routes = []
    report = []
    for row in pairs.itertuples(index=False):
        origin = str(row.origin_sumo_edge).strip()
        destination = str(row.destination_sumo_edge).strip()
        origin_path = ramp_paths["origins"].get(origin, [origin])
        destination_path = ramp_paths["destinations"].get(
            destination, [destination]
        )
        endpoint_edges = set(origin_path) | set(destination_path)
        route_blocked = (
            blocked
            | (configured_boundary_edges - {origin, destination})
            | (access_edge_set - endpoint_edges - selected_mainline_edges)
        )
        endpoint_mismatch = (
            (boundary_groups is not None or bool(ramp_paths["origins"]))
            and origin not in groups["origins"]
            and origin not in ramp_paths["origins"]
        ) or (
            (boundary_groups is not None or bool(ramp_paths["destinations"]))
            and destination not in groups["destinations"]
            and destination not in ramp_paths["destinations"]
        )
        if endpoint_mismatch:
            path = None
        elif path_method == "directed_breadth_first":
            path = _directed_breadth_first_path(
                network,
                origin,
                destination,
                route_blocked,
                allowed,
                selected_mainline_edges,
            )
        else:
            path = _shortest_path(
                network,
                origin,
                destination,
                route_blocked,
                allowed,
                selected_mainline_edges,
            )
        status = "PASS" if path else "FAIL"
        reason = ""
        edge_ids = [edge.getID() for edge in path] if path else []
        mainline_positions = [
            index
            for index, edge in enumerate(edge_ids)
            if edge in selected_mainline_edges
        ]
        has_ramp_interior = False
        if mainline_positions:
            first_mainline = min(mainline_positions)
            last_mainline = max(mainline_positions)
            has_ramp_interior = any(
                edge not in mainline_edges
                for edge in edge_ids[first_mainline : last_mainline + 1]
            )
        if path and (
            edge_ids[0] != origin
            or edge_ids[-1] != destination
            or edge_ids[: len(origin_path)] != origin_path
            or edge_ids[-len(destination_path) :] != destination_path
            or any(
                edge in blocked
                for edge in edge_ids
            )
            or not mainline_positions
            or has_ramp_interior
        ):
            status = "FAIL"
            reason = "route violates its mapped endpoint or corridor constraints"
        if not path:
            reason = (
                "OD endpoint is not a configured boundary or mapped access edge"
                if endpoint_mismatch
                else "no path under configured mainline/ramp constraints"
            )
        if status == "PASS":
            route_id = f"route_{row.od_id}"
            routes.append(
                {
                    "route_id": route_id,
                    "flow_id": f"flow_{row.od_id}",
                    "edges": edge_ids,
                    "demand_veh_h": float(row.od_demand_veh_h),
                }
            )
        report.append(
            {
                "od_id": row.od_id,
                "direction": direction,
                "origin_sumo_edge": origin,
                "destination_sumo_edge": destination,
                "route_status": status,
                "route_length_m": (
                    sum(edge.getLength() for edge in path) if path else ""
                ),
                "route_edge_count": len(edge_ids),
                "route_edges": " ".join(edge_ids),
                "failure_reason": reason,
                "od_demand_veh_h": float(row.od_demand_veh_h),
            }
        )
    folder = output / direction.lower()
    folder.mkdir(parents=True, exist_ok=True)
    _route_xml(routes, folder / "routes.rou.xml", truck_share)
    pd.DataFrame(report).to_csv(folder / "route_validation_report.csv", index=False)
    failed = [row for row in report if row["route_status"] != "PASS"]
    demand = float(pairs["od_demand_veh_h"].sum())
    routed = sum(route["demand_veh_h"] for route in routes)
    summary = {
        "status": "PASS" if not failed and abs(demand - routed) < 1e-6 else "FAIL",
        "direction": direction,
        "od_pair_count": len(pairs),
        "valid_route_count": len(routes),
        "failed_route_count": len(failed),
        "od_demand_veh_h": demand,
        "routed_demand_veh_h": routed,
        "demand_difference_veh_h": demand - routed,
        "blocked_opposite_boundary_edges": sorted(blocked),
        "blocked_interchange_access_edges": len(access_edges),
        "mainline_edge_count": len(selected_mainline_edges),
        "truck_share": truck_share,
        "path_method": path_method,
    }
    (folder / "route_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def build_from_config(
    project_root: Path,
    config_path: Path,
    run_id: str,
    od_root: Path | None = None,
    output_root: Path | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    config = load_corridor_config(config_path)
    manifest = create_run_manifest(
        run_id,
        config["project"]["id"],
        "Route Agent",
    )
    run_path = run_directory(
        project_root,
        config["outputs"]["runs"],
        run_id,
    )
    output = output_root or (run_path / "routes")
    if not output.is_absolute():
        output = project_root / output
    output = output.resolve()
    try:
        output.relative_to(run_path)
    except ValueError as exc:
        raise ValueError(
            f"Route output must be inside the run directory {run_path}: "
            f"{output}"
        ) from exc
    output.mkdir(parents=True, exist_ok=True)
    network_path = project_root / config["inputs"]["corridor_network"]
    zone_mapping = project_root / config["inputs"]["ramp_mapping"]
    attachment_path = (
        project_root / config["inputs"]["ramp_attachments"]
        if config["inputs"].get("ramp_attachments")
        else None
    )
    od_output = od_root or (run_path / "od")
    if not od_output.is_absolute():
        od_output = project_root / od_output
    truck_share = float(config["simulation"]["truck_share"])
    route_options = config.get("route", {})

    try:
        network = sumolib.net.readNet(str(network_path), withInternal=True)
        ramp_records = _read_ramp_records(zone_mapping, attachment_path)
        access_edges = _read_access_edges(zone_mapping, attachment_path)
        all_access_edges = set().union(*access_edges.values())
        ramp_paths = _build_ramp_paths(network, ramp_records)
        boundary_groups = {
            direction: {
                "origins": set(
                    str(edge)
                    for edge in config["directions"][direction]["origin_edges"]
                ),
                "destinations": set(
                    str(edge)
                    for edge in config["directions"][direction][
                        "destination_edges"
                    ]
                ),
            }
            for direction in enabled_directions(config)
        }
        all_boundary_edges = set().union(
            *(
                groups["origins"] | groups["destinations"]
                for groups in boundary_groups.values()
            )
        )
        corridor_buffer_m = route_options.get("mainline_corridor_buffer_m")
        if corridor_buffer_m is None:
            mainline_edges = {
                edge.getID()
                for edge in network.getEdges()
                if edge.getType() == "highway.motorway"
            }
            allowed_edges = None
        else:
            corridor_sequence = project_root / config["inputs"][
                "corridor_sequence"
            ]
            mainline_edges = _corridor_mainline_edges(
                network,
                corridor_sequence,
                float(corridor_buffer_m),
            )
            allowed_edges = (
                mainline_edges | all_access_edges | all_boundary_edges
            )
        path_method = route_options.get(
            "path_method", "shortest_distance"
        )
        directional_constraints = None
        directional_constraint_artifact_id = None
        directional_constraints_value = config["inputs"].get(
            "directional_route_constraints"
        )
        if path_method == "directed_breadth_first":
            if (
                not isinstance(directional_constraints_value, str)
                or not directional_constraints_value.strip()
            ):
                raise ValueError(
                    "directed_breadth_first requires directional route constraints."
                )
            directional_constraints_path = Path(
                directional_constraints_value
            ).expanduser()
            if not directional_constraints_path.is_absolute():
                directional_constraints_path = (
                    project_root / directional_constraints_path
                )
            directional_constraint_artifact_id, directional_constraints = (
                _read_directional_route_constraints(
                    directional_constraints_path.resolve(strict=True),
                    network,
                    enabled_directions(config),
                    config["project"]["id"],
                )
            )
        summaries = {}
        od_inputs = []
        for direction in enabled_directions(config):
            od_path = od_output / direction.lower() / "od_pairs.csv"
            od_inputs.append(od_path)
            od_pairs = _read_pairs(
                od_path,
                direction,
            )
            direction_mainline_edges = None
            direction_allowed_edges = allowed_edges
            if directional_constraints is not None:
                direction_mainline_edges = directional_constraints[direction][
                    "mainline_edges"
                ]
                direction_allowed_edges = directional_constraints[direction][
                    "allowed_edges"
                ]
                if corridor_buffer_m is not None:
                    direction_mainline_edges &= mainline_edges
                if not direction_mainline_edges:
                    raise ValueError(
                        f"{direction} directional route constraints contain no "
                        "usable mainline edges."
                    )
            summaries[direction] = build_direction(
                direction,
                od_pairs,
                network,
                output,
                mainline_edges,
                access_edges.get(direction, set()),
                truck_share,
                boundary_groups[direction],
                boundary_groups,
                ramp_paths.get(
                    direction, {"origins": {}, "destinations": {}}
                ),
                all_access_edges,
                all_boundary_edges,
                direction_allowed_edges,
                path_method,
                direction_mainline_edges,
            )
            if directional_constraint_artifact_id is not None:
                summaries[direction][
                    "directional_route_constraints_artifact_id"
                ] = directional_constraint_artifact_id

        (output / "route_summary.json").write_text(
            json.dumps(summaries, indent=2) + "\n",
            encoding="utf-8",
        )
        manifest["status"] = (
            "PASS"
            if all(summary["status"] == "PASS" for summary in summaries.values())
            else "CONDITIONAL_PASS"
        )
        manifest["warnings"] = [
            f"{direction} route validation shortfall: "
            f"{summary['demand_difference_veh_h']} veh/h"
            for direction, summary in summaries.items()
            if summary["status"] != "PASS"
        ]
    except Exception as exc:
        manifest["status"] = "FAIL"
        manifest["errors"] = [str(exc)]
        manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
        manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
        manifest_output = project_root / config["outputs"]["runs"] / run_id / "route_agent.json"
        write_run_manifest(manifest, manifest_output)
        raise

    manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
    manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
    manifest["accepted_shortfalls"] = config.get("accepted_shortfalls", {})
    manifest["input_files"] = [
        str(config_path),
        str(network_path),
        str(zone_mapping),
        *(str(path) for path in od_inputs),
    ]
    if attachment_path is not None:
        manifest["input_files"].append(str(attachment_path))
    if route_options.get("mainline_corridor_buffer_m") is not None:
        manifest["input_files"].append(
            str(project_root / config["inputs"]["corridor_sequence"])
        )
    if isinstance(
        config["inputs"].get("directional_route_constraints"), str
    ):
        manifest["input_files"].append(
            str(config["inputs"]["directional_route_constraints"])
        )
    manifest_output = project_root / config["outputs"]["runs"] / run_id / "route_agent.json"
    artifact_manifest = register_run_artifacts(
        project_root,
        config["outputs"]["runs"],
        run_id,
        "Route Agent",
        {"route_summary": output / "route_summary.json"},
    )
    manifest["output_files"] = [
        str(output / "route_summary.json"),
        str(artifact_manifest),
        str(manifest_output),
    ]
    write_run_manifest(manifest, manifest_output)
    write_run_manifest(manifest, manifest_output)
    return summaries


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", type=Path)
    parser.add_argument("--eb-od", type=Path)
    parser.add_argument("--wb-od", type=Path)
    parser.add_argument("--zone-mapping", type=Path)
    parser.add_argument("--od-root", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--run-id", default="20261123_v4_001")
    parser.add_argument(
        "--truck-share",
        type=float,
        default=0.0,
        help="Fraction of each OD flow assigned to trucks.",
    )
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
            args.od_root,
            args.output,
        )
        print(json.dumps(summaries, indent=2))
        return
    required = (
        args.network,
        args.eb_od,
        args.wb_od,
        args.zone_mapping,
        args.output,
    )
    if any(value is None for value in required):
        parser.error(
            "Legacy mode requires --network, --eb-od, --wb-od, "
            "--zone-mapping, and --output"
        )
    if not 0 <= args.truck_share <= 1:
        parser.error("--truck-share must be between 0 and 1")
    network = sumolib.net.readNet(str(args.network), withInternal=True)
    mainline_edges = {
        edge.getID()
        for edge in network.getEdges()
        if edge.getType() == "highway.motorway"
    }
    access_edges = _read_access_edges(args.zone_mapping)
    summaries = {
        "EB": build_direction(
            "EB",
            _read_pairs(args.eb_od, "EB"),
            network,
            args.output,
            mainline_edges,
            access_edges["EB"],
            args.truck_share,
        ),
        "WB": build_direction(
            "WB",
            _read_pairs(args.wb_od, "WB"),
            network,
            args.output,
            mainline_edges,
            access_edges["WB"],
            args.truck_share,
        ),
    }
    (args.output / "route_summary.json").write_text(
        json.dumps(summaries, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summaries, indent=2))


if __name__ == "__main__":
    main()
