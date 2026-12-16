"""Generate transportation performance summaries from SUMO I-4 outputs."""

from __future__ import annotations

import argparse
import csv
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pandas as pd

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from corridor_config import enabled_directions, load_corridor_config
from run_artifacts import load_run_artifacts, register_run_artifacts


def _read_xml_metrics(path: Path) -> dict[str, float | int | None]:
    root = ET.parse(path).getroot()
    vehicles = root.find("vehicles")
    safety = root.find("safety")
    trips = root.find("vehicleTripStatistics")
    perf = root.find("performance")
    teleports = root.find("teleports")
    if vehicles is None or trips is None:
        raise ValueError("SUMO statistics XML is missing vehicle or trip metrics")
    return {
        "vehicles_loaded": int(vehicles.attrib["loaded"]),
        "vehicles_inserted": int(vehicles.attrib["inserted"]),
        "vehicles_running": int(vehicles.attrib["running"]),
        "vehicles_waiting": int(vehicles.attrib["waiting"]),
        "completed_trips": int(trips.attrib["count"]),
        "average_speed_m_s": float(trips.attrib["speed"]),
        "average_trip_duration_s": float(trips.attrib["duration"]),
        "average_waiting_s": float(trips.attrib["waitingTime"]),
        "average_time_loss_s": float(trips.attrib["timeLoss"]),
        "average_route_length_m": float(trips.attrib["routeLength"]),
        "collisions": int(safety.attrib["collisions"]) if safety is not None else 0,
        "teleports": int(teleports.attrib["total"]) if teleports is not None else None,
        "simulation_end_s": float(perf.attrib["end"]) if perf is not None else 0.0,
    }


def _flow_balance_rows(
    ramp: pd.DataFrame,
    directions: dict[str, dict[str, object]],
    origin_boundary_demand: dict[str, float] | None = None,
) -> list[dict[str, object]]:
    direction_column = "direction"
    role_column = "ramp_role"
    position_column = next(
        (
            name
            for name in ("along_corridor_m", "sequence_position_m")
            if name in ramp.columns
        ),
        None,
    )
    demand_column = next(
        (
            name
            for name in ("demand_veh_h", "demand_veh_per_hour")
            if name in ramp.columns
        ),
        None,
    )
    required = (direction_column, role_column, "roadway_id")
    missing = [name for name in required if name not in ramp.columns]
    if position_column is None:
        missing.append("along_corridor_m or sequence_position_m")
    if demand_column is None:
        missing.append("demand_veh_h or demand_veh_per_hour")
    if missing:
        raise ValueError(
            "Ramp analysis input is missing required columns: "
            + ", ".join(missing)
        )

    role_values = {
        "ON": "ON_RAMP",
        "ON_RAMP": "ON_RAMP",
        "OFF": "OFF_RAMP",
        "OFF_RAMP": "OFF_RAMP",
    }
    origin_boundary_demand = origin_boundary_demand or {}
    rows: list[dict[str, object]] = []
    for direction, settings in directions.items():
        direction_ramps = ramp[
            ramp[direction_column].astype(str).str.upper() == direction.upper()
        ].copy()
        if direction_ramps.empty:
            continue
        direction_ramps["_role"] = (
            direction_ramps[role_column]
            .astype(str)
            .str.upper()
            .map(role_values)
        )
        if direction_ramps["_role"].isna().any():
            invalid = sorted(
                direction_ramps.loc[
                    direction_ramps["_role"].isna(), role_column
                ].astype(str).unique()
            )
            raise ValueError(
                f"Unsupported ramp roles for {direction}: {invalid}"
            )
        ascending = settings.get("corridor_order", "ascending") != "descending"
        direction_ramps = direction_ramps.sort_values(
            position_column,
            ascending=ascending,
            kind="stable",
        )

        boundary_flow = float(origin_boundary_demand.get(direction, 0.0))
        cumulative_on = 0.0
        cumulative_off = 0.0
        for _, row in direction_ramps.iterrows():
            role = str(row["_role"])
            demand = float(row[demand_column])
            if role == "ON_RAMP":
                cumulative_on += demand
            else:
                cumulative_off += demand
            rows.append(
                {
                    "direction": direction,
                    "roadway_id": str(row["roadway_id"]),
                    "ramp_role": role,
                    "position_m": round(float(row[position_column]), 3),
                    "origin_boundary_veh_h": round(boundary_flow, 3),
                    "cumulative_on_ramp_veh_h": round(cumulative_on, 3),
                    "cumulative_off_ramp_veh_h": round(cumulative_off, 3),
                    "estimated_mainline_veh_h": round(
                        boundary_flow + cumulative_on - cumulative_off,
                        3,
                    ),
                }
            )
    return rows


def _read_boundary_demand(
    path: Path,
    directions: list[str],
) -> tuple[dict[str, float], dict[str, float]]:
    if path.suffix.lower() == ".csv":
        boundary = pd.read_csv(path)
        demand_column = next(
            (
                name
                for name in ("demand_veh_per_hour", "demand_veh_h")
                if name in boundary.columns
            ),
            None,
        )
        required = ("direction", "boundary_position")
        missing = [name for name in required if name not in boundary.columns]
        if demand_column is None:
            missing.append("demand_veh_per_hour or demand_veh_h")
        if missing:
            raise ValueError(
                "Boundary demand input is missing required columns: "
                + ", ".join(missing)
            )
        boundary["direction"] = boundary["direction"].astype(str).str.upper()
        boundary["boundary_position"] = (
            boundary["boundary_position"].astype(str).str.lower()
        )
        origin: dict[str, float] = {}
        destination: dict[str, float] = {}
        for direction in directions:
            direction_rows = boundary[boundary["direction"] == direction.upper()]
            for position, totals in (
                ("origin", origin),
                ("destination", destination),
            ):
                values = direction_rows.loc[
                    direction_rows["boundary_position"] == position,
                    demand_column,
                ]
                if values.empty:
                    raise ValueError(
                        f"Boundary demand input has no {position} demand "
                        f"for {direction}"
                    )
                totals[direction] = float(values.sum())
        return origin, destination

    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"Expected a boundary demand object in {path}")

    def total(section: object, direction: str, position: str) -> float:
        if not isinstance(section, dict):
            raise ValueError(
                f"Boundary demand input has no {position} section for {direction}"
            )
        value = section.get("total_demand_veh_h")
        if value is not None:
            return float(value)
        demand_values = [
            float(record["demand_veh_h"])
            for record in section.values()
            if isinstance(record, dict) and "demand_veh_h" in record
        ]
        if not demand_values:
            raise ValueError(
                f"Boundary demand input has no {position} demand for {direction}"
            )
        return sum(demand_values)

    origin = {}
    destination = {}
    for direction in directions:
        section = document.get(direction)
        origin[direction] = total(section, direction, "origin")
        destination_section = (
            section.get("destination") if isinstance(section, dict) else None
        )
        destination[direction] = total(
            destination_section,
            direction,
            "destination",
        )
    return origin, destination


def _production_safety_acceptance(
    stats: dict[str, float | int | None],
    accepted_metrics: dict[str, object],
) -> dict[str, object]:
    observed = {
        "collisions": stats["collisions"],
        "teleports": stats["teleports"],
    }
    limits = {
        metric: accepted_metrics.get(f"production_{metric}")
        for metric in observed
    }
    if any(value is None for value in observed.values()):
        status = "NOT_REPORTED"
    else:
        unaccepted_event = False
        exceeds_limit = False
        for metric, value in observed.items():
            if int(value) <= 0:
                continue
            limit = limits[metric]
            if limit is None:
                unaccepted_event = True
            elif float(value) > float(limit):
                exceeds_limit = True
        status = (
            "EXCEEDS_ACCEPTED_LIMIT"
            if exceeds_limit
            else "NOT_ACCEPTED"
            if unaccepted_event
            else "ACCEPTED"
            if any(value is not None for value in limits.values())
            else "PASS"
        )
    return {
        "status": status,
        "observed": observed,
        "accepted_maximum": limits,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--simulation", type=Path)
    parser.add_argument("--ramp-mapping", type=Path)
    parser.add_argument("--validation", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--run-id")
    args = parser.parse_args()

    if args.config is not None:
        if not args.run_id:
            parser.error("--run-id is required with --config")
        project_root = (
            args.project_root.resolve()
            if args.project_root
            else Path(__file__).resolve().parents[3]
        )
        config_path = args.config.resolve()
        config = load_corridor_config(config_path)
        run_directory = project_root / config["outputs"]["runs"] / args.run_id
        run_artifacts = load_run_artifacts(
            project_root,
            config["outputs"]["runs"],
            args.run_id,
            required=("production_simulation_report", "validation_report"),
        )
        args.simulation = run_directory
        ramp_input = (
            config["inputs"].get("ramp_attachments")
            or config["inputs"]["ramp_mapping"]
        )
        args.ramp_mapping = project_root / ramp_input
        args.validation = run_artifacts["validation_report"]
        args.output = run_directory / "traffic_analysis"
    else:
        if args.run_id is not None:
            parser.error("--run-id requires --config")
        project_root = None

    if any(
        value is None
        for value in (args.simulation, args.ramp_mapping, args.validation, args.output)
    ):
        parser.error(
            "Without --config, --simulation, --ramp-mapping, --validation, "
            "and --output are required"
        )

    args.output.mkdir(parents=True, exist_ok=True)

    stats = _read_xml_metrics(args.simulation / "statistics.xml")
    ramp = pd.read_csv(args.ramp_mapping)
    validation = json.loads(args.validation.read_text(encoding="utf-8"))
    production = None
    if args.config is not None:
        production = json.loads(
            run_artifacts["production_simulation_report"].read_text(
                encoding="utf-8"
            )
        )
        if int(stats["simulation_end_s"]) != int(production["duration_s"]):
            raise ValueError(
                "SUMO statistics duration does not match the registered "
                "production simulation report"
            )

    directions = {
        direction: config["directions"][direction]
        for direction in enabled_directions(config)
    }
    boundary_input = config["inputs"].get("boundary_demand")
    if boundary_input:
        boundary_origin, boundary_destination = _read_boundary_demand(
            project_root / boundary_input,
            list(directions),
        )
    else:
        boundary_origin = {}
        boundary_destination = {}
    balance_rows = _flow_balance_rows(
        ramp,
        directions,
        boundary_origin,
    )
    end_to_end_flow_balance = {}
    if boundary_input:
        for direction in directions:
            direction_rows = [
                row for row in balance_rows if row["direction"] == direction
            ]
            cumulative_on = (
                float(direction_rows[-1]["cumulative_on_ramp_veh_h"])
                if direction_rows
                else 0.0
            )
            cumulative_off = (
                float(direction_rows[-1]["cumulative_off_ramp_veh_h"])
                if direction_rows
                else 0.0
            )
            expected = (
                boundary_origin[direction] + cumulative_on - cumulative_off
            )
            observed = boundary_destination[direction]
            end_to_end_flow_balance[direction] = {
                "origin_boundary_veh_h": round(
                    boundary_origin[direction],
                    3,
                ),
                "internal_on_ramp_veh_h": round(cumulative_on, 3),
                "internal_off_ramp_veh_h": round(cumulative_off, 3),
                "expected_destination_veh_h": round(expected, 3),
                "observed_destination_veh_h": round(observed, 3),
                "observed_minus_expected_veh_h": round(observed - expected, 3),
                "status": (
                    "PASS"
                    if abs(observed - expected) <= 1e-6
                    else "IMBALANCE_DETECTED"
                ),
            }
    pd.DataFrame(balance_rows).to_csv(
        args.output / "corridor_flow_balance.csv", index=False
    )

    accepted_shortfalls = validation.get("known_shortfalls", {})
    accepted_simulation_metrics = validation.get(
        "accepted_simulation_metrics",
        {},
    )
    limitations = []
    if any(float(value) > 1e-6 for value in accepted_shortfalls.values()):
        limitations.append("Accepted OD and route shortfalls remain preserved.")
    if any(
        float(value) > 0
        for value in accepted_simulation_metrics.values()
    ):
        limitations.append(
            "Accepted smoke collision and teleport counts remain as recorded."
        )
    if any(
        result["status"] == "IMBALANCE_DETECTED"
        for result in end_to_end_flow_balance.values()
    ):
        limitations.append(
            "Boundary demand and internal ramp flows show endpoint "
            "imbalances; no residual adjustment was applied."
        )
    production_safety_acceptance = _production_safety_acceptance(
        stats,
        accepted_simulation_metrics,
    )
    if production_safety_acceptance["status"] == "ACCEPTED":
        limitations.append(
            "Production collision and teleport counts are within accepted limits."
        )
    elif production_safety_acceptance["status"] in {
        "EXCEEDS_ACCEPTED_LIMIT",
        "NOT_ACCEPTED",
    }:
        limitations.append(
            "Production collision and teleport counts exceed or lack "
            "configured acceptance."
        )

    report = {
        "agent": "Traffic Analysis Agent",
        "status": (
            "PASS_WITH_REPORTED_LIMITATIONS" if limitations else "PASS"
        ),
        "simulation": (
            production["simulation"]
            if production is not None
            else f"production_{int(stats['simulation_end_s'])}"
        ),
        "corridor_performance": stats,
        "accepted_shortfalls": accepted_shortfalls,
        "accepted_simulation_metrics": accepted_simulation_metrics,
        "production_safety_acceptance": production_safety_acceptance,
        "end_to_end_flow_balance": end_to_end_flow_balance,
        "limitations": limitations,
    }
    (args.output / "corridor_performance_summary.json").write_text(
        json.dumps(report, indent=2) + "\n",
        encoding="utf-8",
    )
    with (args.output / "traffic_analysis_report.csv").open(
        "w", encoding="utf-8", newline=""
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=list(stats.keys()))
        writer.writeheader()
        writer.writerow(stats)

    if args.config is not None:
        register_run_artifacts(
            project_root,
            config["outputs"]["runs"],
            args.run_id,
            "Traffic Analysis Agent",
            {
                "traffic_analysis_summary": (
                    args.output / "corridor_performance_summary.json"
                ),
            },
        )

    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
