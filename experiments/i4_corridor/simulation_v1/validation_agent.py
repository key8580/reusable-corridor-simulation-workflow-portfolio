"""Validate run-scoped corridor demand, routes, and smoke simulation."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import sumolib

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from corridor_config import enabled_directions, load_corridor_config
from run_artifacts import load_run_artifacts, register_run_artifacts
from run_manifest import create_run_manifest, write_run_manifest


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def _accepted_limit(
    accepted: dict[str, Any],
    key: str | None,
) -> float:
    if key is None:
        return 0.0
    value = accepted.get(key, 0.0)
    limit = float(value)
    if limit < 0:
        raise ValueError(f"Accepted shortfall {key} cannot be negative")
    return limit


def build_validation_report(
    config: dict[str, Any],
    network_loaded: bool,
    od_summaries: dict[str, Any],
    route_summaries: dict[str, Any],
    smoke_report: dict[str, Any],
) -> dict[str, Any]:
    accepted = config.get("accepted_shortfalls", {})
    if not isinstance(accepted, dict):
        raise ValueError("accepted_shortfalls must be a mapping")
    accepted_simulation_metrics = config.get("accepted_simulation_metrics", {})
    if not isinstance(accepted_simulation_metrics, dict):
        raise ValueError("accepted_simulation_metrics must be a mapping")

    directions = enabled_directions(config)
    od_validation: dict[str, dict[str, Any]] = {}
    route_validation: dict[str, dict[str, Any]] = {}
    known_shortfalls: dict[str, float] = {}
    failures: list[str] = []
    has_accepted_shortfall = False

    for direction in directions:
        if direction not in od_summaries or direction not in route_summaries:
            raise ValueError(
                f"Run summaries are missing enabled direction {direction}"
            )
        od = od_summaries[direction]
        route = route_summaries[direction]
        if not isinstance(od, dict) or not isinstance(route, dict):
            raise ValueError(f"Invalid {direction} OD or route summary")

        unallocated = float(od["unallocated_origin_demand_veh_h"])
        route_shortfall = abs(float(route["demand_difference_veh_h"]))
        od_limit = _accepted_limit(
            accepted,
            f"{direction}_OD_unallocated_veh_h",
        )
        route_limit = _accepted_limit(accepted, f"{direction}_route_veh_h")

        od_status = (
            "PASS"
            if unallocated <= 1e-6
            else "CONDITIONAL_PASS"
            if unallocated <= od_limit + 1e-6
            else "FAIL"
        )
        route_status = (
            "PASS"
            if route_shortfall <= 1e-6
            else "CONDITIONAL_PASS"
            if route_shortfall <= route_limit + 1e-6
            else "FAIL"
        )
        if od_status == "FAIL":
            failures.append(
                f"{direction} OD shortfall {unallocated} exceeds accepted "
                f"limit {od_limit}"
            )
        if route_status == "FAIL":
            failures.append(
                f"{direction} route shortfall {route_shortfall} exceeds "
                f"accepted limit {route_limit}"
            )
        has_accepted_shortfall |= (
            od_status == "CONDITIONAL_PASS"
            or route_status == "CONDITIONAL_PASS"
        )

        od_validation[direction] = {
            **od,
            "status": od_status,
        }
        route_validation[direction] = {
            **route,
            "status": route_status,
        }
        known_shortfalls[f"{direction.lower()}_od_unallocated_veh_h"] = (
            unallocated
        )
        known_shortfalls[f"{direction.lower()}_route_veh_h"] = route_shortfall

    metrics = smoke_report.get("metrics")
    if not isinstance(metrics, dict):
        raise ValueError("Smoke simulation report is missing metrics")
    smoke = {
        "loaded": int(metrics["loaded"]),
        "inserted": int(metrics["inserted"]),
        "arrived": int(metrics["completed_trips"]),
        "running": int(metrics["running"]),
        "waiting": int(metrics["waiting"]),
        "collisions": int(metrics["collisions"]),
        "teleports": int(metrics["teleports"]),
        "discarded": None,
    }
    if not network_loaded:
        failures.append("Configured SUMO network could not be loaded")
    if smoke_report.get("status") != "PASS":
        failures.append("Smoke simulation report did not pass")
    collision_limit = _accepted_limit(
        accepted_simulation_metrics,
        "smoke_collisions",
    )
    teleport_limit = _accepted_limit(
        accepted_simulation_metrics,
        "smoke_teleports",
    )
    smoke_failures = []
    for metric, value, limit in (
        ("collisions", smoke["collisions"], collision_limit),
        ("teleports", smoke["teleports"], teleport_limit),
    ):
        if value > limit:
            failures.append(
                f"Smoke simulation reported {value} {metric}, exceeding "
                f"accepted limit {limit}"
            )
            smoke_failures.append(metric)
        elif value > 0:
            has_accepted_shortfall = True
    smoke["status"] = (
        "FAIL"
        if smoke_failures
        else "CONDITIONAL_PASS"
        if smoke["collisions"] > 0 or smoke["teleports"] > 0
        else "PASS"
    )

    for direction in directions:
        destination_key = f"{direction}_destination_shortfall_veh_h"
        if destination_key in accepted:
            destination_shortfall = float(
                od_summaries[direction]["unserved_destination_demand_veh_h"]
            )
            destination_limit = _accepted_limit(accepted, destination_key)
            known_shortfalls[
                f"{direction.lower()}_destination_direct_demand_shortfall_veh_h"
            ] = destination_shortfall
            has_accepted_shortfall |= destination_shortfall > 1e-6
            if destination_shortfall > destination_limit + 1e-6:
                failures.append(
                    f"{direction} destination shortfall {destination_shortfall} "
                    f"exceeds accepted limit {destination_limit}"
                )

    status = (
        "FAIL"
        if failures
        else "CONDITIONAL_PASS"
        if has_accepted_shortfall
        else "PASS"
    )
    return {
        "agent": "Validation Agent",
        "status": status,
        "validated_at": datetime.now(timezone.utc).isoformat(),
        "network_loaded": network_loaded,
        "od_validation": od_validation,
        "route_validation": route_validation,
        "smoke_validation": smoke,
        "known_shortfalls": known_shortfalls,
        "accepted_shortfalls": accepted,
        "accepted_simulation_metrics": accepted_simulation_metrics,
        "summary": (
            "Configured network loaded and run-scoped OD, route, and smoke "
            "evidence validated."
            if not failures
            else "; ".join(failures)
        ),
    }


def run_from_config(
    project_root: Path,
    config_path: Path,
    run_id: str,
) -> dict[str, Any]:
    started = time.monotonic()
    config = load_corridor_config(config_path)
    manifest = create_run_manifest(
        run_id,
        config["project"]["id"],
        "Validation Agent",
    )
    manifest_output = (
        project_root / config["outputs"]["runs"] / run_id / "validation_agent.json"
    )
    artifact_manifest = (
        project_root / config["outputs"]["runs"] / run_id / "artifacts.json"
    )
    try:
        artifacts = load_run_artifacts(
            project_root,
            config["outputs"]["runs"],
            run_id,
            required=(
                "od_summary",
                "route_summary",
                "smoke_simulation_report",
            ),
        )
        network_path = project_root / config["inputs"]["corridor_network"]
        network = sumolib.net.readNet(str(network_path), withInternal=True)
        network_loaded = bool(network.getEdges())
        report = build_validation_report(
            config,
            network_loaded,
            _read_json(artifacts["od_summary"]),
            _read_json(artifacts["route_summary"]),
            _read_json(artifacts["smoke_simulation_report"]),
        )
        output = project_root / config["outputs"]["runs"] / run_id
        output.mkdir(parents=True, exist_ok=True)
        report_path = output / "validation_report.json"
        report_path.write_text(
            json.dumps(report, indent=2) + "\n",
            encoding="utf-8",
        )
        artifact_manifest = register_run_artifacts(
            project_root,
            config["outputs"]["runs"],
            run_id,
            "Validation Agent",
            {"validation_report": report_path},
        )
        manifest["status"] = report["status"]
        manifest["warnings"] = (
            [report["summary"]]
            if report["status"] == "CONDITIONAL_PASS"
            else []
        )
        manifest["errors"] = (
            [report["summary"]]
            if report["status"] == "FAIL"
            else []
        )
        manifest["input_files"] = [
            str(config_path),
            str(network_path),
            *(str(path) for path in artifacts.values()),
            str(artifact_manifest),
        ]
        manifest["output_files"] = [
            str(report_path),
            str(artifact_manifest),
            str(manifest_output),
        ]
        manifest["accepted_shortfalls"] = config.get(
            "accepted_shortfalls",
            {},
        )
        manifest["accepted_simulation_metrics"] = config.get(
            "accepted_simulation_metrics",
            {},
        )
        print(json.dumps(report, indent=2))
    except Exception as exc:
        manifest["status"] = "FAIL"
        manifest["errors"] = [str(exc)]
        raise
    finally:
        manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
        manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
        write_run_manifest(manifest, manifest_output)
    return report


def run_from_execution(
    project_root: Path,
    config_path: Path,
    network_path: Path,
    od_summary_path: Path,
    route_summary_path: Path,
    smoke_report_path: Path,
    output_dir: Path,
    *,
    network_artifact_id: str,
    od_artifact_id: str,
    route_summary_artifact_id: str,
    route_artifact_id: str,
    smoke_artifact_id: str,
) -> dict[str, Any]:
    """Validate evidence from one controlled execution without legacy outputs."""
    config = load_corridor_config(config_path)
    network = sumolib.net.readNet(str(network_path), withInternal=True)
    report = build_validation_report(
        config,
        bool(network.getEdges()),
        _read_json(od_summary_path),
        _read_json(route_summary_path),
        _read_json(smoke_report_path),
    )
    report.update(
        {
            "network_artifact_id": network_artifact_id,
            "od_artifact_id": od_artifact_id,
            "route_summary_artifact_id": route_summary_artifact_id,
            "route_artifact_id": route_artifact_id,
            "smoke_artifact_id": smoke_artifact_id,
        }
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "validation_report.json").write_text(
        json.dumps(report, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--execution-network", type=Path)
    parser.add_argument("--execution-od-summary", type=Path)
    parser.add_argument("--execution-route-summary", type=Path)
    parser.add_argument("--execution-smoke-report", type=Path)
    parser.add_argument("--execution-output", type=Path)
    parser.add_argument("--network-artifact-id")
    parser.add_argument("--od-artifact-id")
    parser.add_argument("--route-summary-artifact-id")
    parser.add_argument("--route-artifact-id")
    parser.add_argument("--smoke-artifact-id")
    args = parser.parse_args()
    project_root = (
        args.project_root.resolve()
        if args.project_root
        else Path(__file__).resolve().parents[3]
    )
    execution_arguments = (
        args.execution_network,
        args.execution_od_summary,
        args.execution_route_summary,
        args.execution_smoke_report,
        args.execution_output,
        args.network_artifact_id,
        args.od_artifact_id,
        args.route_summary_artifact_id,
        args.route_artifact_id,
        args.smoke_artifact_id,
    )
    if any(value is not None for value in execution_arguments):
        if args.run_id or any(value is None for value in execution_arguments):
            parser.error(
                "Execution validation requires all execution paths and artifact "
                "IDs, and cannot be combined with --run-id."
            )
        run_from_execution(
            project_root,
            args.config.resolve(),
            args.execution_network,
            args.execution_od_summary,
            args.execution_route_summary,
            args.execution_smoke_report,
            args.execution_output,
            network_artifact_id=args.network_artifact_id,
            od_artifact_id=args.od_artifact_id,
            route_summary_artifact_id=args.route_summary_artifact_id,
            route_artifact_id=args.route_artifact_id,
            smoke_artifact_id=args.smoke_artifact_id,
        )
        return
    if not args.run_id:
        parser.error("--run-id is required for legacy run validation.")
    run_from_config(
        project_root,
        args.config.resolve(),
        args.run_id,
    )


if __name__ == "__main__":
    main()
