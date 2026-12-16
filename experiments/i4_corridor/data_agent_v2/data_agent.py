"""Build direction-specific traffic data from corridor configuration."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import geopandas as gpd
import pandas as pd
from shapely.geometry import LineString

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from corridor_config import enabled_directions, load_corridor_config
from run_manifest import create_run_manifest, write_run_manifest


BOUNDARY_IDS = {
    "EB": {"origin": {"10320182", "10190007"}, "destination": {"75280000", "75470138"}},
    "WB": {"origin": {"75470143", "75280000"}, "destination": {"10190451", "10190008"}},
}
START_EXIT = {"045A", "045B"}
END_EXIT = "077"


def _text(value: Any) -> str:
    return "" if pd.isna(value) else str(value).strip().upper()


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if pd.notna(result) else None


def _load_sequence(path: Path) -> tuple[LineString, float]:
    sequence = gpd.read_file(path)
    if sequence.empty or sequence.geometry.iloc[0] is None:
        raise ValueError("Configured corridor sequence is empty")
    geometry = sequence.geometry.iloc[0]
    if not isinstance(geometry, LineString):
        raise ValueError("Configured corridor sequence must contain a LineString")
    return geometry, geometry.length


def _select_aadt(
    aadt: gpd.GeoDataFrame,
    sequence: LineString,
    length: float,
    allowed_roadways: set[str] | None = None,
) -> gpd.GeoDataFrame:
    required = {"ROADWAY", "BEGIN_POST", "END_POST", "AADT", "KFCTR", "DFCTR"}
    missing = required - set(aadt.columns)
    if missing:
        raise ValueError(f"aadt.shp is missing required fields: {sorted(missing)}")
    rows: list[dict[str, Any]] = []
    for _, row in aadt.iterrows():
        if allowed_roadways is not None:
            if _text(row["ROADWAY"]) not in allowed_roadways:
                continue
        geometry = row.geometry
        if geometry is None:
            continue
        position = sequence.project(geometry.centroid)
        if position < 0 or position > length:
            continue
        record = row.to_dict()
        record["corridor_position_m"] = position
        record["sequence_distance_m"] = sequence.distance(geometry.centroid)
        rows.append(record)
    selected = gpd.GeoDataFrame(rows, geometry="geometry", crs=aadt.crs)
    if selected.empty:
        raise ValueError("No AADT records matched the configured corridor sequence")
    selected = selected[selected["sequence_distance_m"] <= 2000].copy()
    if selected.empty:
        raise ValueError("No AADT records passed the 2,000 m sequence-distance check")
    return selected


def _match_truck(
    selected: gpd.GeoDataFrame, truck: gpd.GeoDataFrame
) -> tuple[gpd.GeoDataFrame, int]:
    required = {"ROADWAY", "BEGIN_POST", "END_POST", "TruckAADT"}
    missing = required - set(truck.columns)
    if missing:
        raise ValueError(f"truck_volume.shp is missing required fields: {sorted(missing)}")
    lookup: dict[tuple[str, float, float], float] = {}
    for _, row in truck.iterrows():
        roadway = _text(row["ROADWAY"])
        begin, end, value = _number(row["BEGIN_POST"]), _number(row["END_POST"]), _number(row["TruckAADT"])
        if roadway and begin is not None and end is not None and value is not None:
            lookup[(roadway, begin, end)] = value
    unmatched = 0
    values: list[float | None] = []
    for _, row in selected.iterrows():
        key = (_text(row["ROADWAY"]), _number(row["BEGIN_POST"]), _number(row["END_POST"]))
        value = lookup.get(key)
        if value is None:
            unmatched += 1
        values.append(value)
    selected = selected.copy()
    selected["truck_aadt"] = values
    selected["truck_match_status"] = selected["truck_aadt"].notna().map(
        {True: "matched", False: "unmatched"}
    )
    return selected, unmatched


def _demand_table(
    selected: gpd.GeoDataFrame,
    direction: str,
    directional_pair: tuple[str, str] | None = None,
) -> pd.DataFrame:
    output: list[dict[str, Any]] = []
    if directional_pair is None and direction in {"EB", "WB"}:
        directional_pair = ("EB", "WB")
    for _, row in selected.iterrows():
        aadt = _number(row["AADT"])
        k = _number(row["KFCTR"])
        df = _number(row["DFCTR"])
        truck = _number(row["truck_aadt"])
        if aadt is None or k is None or df is None:
            raise ValueError("AADT, KFCTR, and DFCTR must be numeric for every selected segment")
        eb = aadt * (k / 100) * (df / 100)
        wb = aadt * (k / 100) * ((100 - df) / 100)
        if directional_pair == ("EB", "WB"):
            demand_fields = ("eb_ddhv", "wb_ddhv")
            formula = (
                "EB: AADT * (KFCTR/100) * (DFCTR/100); "
                "WB: AADT * (KFCTR/100) * ((100-DFCTR)/100)"
            )
        elif directional_pair is not None:
            demand_fields = (
                f"{directional_pair[0].lower()}_ddhv",
                f"{directional_pair[1].lower()}_ddhv",
            )
            formula = (
                f"{directional_pair[0]}: AADT * (KFCTR/100) * (DFCTR/100); "
                f"{directional_pair[1]}: AADT * (KFCTR/100) * ((100-DFCTR)/100)"
            )
        else:
            demand_fields = ("d_factor_ddhv", "complement_ddhv")
            formula = (
                "D-factor: AADT * (KFCTR/100) * (DFCTR/100); "
                "complement: AADT * (KFCTR/100) * ((100-DFCTR)/100)"
            )
        record = {
            "direction": direction,
            "roadway_id": _text(row["ROADWAY"]),
            "begin_post": _number(row["BEGIN_POST"]),
            "end_post": _number(row["END_POST"]),
            "corridor_position_m": row["corridor_position_m"],
            "aadt": aadt,
            "truck_aadt": truck,
            "truck_percentage": None if truck is None or aadt == 0 else truck / aadt,
            "k_factor": k,
            "df_factor": df,
            "demand_formula": formula,
            "d_factor_direction": (
                directional_pair[0] if directional_pair is not None else None
            ),
            "complement_direction": (
                directional_pair[1] if directional_pair is not None else None
            ),
            "truck_match_status": row["truck_match_status"],
        }
        record[demand_fields[0]] = eb
        record[demand_fields[1]] = wb
        output.append(record)
    return pd.DataFrame(output)


def _directional_demand_pair(
    config: dict[str, Any], directions: list[str]
) -> tuple[str, str] | None:
    data_agent_config = config.get("data_agent", {})
    if not isinstance(data_agent_config, dict):
        raise ValueError("data_agent configuration must be a mapping")
    factor_direction = data_agent_config.get("direction_factor_direction")
    if factor_direction is None and set(directions) == {"EB", "WB"}:
        return "EB", "WB"
    if factor_direction is None:
        return None
    if not isinstance(factor_direction, str):
        raise ValueError(
            "data_agent.direction_factor_direction must be a direction name"
        )
    if factor_direction not in directions:
        raise ValueError(
            "data_agent.direction_factor_direction must be an enabled direction"
        )
    complement_directions = [
        direction for direction in directions if direction != factor_direction
    ]
    if len(complement_directions) != 1:
        raise ValueError(
            "D-factor mapping requires exactly two enabled directions"
        )
    return factor_direction, complement_directions[0]


def _write_geojson(data: gpd.GeoDataFrame, path: Path) -> None:
    data.to_file(path, driver="GeoJSON")


def _write_csv(data: pd.DataFrame, path: Path) -> None:
    data.to_csv(path, index=False, encoding="utf-8")


def _validate(
    direction: str,
    inventory: pd.DataFrame,
    demand: pd.DataFrame,
    sequence_length: float,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    demand_fields = [field for field in demand.columns if field.endswith("_ddhv")]
    checks.append({"check": "direction", "status": "PASS", "details": direction})
    checks.append(
        {
            "check": "within_connected_sequence",
            "status": "PASS"
            if inventory["corridor_position_m"].between(0, sequence_length).all()
            else "FAIL",
            "details": "All selected records have a valid corridor position",
        }
    )
    checks.append(
        {
            "check": "directional_demand_fields_present",
            "status": "PASS" if len(demand_fields) == 2 else "FAIL",
            "details": f"Directional demand fields are present: {demand_fields}",
        }
    )
    mapping_configured = not {
        "d_factor_ddhv",
        "complement_ddhv",
    }.issubset(demand.columns)
    checks.append(
        {
            "check": "directional_demand_mapping",
            "status": "PASS"
            if mapping_configured
            else "CONDITIONAL_PASS",
            "details": (
                "DFCTR and its complement map to configured direction fields"
                if mapping_configured
                else (
                    "DFCTR and its complement are preserved generically; "
                    "the compass-direction mapping is not configured"
                )
            ),
        }
    )
    checks.append(
        {
            "check": "non_negative_values",
            "status": "PASS"
            if (demand[["aadt", *demand_fields]].fillna(-1) >= 0).all().all()
            else "FAIL",
            "details": "AADT and directional demand values are non-negative",
        }
    )
    checks.append(
        {
            "check": "factor_percentages",
            "status": "PASS"
            if demand["k_factor"].between(0, 100).all()
            and demand["df_factor"].between(0, 100).all()
            else "FAIL",
            "details": "KFCTR and DFCTR are percentage-valued source fields",
        }
    )
    unmatched = int((inventory["truck_match_status"] == "unmatched").sum())
    checks.append(
        {
            "check": "truck_join",
            "status": "PASS" if unmatched == 0 else "FAIL",
            "details": f"{unmatched} unmatched truck records",
        }
    )
    return checks


def _build_direction(
    direction: str,
    aadt: gpd.GeoDataFrame,
    truck: gpd.GeoDataFrame,
    sequence: LineString,
    sequence_length: float,
    output: Path,
    allowed_roadways: set[str] | None = None,
    directional_pair: tuple[str, str] | None = None,
) -> dict[str, Any]:
    selected = _select_aadt(aadt, sequence, sequence_length, allowed_roadways)
    selected["direction"] = direction
    selected, unmatched = _match_truck(selected, truck)
    if selected.empty:
        raise ValueError(f"No {direction} AADT records remained after direction filtering")
    effective_pair = directional_pair
    if effective_pair is None and direction in {"EB", "WB"}:
        effective_pair = ("EB", "WB")
    demand = _demand_table(selected, direction, effective_pair)
    inventory = selected.drop(columns=["geometry"]).copy()
    inventory["roadway_id"] = inventory["ROADWAY"].map(_text)
    checks = _validate(direction, inventory, demand, sequence_length)
    has_failure = any(check["status"] == "FAIL" for check in checks)
    has_limitation = any(
        check["status"] == "CONDITIONAL_PASS" for check in checks
    )
    demand_fields = [field for field in demand.columns if field.endswith("_ddhv")]
    folder = output / direction.lower()
    folder.mkdir(parents=True, exist_ok=True)
    _write_geojson(gpd.GeoDataFrame(selected, geometry="geometry", crs=aadt.crs), folder / "selected_segments.geojson")
    corridor_geometry = gpd.GeoDataFrame(
        [{"direction": direction, "sequence_length_m": sequence_length}],
        geometry=[sequence],
        crs=aadt.crs,
    )
    _write_geojson(corridor_geometry, folder / "corridor_geometry.geojson")
    _write_csv(inventory, folder / "corridor_inventory.csv")
    _write_csv(inventory[[c for c in inventory.columns if c in {"ROADWAY", "DESC_FRM", "DESC_TO", "BEGIN_POST", "END_POST", "AADT", "KFCTR", "DFCTR", "direction", "corridor_position_m"}]], folder / "corridor_aadt.csv")
    _write_csv(inventory[[c for c in inventory.columns if c in {"ROADWAY", "BEGIN_POST", "END_POST", "truck_aadt", "truck_match_status", "direction"}]], folder / "corridor_truck.csv")
    _write_csv(demand, folder / "corridor_demand.csv")
    pd.DataFrame(checks).to_csv(folder / "data_validation_report.csv", index=False)
    summary = {
        "status": (
            "FAIL" if has_failure else "CONDITIONAL_PASS" if has_limitation else "PASS"
        ),
        "direction": direction,
        "configured_direction": direction,
        "boundary_source": "legacy corridor boundary input",
        "segment_inventory_note": (
            "Directional demand fields represent the DFCTR split and complement; "
            "the configured mapping is recorded separately."
        ),
        "sequence_roadways": sorted(
            allowed_roadways or {_text(value) for value in selected["ROADWAY"]}
        ),
        "directional_demand_fields": demand_fields,
        "directional_demand_mapping_status": (
            "PASS"
            if not {"d_factor_ddhv", "complement_ddhv"}.issubset(demand.columns)
            else "CONDITIONAL_PASS"
        ),
        "directional_demand_mapping": (
            {
                "d_factor_direction": effective_pair[0],
                "complement_direction": effective_pair[1],
            }
            if effective_pair is not None
            else None
        ),
        "selected_segment_count": len(selected),
        "unmatched_truck_count": unmatched,
        "aadt_total": float(demand["aadt"].sum()),
        "truck_aadt_total": float(demand["truck_aadt"].fillna(0).sum()),
        "directional_demand_totals_veh_h": {
            field: float(demand[field].sum()) for field in demand_fields
        },
        "validation_status": checks,
    }
    for field in ("eb_ddhv", "wb_ddhv"):
        if field in demand:
            summary[f"{field}_total"] = float(demand[field].sum())
    (folder / "corridor_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def build_from_config(
    project_root: Path,
    config_path: Path,
    run_id: str,
) -> dict[str, Any]:
    started = time.monotonic()
    config = load_corridor_config(config_path)
    manifest = create_run_manifest(
        run_id,
        config["project"]["id"],
        "Data Agent",
    )
    manifest["accepted_shortfalls"] = config.get("accepted_shortfalls", {})

    try:
        inputs = config["inputs"]
        aadt_path = project_root / inputs["gis_aadt"]
        truck_path = project_root / inputs["gis_truck_volume"]
        sequence_path = project_root / inputs["corridor_sequence"]
        output = project_root / config["outputs"]["data_agent"]

        for required_path in (aadt_path, truck_path, sequence_path):
            if not required_path.exists():
                raise FileNotFoundError(f"Required input not found: {required_path}")

        sequence, length = _load_sequence(sequence_path)
        aadt = gpd.read_file(aadt_path)
        truck = gpd.read_file(truck_path)
        enabled = enabled_directions(config)
        allowed_roadways = {
            str(value).strip()
            for value in inputs.get("sequence_roadways", [])
        } or None
        directional_pair = _directional_demand_pair(config, enabled)
        summaries = {
            direction: _build_direction(
                direction,
                aadt,
                truck,
                sequence,
                length,
                output,
                allowed_roadways,
                directional_pair,
            )
            for direction in enabled
        }
        config_source = config_path.resolve()
        try:
            boundary_source = config_source.relative_to(project_root.resolve()).as_posix()
        except ValueError:
            boundary_source = str(config_source)
        for summary_direction, summary in summaries.items():
            direction_config = config["directions"][summary_direction]
            summary["boundary_source"] = boundary_source
            summary["origin_boundary"] = direction_config["origin_boundary"]
            summary["destination_boundary"] = direction_config["destination_boundary"]
            folder = output / summary_direction.lower()
            (folder / "corridor_summary.json").write_text(
                json.dumps(summary, indent=2) + "\n",
                encoding="utf-8",
            )

        (output / "data_agent_summary.json").write_text(
            json.dumps(summaries, indent=2) + "\n",
            encoding="utf-8",
        )
        failed_directions = [
            direction
            for direction, summary in summaries.items()
            if summary["status"] == "FAIL"
        ]
        conditional_directions = [
            direction
            for direction, summary in summaries.items()
            if summary["status"] == "CONDITIONAL_PASS"
        ]
        manifest["status"] = (
            "FAIL"
            if failed_directions
            else "CONDITIONAL_PASS"
            if conditional_directions
            else "PASS"
        )
        manifest["errors"] = [
            f"{direction}: data validation failed"
            for direction in failed_directions
        ]
        manifest["warnings"] = [
            (
                f"{direction}: DFCTR demand and its complement are not assigned "
                "to configured compass directions"
            )
            for direction in conditional_directions
        ]
    except Exception as exc:
        manifest["status"] = "FAIL"
        manifest["errors"] = [str(exc)]
        manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
        manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
        manifest_output = project_root / config["outputs"]["runs"] / run_id / "data_agent.json"
        write_run_manifest(manifest, manifest_output)
        raise

    manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
    manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
    manifest["input_files"] = [
        str(config_path),
        str(project_root / config["inputs"]["gis_aadt"]),
        str(project_root / config["inputs"]["gis_truck_volume"]),
        str(project_root / config["inputs"]["corridor_sequence"]),
    ]
    manifest_output = project_root / config["outputs"]["runs"] / run_id / "data_agent.json"
    manifest["output_files"] = [
        str(output / "data_agent_summary.json"),
        str(manifest_output),
    ]
    write_run_manifest(manifest, manifest_output)
    write_run_manifest(manifest, manifest_output)
    return summaries


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boundary", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--run-id", default="20261123_v4_001")
    parser.add_argument("--interstates", type=Path)
    parser.add_argument("--aadt", type=Path)
    parser.add_argument("--truck", type=Path)
    parser.add_argument("--interchanges", type=Path)
    parser.add_argument("--ramp-function", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.config:
        project_root = args.project_root.resolve() if args.project_root else Path(__file__).resolve().parents[3]
        summaries = build_from_config(project_root, args.config.resolve(), args.run_id)
        print(json.dumps(summaries, indent=2))
        return
    if not args.boundary or not args.interstates or not args.interchanges or not args.ramp_function:
        parser.error("Legacy mode requires --boundary, --interstates, --interchanges, and --ramp-function")
    if not args.aadt or not args.truck or not args.output:
        parser.error("Legacy mode requires --aadt, --truck, and --output")
    definition = json.loads(args.boundary.read_text(encoding="utf-8"))
    if definition.get("status") != "validated":
        raise ValueError("The corridor boundary definition is not validated")
    requested_ids = {
        item.split("(", 1)[0].strip()
        for boundary in definition["directional_boundaries"].values()
        for field in ("origin_numbers", "destination_numbers")
        for item in boundary[field].split(";")
    }
    expected_ids = {
        roadway_id
        for boundary in BOUNDARY_IDS.values()
        for roadway_ids in boundary.values()
        for roadway_id in roadway_ids
    }
    if not expected_ids.issubset(requested_ids):
        raise ValueError("The boundary definition does not contain the expected I-4 boundary IDs")
    _ = gpd.read_file(args.interstates)
    _ = gpd.read_file(args.interchanges)
    _ = gpd.read_file(args.ramp_function)
    sequence_path = args.output / "connected_i4_corridor_sequence.geojson"
    if not sequence_path.exists():
        raise FileNotFoundError(f"Connected sequence is required: {sequence_path}")
    sequence, length = _load_sequence(sequence_path)
    aadt = gpd.read_file(args.aadt)
    truck = gpd.read_file(args.truck)
    summaries = {
        direction: _build_direction(direction, aadt, truck, sequence, length, args.output)
        for direction in ("EB", "WB")
    }
    (args.output / "data_agent_summary.json").write_text(
        json.dumps(summaries, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summaries, indent=2))


if __name__ == "__main__":
    main()
