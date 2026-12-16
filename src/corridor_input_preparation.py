"""Generate reviewable, execution-scoped inputs for a new freeway corridor."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import geopandas as gpd
import pandas as pd
import yaml
from shapely.geometry import LineString, mapping
from shapely.ops import linemerge, unary_union

from corridor_config import enabled_directions, load_corridor_config


_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_BOUNDARY_DEMAND_FIELDS = ("sumo_edge_id", "direction", "boundary", "roadway_id", "demand_veh_per_hour")
_RAMP_INVENTORY_FIELDS = (
    "direction",
    "ramp_role",
    "gis_fid",
    "roadway_id",
    "along_corridor_m",
    "demand_veh_h",
    "aadt",
    "k_factor",
    "df_factor",
    "ramp_pfc",
    "description_from",
    "description_to",
)
_RAMP_MAPPING_FIELDS = (
    "direction",
    "ramp_role",
    "gis_fid",
    "roadway_id",
    "along_corridor_m",
    "sumo_edge_id",
    "sumo_edge_ids",
    "mapping_status",
    "demand_veh_h",
)


def _project_path(root: Path, value: str, label: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Configured input {label!r} is missing.")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    result = path.resolve(strict=True)
    if not result.is_file():
        raise ValueError(f"Configured input {label!r} is not a file: {result}")
    return result


def _relative_path(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _roadway(value: Any) -> str:
    if pd.isna(value):
        return ""
    return str(value).strip()


def _number(value: Any, label: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be numeric, got {value!r}.") from exc
    if not pd.notna(result):
        raise ValueError(f"{label} must be finite, got {value!r}.")
    return result


def _load_aadt(path: Path) -> gpd.GeoDataFrame:
    data = gpd.read_file(path)
    required = {"ROADWAY", "AADT", "KFCTR", "DFCTR", "BEGIN_POST", "END_POST"}
    missing = required - set(data.columns)
    if missing:
        raise ValueError(f"AADT GIS is missing fields: {sorted(missing)}")
    if data.crs is None or not data.crs.is_projected:
        raise ValueError("AADT GIS must use a projected coordinate reference system.")
    return data


def _build_corridor_sequence(
    config: dict[str, Any],
    aadt: gpd.GeoDataFrame,
    roadway_ids: list[str],
    output: Path,
) -> LineString:
    if not roadway_ids or any(not isinstance(value, str) or not value.strip() for value in roadway_ids):
        raise ValueError("inputs.sequence_roadways must list ordered mainline roadway IDs.")
    selected = aadt[aadt["ROADWAY"].map(_roadway).isin(set(roadway_ids))]
    geometries = [
        geometry
        for geometry in selected.geometry
        if geometry is not None and not geometry.is_empty
    ]
    if not geometries:
        raise ValueError("No AADT line features match inputs.sequence_roadways.")
    merged = linemerge(unary_union(geometries))
    if not isinstance(merged, LineString) or merged.length <= 0:
        raise ValueError(
            "The selected roadway geometries do not form one connected LineString; "
            "revise inputs.sequence_roadways instead of joining disconnected roads."
        )
    direction = next(
        (
            config["directions"][code]
            for code in enabled_directions(config)
            if isinstance(config["directions"].get(code), dict)
        ),
        None,
    )
    if not isinstance(direction, dict):
        raise ValueError("G0 requires an enabled direction to orient the sequence.")
    origin_roadways = direction.get("origin_roadways", [])
    if not isinstance(origin_roadways, list) or not origin_roadways:
        raise ValueError("The first enabled direction requires origin_roadways.")
    positions = []
    for roadway_id in origin_roadways:
        matches = aadt[aadt["ROADWAY"].map(_roadway) == str(roadway_id).strip()]
        for geometry in matches.geometry:
            if geometry is not None and not geometry.is_empty:
                positions.append(merged.project(geometry.centroid))
    if not positions:
        raise ValueError("No first-direction origin roadway geometry can orient the sequence.")
    origin_at_end = min(
        abs(position - merged.length) for position in positions
    ) < min(abs(position) for position in positions)
    origin_order = direction.get("corridor_order", "ascending")
    if origin_order not in {"ascending", "descending"}:
        raise ValueError("The first enabled direction corridor_order is invalid.")
    if origin_at_end == (origin_order == "ascending"):
        merged = LineString(list(merged.coords)[::-1])
    feature = {
        "type": "Feature",
        "properties": {
            "source": "AADT GIS",
            "sequence_roadways": roadway_ids,
            "orientation_direction": next(
                code
                for code in enabled_directions(config)
                if isinstance(config["directions"].get(code), dict)
            ),
            "review_status": "pending",
        },
        "geometry": mapping(merged),
    }
    output.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "name": "corridor_sequence_candidate",
                "crs": {
                    "type": "name",
                    "properties": {"name": aadt.crs.to_string()},
                },
                "features": [feature],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return merged


def _demand_for_direction(
    row: pd.Series,
    direction: str,
    d_factor_direction: str,
) -> float:
    aadt = _number(row["AADT"], "AADT")
    k_factor = _number(row["KFCTR"], "KFCTR")
    d_factor = _number(row["DFCTR"], "DFCTR")
    if not 0 <= d_factor <= 100:
        raise ValueError(f"DFCTR must be between 0 and 100, got {d_factor}.")
    share = d_factor if direction == d_factor_direction else 100 - d_factor
    return aadt * (k_factor / 100) * (share / 100)


def _boundary_features(
    aadt: gpd.GeoDataFrame,
    sequence: LineString,
    roadway_ids: list[str],
    edge_ids: list[str],
    *,
    boundary: str,
    direction: str,
    corridor_order: str,
    d_factor_direction: str,
) -> list[dict[str, Any]]:
    if len(roadway_ids) != len(edge_ids) or not roadway_ids:
        raise ValueError(
            f"{direction} {boundary} roadway IDs and SUMO edges must be non-empty "
            "one-to-one lists."
        )
    if len(set(roadway_ids)) != len(roadway_ids) or len(set(edge_ids)) != len(edge_ids):
        raise ValueError(
            f"{direction} {boundary} roadway IDs and SUMO edges must be unique."
        )
    records: list[dict[str, Any]] = []
    for roadway_id, edge_id in zip(roadway_ids, edge_ids):
        matches = aadt[aadt["ROADWAY"].map(_roadway) == roadway_id]
        if matches.empty:
            raise ValueError(
                f"No AADT feature matches {direction} {boundary} roadway {roadway_id!r}."
            )
        candidates = []
        for index, row in matches.iterrows():
            geometry = row.geometry
            if geometry is None or geometry.is_empty:
                continue
            position = sequence.project(geometry.centroid)
            if boundary == "origin":
                target = 0 if corridor_order == "ascending" else sequence.length
            else:
                target = sequence.length if corridor_order == "ascending" else 0
            candidates.append((abs(position - target), index, row))
        if not candidates:
            raise ValueError(f"AADT roadway {roadway_id!r} has no usable geometry.")
        _, _, selected = min(candidates, key=lambda item: item[0])
        records.append(
            {
                "sumo_edge_id": edge_id,
                "direction": direction,
                "boundary": boundary,
                "roadway_id": roadway_id,
                "demand_veh_per_hour": _demand_for_direction(
                    selected, direction, d_factor_direction
                ),
            }
        )
    return records


def _build_boundary_demand(
    config: dict[str, Any],
    aadt: gpd.GeoDataFrame,
    sequence: LineString,
    output: Path,
) -> None:
    directions = config["directions"]
    enabled = enabled_directions(config)
    data_agent = config.get("data_agent", {})
    if not isinstance(data_agent, dict):
        raise ValueError("data_agent configuration must be a mapping.")
    factor_direction = data_agent.get("direction_factor_direction")
    if not factor_direction:
        factor_direction = "EB" if set(enabled) == {"EB", "WB"} else enabled[0]
    if factor_direction not in enabled:
        raise ValueError("data_agent.direction_factor_direction must be enabled.")
    rows: list[dict[str, Any]] = []
    for direction in enabled:
        definition = directions[direction]
        order = definition.get("corridor_order", "ascending")
        if order not in {"ascending", "descending"}:
            raise ValueError(f"{direction} corridor_order must be ascending or descending.")
        for boundary, roadway_key, edge_key in (
            ("origin", "origin_roadways", "origin_edges"),
            ("destination", "destination_roadways", "destination_edges"),
        ):
            roadways = definition.get(roadway_key, [])
            edges = definition.get(edge_key, [])
            rows.extend(
                _boundary_features(
                    aadt,
                    sequence=sequence,
                    roadway_ids=roadways,
                    edge_ids=edges,
                    boundary=boundary,
                    direction=direction,
                    corridor_order=order,
                    d_factor_direction=factor_direction,
                )
            )
    with output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=_BOUNDARY_DEMAND_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def _classify_ramp(row: pd.Series, freeway_aliases: list[str]) -> tuple[str, str]:
    descriptions = {
        "from": str(row.get("DESC_FRM", "") or "").upper(),
        "to": str(row.get("DESC_TO", "") or "").upper(),
    }
    direction_tokens = ("EB", "WB", "NB", "SB")
    matches: list[tuple[str, str]] = []
    for direction in direction_tokens:
        if not re.search(rf"\b{direction}\b", descriptions["from"] + " " + descriptions["to"]):
            continue
        for alias in freeway_aliases:
            normalized = alias.upper()
            if normalized and normalized in descriptions["to"]:
                matches.append((direction, "ON_RAMP"))
            if normalized and normalized in descriptions["from"]:
                matches.append((direction, "OFF_RAMP"))
    unique = set(matches)
    if len(unique) == 1:
        return next(iter(unique))
    return "REVIEW_REQUIRED", "REVIEW_REQUIRED"


def _build_ramp_candidates(
    config: dict[str, Any],
    aadt: gpd.GeoDataFrame,
    ramp_function: gpd.GeoDataFrame,
    sequence: LineString,
    inventory_path: Path,
    mapping_path: Path,
    review_path: Path,
) -> None:
    required = {"ROADWAY", "PFC"}
    missing = required - set(ramp_function.columns)
    if missing:
        raise ValueError(f"Ramp-function GIS is missing fields: {sorted(missing)}")
    ramp_roadways = set(ramp_function["ROADWAY"].map(_roadway))
    network = config.get("network", {})
    aliases = network.get("freeway_aliases", []) if isinstance(network, dict) else []
    if not isinstance(aliases, list):
        raise ValueError("network.freeway_aliases must be a list.")
    if isinstance(network, dict) and isinstance(network.get("freeway_name"), str):
        aliases = [network["freeway_name"], *aliases]
    if not aliases:
        project_name = config.get("project", {}).get("name", "")
        aliases = [project_name] if isinstance(project_name, str) else []
    aliases = [value.strip() for value in aliases if isinstance(value, str) and value.strip()]
    enabled = set(enabled_directions(config))
    directions = config["directions"]
    ramp_rows: list[dict[str, Any]] = []
    review_rows: list[dict[str, Any]] = []
    for _, row in aadt.iterrows():
        roadway_id = _roadway(row["ROADWAY"])
        if roadway_id not in ramp_roadways:
            continue
        geometry = row.geometry
        if geometry is None or geometry.is_empty:
            continue
        position = sequence.project(geometry.centroid)
        if not 0 < position < sequence.length:
            continue
        direction, role = _classify_ramp(row, aliases)
        if direction in enabled:
            direction_config = directions[direction]
            boundary_roadways = set(direction_config.get("origin_roadways", []))
            boundary_roadways.update(direction_config.get("destination_roadways", []))
            if roadway_id in boundary_roadways:
                continue
        elif direction != "REVIEW_REQUIRED":
            direction, role = "REVIEW_REQUIRED", "REVIEW_REQUIRED"
        source = ramp_function[ramp_function["ROADWAY"].map(_roadway) == roadway_id]
        pfc = str(source.iloc[0]["PFC"]) if not source.empty else ""
        demand = _number(row["AADT"], "AADT") * (
            _number(row["KFCTR"], "KFCTR") / 100
        ) * (_number(row["DFCTR"], "DFCTR") / 100)
        record = {
            "direction": direction,
            "ramp_role": role,
            "gis_fid": (
                f"{roadway_id}:{row.get('BEGIN_POST', '')}:{row.get('END_POST', '')}"
            ),
            "roadway_id": roadway_id,
            "along_corridor_m": position,
            "demand_veh_h": demand,
            "aadt": row["AADT"],
            "k_factor": row["KFCTR"],
            "df_factor": row["DFCTR"],
            "ramp_pfc": pfc,
            "description_from": row.get("DESC_FRM", ""),
            "description_to": row.get("DESC_TO", ""),
        }
        if direction == "REVIEW_REQUIRED":
            review_rows.append(record)
        ramp_rows.append(record)
    with inventory_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=_RAMP_INVENTORY_FIELDS)
        writer.writeheader()
        writer.writerows(ramp_rows)
    mapping_rows = [
        {
            "direction": row["direction"],
            "ramp_role": row["ramp_role"],
            "gis_fid": row["gis_fid"],
            "roadway_id": row["roadway_id"],
            "along_corridor_m": row["along_corridor_m"],
            "sumo_edge_id": "",
            "sumo_edge_ids": "",
            "mapping_status": "unmapped",
            "demand_veh_h": row["demand_veh_h"],
        }
        for row in ramp_rows
    ]
    with mapping_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=_RAMP_MAPPING_FIELDS)
        writer.writeheader()
        writer.writerows(mapping_rows)
    with review_path.open("w", encoding="utf-8", newline="") as stream:
        fields = (*_RAMP_INVENTORY_FIELDS, "resolution", "review_notes")
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in review_rows:
            writer.writerow({**row, "resolution": "", "review_notes": ""})


def _build_interchange_inventory(
    sequence: LineString,
    interchange_path: Path,
    output: Path,
) -> None:
    data = gpd.read_file(interchange_path)
    required = {"ROADWAY", "EXIT_NO", "INTERCHG_T", "BEGIN_POST"}
    missing = required - set(data.columns)
    if missing:
        raise ValueError(f"Interchange GIS is missing fields: {sorted(missing)}")
    rows = []
    for _, row in data.iterrows():
        geometry = row.geometry
        if geometry is None or geometry.is_empty:
            continue
        position = sequence.project(geometry)
        distance = sequence.distance(geometry)
        if 0 < position < sequence.length and distance <= 5000:
            rows.append(
                {
                    "roadway_id": _roadway(row["ROADWAY"]),
                    "exit_no": row["EXIT_NO"],
                    "interchange_type": row["INTERCHG_T"],
                    "begin_post": row["BEGIN_POST"],
                    "along_corridor_m": position,
                    "sequence_distance_m": distance,
                }
            )
    with output.open("w", encoding="utf-8", newline="") as stream:
        fields = (
            "roadway_id",
            "exit_no",
            "interchange_type",
            "begin_post",
            "along_corridor_m",
            "sequence_distance_m",
        )
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def generate_corridor_inputs(
    project_root: str | Path,
    config_path: str | Path,
    run_id: str,
    prepared_config_path: str | Path,
) -> dict[str, Any]:
    root = Path(project_root).expanduser().resolve(strict=True)
    source_config_path = Path(config_path).expanduser()
    if not source_config_path.is_absolute():
        source_config_path = root / source_config_path
    source_config_path = source_config_path.resolve(strict=True)
    config = load_corridor_config(source_config_path)
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("run_id may contain only letters, numbers, underscores, and hyphens.")
    target_config = Path(prepared_config_path).expanduser()
    if not target_config.is_absolute():
        target_config = root / target_config
    target_config = target_config.resolve()
    try:
        target_config.relative_to(root)
    except ValueError as exc:
        raise ValueError("Prepared config must remain inside the project root.") from exc
    if target_config.exists():
        raise FileExistsError(f"Prepared config already exists: {target_config}")
    target_config.parent.mkdir(parents=True, exist_ok=True)
    inputs = config.get("inputs")
    if not isinstance(inputs, dict):
        raise ValueError("Corridor configuration inputs must be a mapping.")
    raw_keys = (
        "gis_aadt",
        "gis_truck_volume",
        "gis_ramp_function",
        "gis_interchanges",
        "source_network",
    )
    raw_sources = {
        key: _project_path(root, inputs.get(key), key)
        for key in raw_keys
    }
    for key, path in raw_sources.items():
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"G0 raw input {key!r} must remain inside the project root.") from exc
    aadt = _load_aadt(raw_sources["gis_aadt"])
    truck = gpd.read_file(raw_sources["gis_truck_volume"])
    if truck.crs != aadt.crs:
        raise ValueError("Truck-volume and AADT GIS must use the same CRS.")
    ramp_function = gpd.read_file(raw_sources["gis_ramp_function"])
    if ramp_function.crs != aadt.crs:
        raise ValueError("Ramp-function and AADT GIS must use the same CRS.")
    interchange_data = gpd.read_file(raw_sources["gis_interchanges"])
    if interchange_data.crs != aadt.crs:
        raise ValueError("Interchange and AADT GIS must use the same CRS.")

    outputs = config.get("outputs", {})
    runs_value = outputs.get("runs", "runs") if isinstance(outputs, dict) else None
    if not isinstance(runs_value, str) or not runs_value.strip():
        raise ValueError("outputs.runs must be a project-relative path.")
    runs_relative = Path(runs_value).expanduser()
    if runs_relative.is_absolute() or ".." in runs_relative.parts:
        raise ValueError("outputs.runs must remain inside the project root.")
    runs_root = (root / runs_relative).resolve()
    stage_root = (runs_root / run_id / "G0").resolve()
    try:
        stage_root.relative_to(root)
    except ValueError as exc:
        raise ValueError("G0 output directory must remain inside the project root.") from exc
    if stage_root.exists():
        raise FileExistsError(f"G0 output already exists: {stage_root}")
    candidates = stage_root / "candidates"
    candidates.mkdir(parents=True)

    sequence_path = candidates / "corridor_sequence.geojson"
    sequence = _build_corridor_sequence(
        config,
        aadt,
        inputs.get("sequence_roadways", []),
        sequence_path,
    )
    boundary_path = candidates / "boundary_demand.csv"
    _build_boundary_demand(config, aadt, sequence, boundary_path)
    ramp_inventory_path = candidates / "ramp_inventory.csv"
    ramp_mapping_path = candidates / "ramp_mapping.csv"
    ramp_review_path = candidates / "ramp_review_candidates.csv"
    _build_ramp_candidates(
        config,
        aadt,
        ramp_function,
        sequence,
        ramp_inventory_path,
        ramp_mapping_path,
        ramp_review_path,
    )
    interchange_inventory_path = candidates / "interchange_inventory.csv"
    _build_interchange_inventory(
        sequence,
        raw_sources["gis_interchanges"],
        interchange_inventory_path,
    )

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from experiments.i4_corridor.network_agent import build_network

    network_dir = candidates / "network"
    network_summary = build_network(
        raw_sources["source_network"],
        sequence_path,
        network_dir,
        str(config.get("network", {}).get("netconvert_executable", "netconvert")),
    )
    network_candidate = network_dir / "network_buffered.net.xml"
    if not network_candidate.is_file():
        raise FileNotFoundError(f"Network Agent did not produce {network_candidate}.")

    outputs = {
        "corridor_sequence": sequence_path,
        "corridor_network": network_candidate,
        "boundary_demand": boundary_path,
        "ramp_inventory": ramp_inventory_path,
        "ramp_mapping": ramp_mapping_path,
        "interchange_inventory": interchange_inventory_path,
        "ramp_review_candidates": ramp_review_path,
    }
    manifest_path = stage_root / "preparation_manifest.json"
    manifest = {
        "schema_version": 1,
        "status": "PENDING_REVIEW",
        "corridor_id": config["project"]["id"],
        "run_id": run_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "raw_inputs": {
            key: {
                "path": _relative_path(root, path),
                "sha256": _sha256(path),
            }
            for key, path in raw_sources.items()
        },
        "generated_outputs": {
            key: {
                "path": _relative_path(root, path),
                "sha256": _sha256(path),
            }
            for key, path in outputs.items()
        },
        "network_summary": network_summary,
        "review_required": [
            "Verify corridor_sequence.geojson follows the intended freeway mainline.",
            "Review the generated network in NetEdit before accepting it as a baseline.",
            "Resolve ramp_review_candidates.csv; complete ramp_mapping.csv using verified SUMO paths.",
            "Review boundary demand and interchange inventory against source GIS.",
        ],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    prepared = yaml.safe_load(yaml.safe_dump(config, sort_keys=False))
    prepared_inputs = prepared.setdefault("inputs", {})
    for key, path in outputs.items():
        if key != "ramp_review_candidates":
            prepared_inputs[key] = _relative_path(root, path)
    prepared_inputs["preparation_manifest"] = _relative_path(root, manifest_path)
    prepared["preparation"] = {
        "required": True,
        "run_id": run_id,
        "status": "pending_review",
    }
    prepared.pop("baseline_acceptance", None)
    with target_config.open("x", encoding="utf-8", newline="\n") as stream:
        yaml.safe_dump(prepared, stream, sort_keys=False, allow_unicode=True)
    return {
        **manifest,
        "manifest_path": _relative_path(root, manifest_path),
        "prepared_config": _relative_path(root, target_config),
    }


def accept_network_candidate(
    project_root: str | Path,
    config_path: str | Path,
    run_id: str,
    reviewer: str,
    notes: str,
    accepted_config_path: str | Path,
    expected_output_sha256: dict[str, str] | None = None,
) -> dict[str, Any]:
    root = Path(project_root).expanduser().resolve(strict=True)
    source_config_path = Path(config_path).expanduser()
    if not source_config_path.is_absolute():
        source_config_path = root / source_config_path
    source_config_path = source_config_path.resolve(strict=True)
    config = load_corridor_config(source_config_path)
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("run_id may contain only letters, numbers, underscores, and hyphens.")
    if not reviewer.strip() or not notes.strip():
        raise ValueError("Network acceptance requires a reviewer and review notes.")
    inputs = config["inputs"]
    network_path = _project_path(root, inputs.get("corridor_network"), "corridor_network")
    manifest_path = _project_path(
        root, inputs.get("preparation_manifest"), "preparation_manifest"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    network_record = manifest.get("generated_outputs", {}).get("corridor_network")
    if (
        manifest.get("status") != "PENDING_REVIEW"
        or manifest.get("corridor_id") != config["project"]["id"]
        or manifest.get("run_id") != run_id
        or not isinstance(network_record, dict)
        or _project_path(root, network_record.get("path"), "manifest network")
        != network_path
    ):
        raise ValueError("G0 manifest does not match this corridor network candidate.")
    target_config = Path(accepted_config_path).expanduser()
    if not target_config.is_absolute():
        target_config = root / target_config
    target_config = target_config.resolve()
    try:
        target_config.relative_to(root)
    except ValueError as exc:
        raise ValueError("Accepted config must remain inside the project root.") from exc
    if target_config.exists():
        raise FileExistsError(f"Accepted config already exists: {target_config}")
    target_config.parent.mkdir(parents=True, exist_ok=True)
    raw_inputs = manifest.get("raw_inputs")
    if not isinstance(raw_inputs, dict):
        raise ValueError("G0 manifest does not contain raw-input checksums.")
    for key, record in raw_inputs.items():
        if not isinstance(record, dict):
            raise ValueError(f"G0 raw-input record {key!r} is invalid.")
        raw_path = _project_path(root, record.get("path"), f"G0 raw input {key}")
        if _sha256(raw_path) != record.get("sha256"):
            raise ValueError(f"G0 raw input {key!r} changed after generation.")
    acceptance_path = manifest_path.parent / "network_baseline_acceptance.json"
    network_hash = _sha256(network_path)
    generated_outputs = manifest.get("generated_outputs")
    if not isinstance(generated_outputs, dict) or not generated_outputs:
        raise ValueError("G0 manifest does not contain generated output records.")
    reviewed_hashes: dict[str, str] = {}
    for key, record in generated_outputs.items():
        if not isinstance(record, dict):
            raise ValueError(f"G0 generated output record {key!r} is invalid.")
        output_path = _project_path(root, record.get("path"), f"G0 output {key}")
        reviewed_hashes[key] = _sha256(output_path)
    if expected_output_sha256 is not None and reviewed_hashes != expected_output_sha256:
        raise ValueError(
            "G0 candidate files changed after review; refresh the candidate checksums "
            "and review them again before accepting."
        )
    review_path = manifest_path.parent / "preparation_acceptance.json"
    review = {
        "schema_version": 1,
        "corridor_id": config["project"]["id"],
        "run_id": manifest["run_id"],
        "review_scope": "G0_corridor_inputs",
        "decision": "accept",
        "reviewer": reviewer.strip(),
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "review_notes": notes.strip(),
        "raw_input_sha256": {
            key: record["sha256"]
            for key, record in manifest["raw_inputs"].items()
        },
        "generated_output_sha256": reviewed_hashes,
    }
    with review_path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(review, stream, indent=2)
        stream.write("\n")
    acceptance = {
        "schema_version": 1,
        "run_id": manifest["run_id"],
        "project_id": config["project"]["id"],
        "acceptance_status": "accepted",
        "accepted_by_user": True,
        "acceptance_scope": "network baseline only",
        "baseline_network": _relative_path(root, network_path),
        "baseline_network_sha256": network_hash,
        "accepted_at": datetime.now(timezone.utc).isoformat(),
        "reviewer": reviewer.strip(),
        "review_notes": notes.strip(),
        "preparation_review": _relative_path(root, review_path),
    }
    with acceptance_path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(acceptance, stream, indent=2)
        stream.write("\n")
    accepted = yaml.safe_load(yaml.safe_dump(config, sort_keys=False))
    accepted["baseline_acceptance"] = {
        "run_id": manifest["run_id"],
        "status": "ACCEPTED",
        "acceptance_record": _relative_path(root, acceptance_path),
    }
    accepted.setdefault("inputs", {})["preparation_acceptance"] = _relative_path(
        root, review_path
    )
    accepted.setdefault("preparation", {})["status"] = "accepted"
    with target_config.open("x", encoding="utf-8", newline="\n") as stream:
        yaml.safe_dump(accepted, stream, sort_keys=False, allow_unicode=True)
    return acceptance


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--prepared-config", type=Path)
    parser.add_argument("--accept-network", action="store_true")
    parser.add_argument("--reviewer")
    parser.add_argument("--review-notes")
    parser.add_argument("--accepted-config", type=Path)
    parser.add_argument("--expected-output-sha256-json")
    args = parser.parse_args()

    root = args.project_root.expanduser().resolve()
    if args.accept_network:
        if args.prepared_config or not args.reviewer or not args.review_notes or not args.accepted_config:
            parser.error("--accept-network requires --reviewer, --review-notes, and --accepted-config.")
        expected_output_sha256 = None
        if args.expected_output_sha256_json:
            try:
                expected_output_sha256 = json.loads(args.expected_output_sha256_json)
            except json.JSONDecodeError as exc:
                parser.error(f"--expected-output-sha256-json must be valid JSON: {exc}")
            if (
                not isinstance(expected_output_sha256, dict)
                or not all(
                    isinstance(key, str)
                    and isinstance(value, str)
                    and re.fullmatch(r"[a-f0-9]{64}", value)
                    for key, value in expected_output_sha256.items()
                )
            ):
                parser.error(
                    "--expected-output-sha256-json must map output names to SHA-256 digests."
                )
        report = accept_network_candidate(
            root,
            args.config,
            args.run_id,
            args.reviewer,
            args.review_notes,
            args.accepted_config,
            expected_output_sha256,
        )
    else:
        if not args.prepared_config:
            parser.error("Generation requires --prepared-config.")
        if args.reviewer or args.review_notes or args.accepted_config:
            parser.error("Network acceptance arguments require --accept-network.")
        if args.expected_output_sha256_json:
            parser.error("--expected-output-sha256-json requires --accept-network.")
        report = generate_corridor_inputs(
            root,
            args.config,
            args.run_id,
            args.prepared_config,
        )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
