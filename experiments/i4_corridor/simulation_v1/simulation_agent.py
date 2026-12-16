"""Run configuration-driven SUMO smoke and production simulations."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from corridor_config import load_corridor_config, resolve_sumo_executable
from run_manifest import create_run_manifest, write_run_manifest
from run_artifacts import register_run_artifacts, run_directory
from sumo_route_utils import combine_direction_routes


def _write_config(
    template: Path,
    output: Path,
    network: Path,
    routes: Path,
    duration: int,
    step_length: int,
) -> None:
    root = ET.parse(template).getroot()
    input_root = root.find("input")
    time_root = root.find("time")
    output_root = root.find("output")
    if input_root is None or time_root is None or output_root is None:
        raise ValueError("SUMO configuration is missing input, time, or output")

    input_root.find("net-file").set("value", str(network).replace("\\", "/"))
    input_root.find("route-files").set("value", str(routes).replace("\\", "/"))
    additional = input_root.find("additional-files")
    if additional is not None:
        input_root.remove(additional)

    time_root.find("begin").set("value", "0")
    time_root.find("end").set("value", str(duration))
    time_root.find("step-length").set("value", str(step_length))

    folder = output.parent
    names = {
        "tripinfo-output": "tripinfo.xml",
        "vehroute-output": "vehicle_routes.xml",
        "summary-output": "summary.xml",
        "statistic-output": "statistics.xml",
    }
    for element_name, filename in names.items():
        element = output_root.find(element_name)
        if element is not None:
            element.set("value", str(folder / filename).replace("\\", "/"))

    ET.ElementTree(root).write(output, encoding="UTF-8", xml_declaration=True)


def _simulation_template(
    project_root: Path,
    simulation: dict[str, object],
    simulation_output: Path,
    mode: str,
) -> Path:
    configured = simulation.get(f"{mode}_config_template") or simulation.get(
        "config_template"
    )
    if configured:
        template = project_root / str(configured)
    else:
        filename = "smoke_600.sumocfg" if mode == "smoke" else "combined.sumocfg"
        template = simulation_output / filename
    if not template.is_file():
        raise FileNotFoundError(
            f"SUMO {mode} configuration template not found: {template}"
        )
    return template


def _statistics(path: Path) -> dict[str, object]:
    root = ET.parse(path).getroot()
    vehicles = root.find("vehicles")
    safety = root.find("safety")
    trips = root.find("vehicleTripStatistics")
    performance = root.find("performance")
    teleports = root.find("teleports")
    if (
        vehicles is None
        or safety is None
        or trips is None
        or performance is None
        or teleports is None
    ):
        raise ValueError("SUMO statistics XML is missing required metrics")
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


def _routes_for_run(
    project_root: Path,
    runs_root: str | Path,
    run_id: str,
    enabled: list[str],
) -> Path:
    run_path = run_directory(project_root, runs_root, run_id)
    route_root = run_path / "routes"
    combined = route_root / "routes.rou.xml"
    if combined.is_file():
        return combined

    directional = [
        route_root / direction.lower() / "routes.rou.xml"
        for direction in enabled
    ]
    if directional and all(path.is_file() for path in directional):
        combined = run_path / "combined_routes.rou.xml"
        combine_direction_routes(route_root, combined, enabled)
        return combined

    missing = [str(path) for path in directional if not path.is_file()]
    raise FileNotFoundError(
        f"Run-specific route files are missing for {run_id}: "
        + ", ".join(missing)
    )


def run_from_config(
    project_root: Path,
    config_path: Path,
    run_id: str,
    mode: str = "smoke",
) -> dict[str, object]:
    started = time.monotonic()
    config = load_corridor_config(config_path)
    manifest = create_run_manifest(
        run_id,
        config["project"]["id"],
        "Simulation Agent",
    )
    manifest["mode"] = mode

    try:
        simulation = config["simulation"]
        duration = (
            int(simulation["smoke_duration"])
            if mode == "smoke"
            else int(simulation["production_duration"])
        )
        network = project_root / config["inputs"]["corridor_network"]
        output = run_directory(
            project_root,
            config["outputs"]["runs"],
            run_id,
        )
        output.mkdir(parents=True, exist_ok=True)
        routes = _routes_for_run(
            project_root,
            config["outputs"]["runs"],
            run_id,
            [
                direction
                for direction, definition in config["directions"].items()
                if definition["enabled"]
            ],
        )
        if not network.exists():
            raise FileNotFoundError(f"Network not found: {network}")
        if not routes.exists():
            raise FileNotFoundError(f"Combined route file not found: {routes}")

        template = _simulation_template(
            project_root,
            simulation,
            project_root / config["outputs"]["simulation"],
            mode,
        )
        config_output = output / f"{mode}.sumocfg"
        _write_config(
            template,
            config_output,
            network,
            routes,
            duration,
            int(simulation["step_length"]),
        )

        sumo = resolve_sumo_executable(
            simulation["sumo_executable"],
            project_root,
        )
        completed = subprocess.run(
            [str(sumo), "-c", str(config_output), "--no-step-log", "true"],
            text=True,
            capture_output=True,
            timeout=max(1800, duration * 3),
        )
        if completed.returncode != 0:
            raise RuntimeError(completed.stdout + completed.stderr)

        statistics_path = output / "statistics.xml"
        if not statistics_path.exists():
            raise FileNotFoundError(
                f"SUMO did not create expected statistics output: {statistics_path}"
            )
        metrics = _statistics(statistics_path)
        report = {
            "simulation": f"{mode}_{duration}",
            "status": "PASS",
            "duration_s": duration,
            "sumocfg": str(config_output),
            "network": str(network),
            "routes": str(routes),
            "metrics": metrics,
            "accepted_shortfalls": config.get("accepted_shortfalls", {}),
        }
        report_path = output / f"{mode}_simulation_report.json"
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

        manifest["status"] = "PASS"
        manifest["warnings"] = []
    except Exception as exc:
        manifest["status"] = "FAIL"
        manifest["errors"] = [str(exc)]
        manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
        manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
        manifest_output = project_root / config["outputs"]["runs"] / run_id / "simulation_agent.json"
        write_run_manifest(manifest, manifest_output)
        raise

    manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
    manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
    manifest["accepted_shortfalls"] = config.get("accepted_shortfalls", {})
    manifest["input_files"] = [
        str(config_path),
        str(network),
        str(routes),
        str(template),
    ]
    registered_artifacts = {f"{mode}_simulation_report": report_path}
    if mode == "production":
        registered_artifacts["production_simulation_statistics"] = (
            statistics_path
        )
    artifact_manifest = register_run_artifacts(
        project_root,
        config["outputs"]["runs"],
        run_id,
        "Simulation Agent",
        registered_artifacts,
    )
    manifest_output = project_root / config["outputs"]["runs"] / run_id / "simulation_agent.json"
    manifest["output_files"] = [
        str(report_path),
        str(statistics_path),
        str(config_output),
        str(manifest_output),
    ]
    manifest["output_files"].append(str(artifact_manifest))
    write_run_manifest(manifest, manifest_output)
    return report


def _run_execution_mode(
    project_root: Path,
    config_path: Path,
    network: Path,
    routes: Path,
    output: Path,
    network_artifact_id: str,
    route_artifact_id: str,
    *,
    mode: str,
    validation_artifact_id: str | None = None,
) -> dict[str, object]:
    if mode not in {"smoke", "production"}:
        raise ValueError(f"Unsupported execution simulation mode: {mode!r}")
    if mode == "production" and (
        not isinstance(validation_artifact_id, str)
        or not validation_artifact_id.strip()
    ):
        raise ValueError(
            "Production execution requires a validation artifact ID."
        )
    config = load_corridor_config(config_path)
    simulation = config["simulation"]
    duration = int(
        simulation["smoke_duration"]
        if mode == "smoke"
        else simulation["production_duration"]
    )
    network = network.resolve(strict=True)
    routes = routes.resolve(strict=True)
    output.mkdir(parents=True, exist_ok=True)

    template = _simulation_template(
        project_root,
        simulation,
        project_root / config["outputs"]["simulation"],
        mode,
    )
    config_output = output / f"{mode}.sumocfg"
    _write_config(
        template,
        config_output,
        network,
        routes,
        duration,
        int(simulation["step_length"]),
    )

    sumo = resolve_sumo_executable(
        simulation["sumo_executable"],
        project_root,
    )
    completed = subprocess.run(
        [str(sumo), "-c", str(config_output), "--no-step-log", "true"],
        text=True,
        capture_output=True,
        timeout=max(1800, duration * 3),
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stdout + completed.stderr)

    statistics_path = output / "statistics.xml"
    if not statistics_path.exists():
        raise FileNotFoundError(
            f"SUMO did not create expected statistics output: {statistics_path}"
        )
    report: dict[str, object] = {
        "simulation": f"{mode}_{duration}",
        "status": "PASS",
        "duration_s": duration,
        "sumocfg": str(config_output),
        "network": str(network),
        "routes": str(routes),
        "network_artifact_id": network_artifact_id,
        "route_artifact_id": route_artifact_id,
        "metrics": _statistics(statistics_path),
        "accepted_shortfalls": config.get("accepted_shortfalls", {}),
    }
    if validation_artifact_id is not None:
        report["validation_artifact_id"] = validation_artifact_id
    (output / f"{mode}_simulation_report.json").write_text(
        json.dumps(report, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def run_from_execution(
    project_root: Path,
    config_path: Path,
    network: Path,
    routes: Path,
    output: Path,
    network_artifact_id: str,
    route_artifact_id: str,
) -> dict[str, object]:
    return _run_execution_mode(
        project_root,
        config_path,
        network,
        routes,
        output,
        network_artifact_id,
        route_artifact_id,
        mode="smoke",
    )


def run_production_from_execution(
    project_root: Path,
    config_path: Path,
    network: Path,
    routes: Path,
    output: Path,
    network_artifact_id: str,
    route_artifact_id: str,
    validation_artifact_id: str,
) -> dict[str, object]:
    return _run_execution_mode(
        project_root,
        config_path,
        network,
        routes,
        output,
        network_artifact_id,
        route_artifact_id,
        mode="production",
        validation_artifact_id=validation_artifact_id,
    )


def run_production_from_execution(
    project_root: Path,
    config_path: Path,
    network: Path,
    routes: Path,
    output: Path,
    network_artifact_id: str,
    route_artifact_id: str,
    validation_artifact_id: str,
) -> dict[str, object]:
    return _run_execution_mode(
        project_root,
        config_path,
        network,
        routes,
        output,
        network_artifact_id,
        route_artifact_id,
        mode="production",
        validation_artifact_id=validation_artifact_id,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--run-id", default="20261123_v4_sim")
    parser.add_argument("--mode", choices=("smoke", "production"), default="smoke")
    parser.add_argument("--execution-network", type=Path)
    parser.add_argument("--execution-routes", type=Path)
    parser.add_argument("--execution-output", type=Path)
    parser.add_argument("--network-artifact-id")
    parser.add_argument("--route-artifact-id")
    parser.add_argument("--validation-artifact-id")
    args = parser.parse_args()
    project_root = (
        args.project_root.resolve()
        if args.project_root
        else Path(__file__).resolve().parents[3]
    )
    config_path = args.config.resolve()
    execution_arguments = (
        args.execution_network,
        args.execution_routes,
        args.execution_output,
        args.network_artifact_id,
        args.route_artifact_id,
    )
    if any(value is not None for value in execution_arguments):
        if not all(value is not None for value in execution_arguments):
            parser.error("Execution mode requires all execution artifact arguments.")
        if args.mode == "production":
            if not args.validation_artifact_id:
                parser.error(
                    "Production execution requires --validation-artifact-id."
                )
            report = run_production_from_execution(
                project_root,
                config_path,
                args.execution_network,
                args.execution_routes,
                args.execution_output,
                args.network_artifact_id,
                args.route_artifact_id,
                args.validation_artifact_id,
            )
        else:
            if args.validation_artifact_id:
                parser.error(
                    "--validation-artifact-id is only valid for production."
                )
            report = run_from_execution(
                project_root,
                config_path,
                args.execution_network,
                args.execution_routes,
                args.execution_output,
                args.network_artifact_id,
                args.route_artifact_id,
            )
    else:
        if args.validation_artifact_id:
            parser.error(
                "--validation-artifact-id requires execution-scoped inputs."
            )
        report = run_from_config(
            project_root,
            config_path,
            args.run_id,
            args.mode,
        )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
