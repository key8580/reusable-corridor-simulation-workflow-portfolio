"""Create and summarize configured corridor-wide demand scenarios."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
import xml.etree.ElementTree as ET

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from corridor_config import (
    enabled_directions,
    load_corridor_config,
    resolve_sumo_executable,
)
from run_manifest import create_run_manifest, write_run_manifest
from run_artifacts import (
    load_run_artifacts,
    register_run_artifacts,
    run_directory,
)
from sumo_route_utils import combine_direction_routes


def _read_statistics(path: Path) -> dict[str, int | float]:
    root = ET.parse(path).getroot()
    vehicles = root.find("vehicles")
    trips = root.find("vehicleTripStatistics")
    teleports = root.find("teleports")
    safety = root.find("safety")
    performance = root.find("performance")
    if (
        vehicles is None
        or trips is None
        or teleports is None
        or safety is None
        or performance is None
    ):
        raise ValueError(f"SUMO statistics file is missing required metrics: {path}")
    return {
        "loaded": int(vehicles.attrib["loaded"]),
        "inserted": int(vehicles.attrib["inserted"]),
        "running": int(vehicles.attrib["running"]),
        "waiting": int(vehicles.attrib["waiting"]),
        "completed_trips": int(trips.attrib["count"]),
        "mean_speed_m_s": float(trips.attrib["speed"]),
        "mean_trip_duration_s": float(trips.attrib["duration"]),
        "mean_waiting_s": float(trips.attrib["waitingTime"]),
        "mean_time_loss_s": float(trips.attrib["timeLoss"]),
        "mean_route_length_m": float(trips.attrib["routeLength"]),
        "collisions": int(safety.attrib["collisions"]),
        "teleports": int(teleports.attrib["total"]),
        "real_time_factor": float(performance.attrib["realTimeFactor"]),
    }


def _scenario_comparison(
    run_id: str,
    duration: int,
    results: list[dict],
    baseline: dict,
) -> dict:
    baseline_metrics = baseline["metrics"]
    baseline_duration = baseline.get("duration_s")
    comparable_duration = (
        baseline_duration is None or int(baseline_duration) == duration
    )
    comparison_keys = {
        "loaded": ("loaded",),
        "inserted": ("inserted",),
        "running": ("running",),
        "waiting": ("waiting",),
        "completed_trips": ("completed_trips",),
        "collisions": ("collisions",),
        "mean_speed_m_s": ("mean_speed_m_s", "average_speed_m_s"),
        "mean_trip_duration_s": (
            "mean_trip_duration_s",
            "average_trip_duration_s",
        ),
        "mean_waiting_s": ("mean_waiting_s", "average_waiting_s"),
        "mean_time_loss_s": ("mean_time_loss_s", "average_time_loss_s"),
        "mean_route_length_m": (
            "mean_route_length_m",
            "average_route_length_m",
        ),
        "teleports": ("teleports",),
    }
    scenarios = []
    for result in results:
        row = {
            "scenario": result["scenario"],
            "demand_multiplier": result["demand_multiplier"],
            "duration_seconds": result["duration_seconds"],
            "status": result["status"],
        }
        row.update(result["metrics"])
        if comparable_duration:
            for scenario_key, baseline_candidates in comparison_keys.items():
                baseline_key = next(
                    (
                        key
                        for key in baseline_candidates
                        if key in baseline_metrics
                    ),
                    None,
                )
                if baseline_key is None:
                    raise ValueError(
                        f"Baseline metrics are missing {scenario_key}; "
                        f"expected one of {baseline_candidates}"
                    )
                change = (
                    result["metrics"][scenario_key]
                    - baseline_metrics[baseline_key]
                )
                row[f"{scenario_key}_change"] = (
                    round(change, 2) if isinstance(change, float) else change
                )
        scenarios.append(row)
    return {
        "run_id": run_id,
        "duration_seconds": duration,
        "baseline": baseline.get("simulation", "accepted baseline"),
        "baseline_duration_seconds": baseline_duration,
        "baseline_comparison_status": (
            "COMPARABLE"
            if comparable_duration
            else "OMITTED_DURATION_MISMATCH"
        ),
        "scenarios": scenarios,
    }


def _project_path(project_root: Path, configured_path: str | Path) -> Path:
    path = Path(configured_path)
    return path if path.is_absolute() else project_root / path


def _configured_paths(
    config: dict,
    project_root: Path,
    route_agent: Path | None = None,
) -> dict[str, Path]:
    inputs = config["inputs"]
    outputs = config["outputs"]
    simulation_output = _project_path(project_root, outputs["simulation"])
    configured_template = (
        config["simulation"].get("production_config_template")
        or config["simulation"].get("config_template")
    )
    return {
        "corridor": _project_path(project_root, outputs["corridor"]),
        "network": _project_path(project_root, inputs["corridor_network"]),
        "mapping": _project_path(project_root, inputs["ramp_mapping"]),
        "od": _project_path(project_root, outputs["od"]),
        "route_agent": (
            route_agent.resolve()
            if route_agent is not None
            else Path(__file__).resolve().parents[1]
            / "route_agent_v1"
            / "route_agent.py"
        ),
        "sumo_config_template": (
            _project_path(project_root, configured_template)
            if configured_template
            else simulation_output / "combined.sumocfg"
        ),
        "sumo": resolve_sumo_executable(
            config["simulation"]["sumo_executable"],
            project_root,
        ),
        "output": _project_path(project_root, outputs["scenario"]),
        "runs": _project_path(project_root, outputs["runs"]),
    }


def _scenario_multipliers(values: object) -> list[float]:
    if not isinstance(values, (list, tuple)):
        raise ValueError("scenario.multipliers must be a list")
    multipliers = [float(value) for value in values]
    if any(not math.isfinite(value) or value <= 0 for value in multipliers):
        raise ValueError("scenario multipliers must be finite and positive")
    selected = [value for value in multipliers if value > 1.0]
    labels = [
        int(round((value - 1.0) * 100))
        for value in selected
    ]
    if not selected:
        raise ValueError("At least one scenario multiplier must exceed 1.0")
    if len(set(labels)) != len(labels):
        raise ValueError("Scenario multipliers must produce unique percentage labels")
    return selected


def _scenario_result_status(
    route_summary: dict[str, dict],
    metrics: dict[str, int | float],
    accepted_metrics: dict[str, float] | None = None,
) -> str:
    has_route_shortfall = any(
        item["status"] != "PASS" for item in route_summary.values()
    )
    has_safety_events = metrics["collisions"] > 0 or metrics["teleports"] > 0
    for metric, limit in (accepted_metrics or {}).items():
        if metrics[metric] > limit:
            return "FAIL"
    return (
        "CONDITIONAL_PASS"
        if has_route_shortfall or has_safety_events
        else "PASS"
    )


def _write_config(template: Path, output: Path, net: Path, routes: Path, end_s: int) -> None:
    root = ET.parse(template).getroot()
    input_root = root.find("input")
    time_root = root.find("time")
    output_root = root.find("output")
    if input_root is None or time_root is None or output_root is None:
        raise ValueError("SUMO configuration is missing input, time, or output")
    input_root.find("net-file").set("value", str(net).replace("\\", "/"))
    input_root.find("route-files").set("value", str(routes).replace("\\", "/"))
    additional = input_root.find("additional-files")
    if additional is not None:
        input_root.remove(additional)
    time_root.find("end").set("value", str(end_s))
    folder = output.parent
    for element_name in ("tripinfo-output", "vehroute-output", "summary-output", "statistic-output"):
        element = output_root.find(element_name)
        if element is not None:
            filename = {
                "tripinfo-output": "tripinfo.xml",
                "vehroute-output": "vehroute.xml",
                "summary-output": "summary.xml",
                "statistic-output": "statistic.xml",
            }[element_name]
            element.set("value", str(folder / filename).replace("\\", "/"))
    ET.ElementTree(root).write(output, encoding="UTF-8", xml_declaration=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corridor", type=Path)
    parser.add_argument("--network", type=Path)
    parser.add_argument("--mapping", type=Path)
    parser.add_argument("--route-agent", type=Path)
    parser.add_argument("--sumo-config-template", type=Path)
    parser.add_argument("--sumo", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--run-id", default="20261123_v4_scenario")
    parser.add_argument("--duration", type=int)
    args = parser.parse_args()
    corridor_config = None
    project_root = None
    configured_paths = None
    config_path = None
    if args.config:
        project_root = (
            args.project_root.resolve()
            if args.project_root
            else Path(__file__).resolve().parents[3]
        )
        config_path = args.config.resolve()
        corridor_config = load_corridor_config(config_path)
        configured_paths = _configured_paths(
            corridor_config,
            project_root,
            args.route_agent,
        )
        run_path = run_directory(
            project_root,
            corridor_config["outputs"]["runs"],
            args.run_id,
        )
        configured_paths["od"] = run_path / "od"
        args.corridor = configured_paths["corridor"]
        args.network = configured_paths["network"]
        args.mapping = configured_paths["mapping"]
        args.route_agent = configured_paths["route_agent"]
        args.sumo_config_template = configured_paths["sumo_config_template"]
        args.sumo = configured_paths["sumo"]
        args.output = (
            _project_path(project_root, args.output) / args.run_id
            if args.output is not None
            else run_path / "scenario"
        )
        if args.duration is None:
            args.duration = int(
                corridor_config["simulation"]["production_duration"]
            )
        configured_multipliers = _scenario_multipliers(
            corridor_config["scenario"]["multipliers"]
        )
    else:
        if args.duration is None:
            args.duration = 3600
        configured_multipliers = _scenario_multipliers((1.10, 1.20))
    active_directions = (
        enabled_directions(corridor_config)
        if corridor_config
        else ["EB", "WB"]
    )
    if any(
        value is None
        for value in (
            args.corridor,
            args.network,
            args.mapping,
            args.route_agent,
            args.sumo_config_template,
            args.sumo,
            args.output,
        )
    ):
        parser.error("Without --config, all scenario input and output paths are required")
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    if corridor_config:
        run_path = run_directory(
            project_root,
            corridor_config["outputs"]["runs"],
            args.run_id,
        )
        try:
            args.output.relative_to(run_path)
        except ValueError as exc:
            raise ValueError(
                f"Scenario output must be inside the run directory "
                f"{run_path}: {args.output}"
            ) from exc
    args.corridor = args.corridor.resolve()
    args.network = args.network.resolve()
    args.mapping = args.mapping.resolve()
    args.route_agent = args.route_agent.resolve()
    args.sumo_config_template = args.sumo_config_template.resolve()
    args.sumo = args.sumo.resolve()
    if args.duration < 1:
        raise ValueError("Scenario duration must be at least one second")

    results = []
    started = time.monotonic()
    manifest = None
    manifest_output = None
    if corridor_config:
        manifest = create_run_manifest(
            args.run_id,
            corridor_config["project"]["id"],
            "Scenario Analysis Agent",
        )
        manifest_output = (
            configured_paths["runs"] / args.run_id / "scenario_agent.json"
        )

    try:
        artifact_manifest = None
        if corridor_config:
            run_artifacts = load_run_artifacts(
                project_root,
                corridor_config["outputs"]["runs"],
                args.run_id,
                required=("production_simulation_report",),
            )
            baseline_path = run_artifacts["production_simulation_report"]
        else:
            baseline_path = (
                args.corridor
                / "simulation_v1"
                / "production_3600_report.json"
            )
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        for increase in configured_multipliers:
            label = f"demand_{int(round((increase - 1) * 100)):02d}pct"
            folder = args.output / label
            folder.mkdir(parents=True, exist_ok=True)

            od_root = (
                configured_paths["od"]
                if configured_paths
                else args.corridor / "od_agent_v1"
            )
            scenario_od_root = folder / "od"
            od_sources = {}
            for direction in active_directions:
                direction_name = direction.lower()
                source = od_root / direction_name / "od_pairs.csv"
                scenario_source = (
                    scenario_od_root / direction_name / "od_pairs.csv"
                )
                scenario_source.parent.mkdir(parents=True, exist_ok=True)
                od_sources[direction] = scenario_source
                pairs = pd.read_csv(source)
                pairs["od_demand_veh_h"] = pairs["od_demand_veh_h"] * increase
                pairs["scenario_source"] = "baseline_od_pair"
                pairs["scenario_multiplier"] = increase
                pairs.to_csv(scenario_source, index=False)

            scenario_run_id = f"{args.run_id}_{label}"
            route_folder = (
                run_directory(
                    project_root,
                    corridor_config["outputs"]["runs"],
                    scenario_run_id,
                )
                / "routes"
                if corridor_config
                else folder / "routes"
            )
            route_folder.mkdir(parents=True, exist_ok=True)
            if corridor_config:
                route_command = [
                    sys.executable,
                    str(args.route_agent),
                    "--config",
                    str(config_path),
                    "--project-root",
                    str(project_root),
                    "--run-id",
                    scenario_run_id,
                    "--od-root",
                    str(scenario_od_root),
                    "--output",
                    str(route_folder),
                ]
            else:
                route_command = [
                    sys.executable,
                    str(args.route_agent),
                    "--network",
                    str(args.network),
                ]
                for direction in active_directions:
                    route_command.extend(
                        [
                            f"--{direction.lower()}-od",
                            str(od_sources[direction]),
                        ]
                    )
                route_command.extend(
                    [
                        "--zone-mapping",
                        str(args.mapping),
                        "--output",
                        str(route_folder),
                        "--truck-share",
                        str(0.09784312773606943),
                    ]
                )
            route_run = subprocess.run(route_command, text=True, capture_output=True)
            if route_run.returncode != 0:
                raise RuntimeError(route_run.stdout + route_run.stderr)
            route_summary = json.loads(
                (route_folder / "route_summary.json").read_text(encoding="utf-8")
            )

            combined_routes = folder / "combined_routes.rou.xml"
            combine_direction_routes(
                route_folder,
                combined_routes,
                active_directions,
            )

            sumo_config_path = folder / "scenario.sumocfg"
            _write_config(
                args.sumo_config_template,
                sumo_config_path,
                args.network,
                combined_routes,
                args.duration,
            )
            sumo_run = subprocess.run(
                [
                    str(args.sumo),
                    "-c",
                    str(sumo_config_path),
                    "--no-step-log",
                    "true",
                ],
                text=True,
                capture_output=True,
                timeout=max(3600, args.duration * 2),
            )
            if sumo_run.returncode != 0:
                raise RuntimeError(sumo_run.stdout + sumo_run.stderr)

            statistics_path = folder / "statistic.xml"
            if not statistics_path.exists():
                raise FileNotFoundError(
                    f"SUMO did not create expected statistics output: "
                    f"{statistics_path}"
                )
            metrics = _read_statistics(statistics_path)
            accepted_metrics = corridor_config.get(
                "accepted_simulation_metrics",
                {},
            ) if corridor_config else {}
            scenario_limits = {}
            if corridor_config:
                for metric in ("collisions", "teleports"):
                    key = f"scenario_{label}_{metric}"
                    if key in accepted_metrics:
                        limit = float(accepted_metrics[key])
                        if not math.isfinite(limit) or limit < 0:
                            raise ValueError(
                                f"Accepted simulation metric {key} must be "
                                "finite and non-negative"
                            )
                        scenario_limits[metric] = limit
            result_status = _scenario_result_status(
                route_summary,
                metrics,
                scenario_limits,
            )
            results.append(
                {
                    "scenario": label,
                    "demand_multiplier": float(increase),
                    "duration_seconds": args.duration,
                    "status": result_status,
                    "metrics": metrics,
                    "accepted_simulation_metrics": scenario_limits,
                    "route_summary": route_summary,
                    "od_pairs": {
                        direction.lower(): str(od_sources[direction])
                        for direction in active_directions
                    },
                    "combined_routes": str(combined_routes),
                    "sumocfg": str(sumo_config_path),
                    "statistics": str(statistics_path),
                    "summary": str(folder / "summary.xml"),
                }
            )

        scenario_summary = {
            "run_id": args.run_id,
            "agent": "Scenario Analysis Agent",
            "status": (
                "FAIL"
                if any(result["status"] == "FAIL" for result in results)
                else "CONDITIONAL_PASS"
                if any(
                    result["status"] == "CONDITIONAL_PASS"
                    for result in results
                )
                else "PASS"
            ),
            "duration_seconds": args.duration,
            "scenario_definition": (
                "Positive OD-pair demand in enabled directions "
                f"({', '.join(active_directions)}) was scaled uniformly; "
                "vehicle-class proportions were preserved."
            ),
            "scenarios": results,
        }
        summary_path = args.output / "scenario_summary.json"
        comparison_path = args.output / "scenario_comparison.json"
        summary_path.write_text(
            json.dumps(scenario_summary, indent=2) + "\n",
            encoding="utf-8",
        )
        comparison = _scenario_comparison(
            args.run_id,
            args.duration,
            results,
            baseline,
        )
        comparison_path.write_text(
            json.dumps(comparison, indent=2) + "\n",
            encoding="utf-8",
        )
        if manifest is not None:
            artifact_manifest = register_run_artifacts(
                project_root,
                corridor_config["outputs"]["runs"],
                args.run_id,
                "Scenario Analysis Agent",
                {"scenario_comparison": comparison_path},
            )
            manifest["status"] = scenario_summary["status"]
            manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
            manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
            manifest["accepted_shortfalls"] = corridor_config.get(
                "accepted_shortfalls", {}
            )
            manifest["input_files"] = [
                str(args.config.resolve()),
                str(args.network),
                str(args.mapping),
                str(args.route_agent),
                str(args.sumo_config_template),
                str(baseline_path),
                *(str(path) for path in od_sources.values()),
            ]
            manifest["input_files"].append(
                str(
                    configured_paths["runs"]
                    / args.run_id
                    / "artifacts.json"
                )
            )
            manifest["output_files"] = sorted(
                {
                    str(path.resolve())
                    for path in args.output.rglob("*")
                    if path.is_file()
                }
                | {str(manifest_output.resolve())}
                | {str(artifact_manifest.resolve())}
            )
            warnings = []
            for result in results:
                metrics = result["metrics"]
                if any(
                    item["status"] != "PASS"
                    for item in result["route_summary"].values()
                ):
                    warnings.append(
                        f"{result['scenario']} has route shortfalls"
                    )
                if metrics["collisions"] or metrics["teleports"]:
                    acceptance = (
                        "within accepted limits"
                        if result["accepted_simulation_metrics"]
                        and all(
                            metrics[metric] <= limit
                            for metric, limit in result[
                                "accepted_simulation_metrics"
                            ].items()
                        )
                        else "exceeding accepted limits"
                        if result["status"] == "FAIL"
                        else "without configured acceptance"
                    )
                    warnings.append(
                        f"{result['scenario']} reported "
                        f"{metrics['collisions']} collisions and "
                        f"{metrics['teleports']} teleports, {acceptance}"
                    )
            manifest["warnings"] = warnings
            write_run_manifest(manifest, manifest_output)
        print(json.dumps(comparison, indent=2))
    except Exception as exc:
        if manifest is not None and manifest_output is not None:
            manifest["status"] = "FAIL"
            manifest["errors"] = [str(exc)]
            manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
            manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
            write_run_manifest(manifest, manifest_output)
        raise


if __name__ == "__main__":
    main()
