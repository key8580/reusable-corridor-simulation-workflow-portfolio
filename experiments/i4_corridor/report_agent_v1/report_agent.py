"""Generate a configuration-driven technical report for a corridor simulation."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from corridor_config import enabled_directions, load_corridor_config
from run_manifest import create_run_manifest, write_run_manifest
from run_artifacts import (
    load_run_artifacts,
    register_run_artifacts,
    run_directory,
)


def _load(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def _project_path(project_root: Path, configured_path: str | Path) -> Path:
    path = Path(configured_path)
    return path if path.is_absolute() else project_root / path


def _configured_run_inputs(
    project_root: Path,
    runs_root: str | Path,
    run_id: str,
) -> dict[str, Path]:
    return load_run_artifacts(
        project_root,
        runs_root,
        run_id,
        required=(
            "validation_report",
            "production_simulation_report",
            "traffic_analysis_summary",
        ),
        optional=("scenario_comparison",),
    )


def _format_value(value: Any) -> str:
    if value is None:
        return "not reported"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.2f}"
    return str(value)


def _direction_endpoints(config: dict[str, Any]) -> list[tuple[str, str, str]]:
    boundaries = config["boundaries"]
    endpoints = []
    for direction in enabled_directions(config):
        definition = config["directions"][direction]
        origin_key = definition["origin_boundary"]
        destination_key = definition["destination_boundary"]
        origin = boundaries[origin_key].get("name") or origin_key
        destination = boundaries[destination_key].get("name") or destination_key
        endpoints.append((direction, str(origin), str(destination)))
    return endpoints


def _scenario_metrics(row: dict[str, Any]) -> dict[str, Any]:
    metrics = row.get("metrics")
    return metrics if isinstance(metrics, dict) else row


def _scenario_status(scenario: dict[str, Any] | None) -> str:
    if scenario is None:
        return "NOT_PROVIDED"
    statuses = [
        row.get("status")
        for row in scenario.get("scenarios", [])
        if isinstance(row, dict)
    ]
    if "FAIL" in statuses:
        return "FAIL"
    if "CONDITIONAL_PASS" in statuses:
        return "CONDITIONAL_PASS"
    return "PASS"


def _build_report(
    config: dict[str, Any],
    validation: dict[str, Any],
    production: dict[str, Any],
    traffic: dict[str, Any],
    scenario: dict[str, Any] | None,
    calibration_status: str,
) -> str:
    project = config["project"]
    directions = _direction_endpoints(config)
    smoke = validation.get("smoke_validation", {})
    baseline = production.get("metrics", {})
    accepted_shortfalls = config.get("accepted_shortfalls") or validation.get(
        "accepted_shortfalls",
        {},
    )
    accepted_simulation_metrics = (
        config.get("accepted_simulation_metrics")
        or validation.get("accepted_simulation_metrics", {})
    )
    baseline_acceptance = config.get("baseline_acceptance", {})
    scenario_rows = scenario.get("scenarios", []) if scenario else []
    limitations = traffic.get("limitations", [])

    lines = [
        f"# {project['name']} Technical Report",
        "",
        "## 1. Executive Summary",
        "",
        (
            f"This report summarizes the configured simulation workflow for "
            f"{project['name']}. It covers the enabled directions, validation "
            "results, production metrics, and any supplied scenario comparison."
        ),
        "",
        "## 2. Study Scope",
        "",
        f"- Project ID: `{project['id']}`",
        f"- Enabled directions: {', '.join(row[0] for row in directions)}",
        f"- Calibration: {calibration_status}",
    ]
    if isinstance(baseline_acceptance, dict) and baseline_acceptance.get(
        "status"
    ):
        lines.extend(
            [
                f"- Baseline acceptance: **{baseline_acceptance['status']}** "
                f"(`{baseline_acceptance.get('run_id', 'not specified')}`)",
            ]
        )
    lines.extend(
        [
            "",
            "| Direction | Origin boundary | Destination boundary |",
            "|---|---|---|",
        ]
    )
    for direction, origin, destination in directions:
        lines.append(f"| {direction} | {origin} | {destination} |")

    lines.extend(
        [
            "",
            "## 3. Validation",
            "",
            f"Validation status: **{validation.get('status', 'not reported')}**.",
            f"Smoke validation status: **{smoke.get('status', 'not reported')}**.",
            "",
            "| Smoke metric | Result |",
            "|---|---:|",
        ]
    )
    for key, label in (
        ("loaded", "Loaded vehicles"),
        ("inserted", "Inserted vehicles"),
        ("arrived", "Arrived vehicles"),
        ("running", "Running vehicles"),
        ("waiting", "Waiting vehicles"),
        ("collisions", "Collisions"),
        ("teleports", "Teleports"),
        ("discarded", "Discarded vehicles"),
    ):
        lines.append(f"| {label} | {_format_value(smoke.get(key))} |")

    route_validation = validation.get("route_validation", {})
    if isinstance(route_validation, dict) and route_validation:
        lines.extend(
            [
                "",
                "| Direction | Route status | Valid / total routes | Demand difference (veh/h) |",
                "|---|---|---:|---:|",
            ]
        )
        for direction in enabled_directions(config):
            route = route_validation.get(direction)
            if not isinstance(route, dict):
                continue
            lines.append(
                f"| {direction} | {route.get('status', 'not reported')} | "
                f"{_format_value(route.get('valid_route_count'))} / "
                f"{_format_value(route.get('od_pair_count'))} | "
                f"{_format_value(route.get('demand_difference_veh_h'))} |"
            )

    lines.extend(
        [
            "",
            "## 4. Accepted Baseline Shortfalls",
            "",
        ]
    )
    if accepted_shortfalls:
        lines.extend(
            [
                "| Config key | Accepted value |",
                "|---|---:|",
            ]
        )
        for key, value in sorted(accepted_shortfalls.items()):
            lines.append(f"| `{key}` | {_format_value(value)} |")
    else:
        lines.append("No accepted shortfalls are recorded in the configuration or validation report.")
    if accepted_simulation_metrics:
        lines.extend(
            [
                "",
                "Accepted simulation metric limits:",
                "",
                "| Config key | Accepted maximum |",
                "|---|---:|",
            ]
        )
        for key, value in sorted(accepted_simulation_metrics.items()):
            lines.append(f"| `{key}` | {_format_value(value)} |")

    lines.extend(
        [
            "",
            "## 5. Production Simulation",
            "",
            f"Simulation: **{production.get('simulation', 'not reported')}** "
            f"(duration: {_format_value(production.get('duration_s'))} seconds).",
            "",
            "| Metric | Result |",
            "|---|---:|",
        ]
    )
    for keys, label in (
        (("loaded",), "Loaded vehicles"),
        (("inserted",), "Inserted vehicles"),
        (("running",), "Running vehicles"),
        (("waiting",), "Waiting vehicles"),
        (("completed_trips",), "Completed trips"),
        (("average_speed_m_s", "mean_speed_m_s"), "Average speed (m/s)"),
        (
            ("average_trip_duration_s", "mean_trip_duration_s"),
            "Average trip duration (s)",
        ),
        (
            ("average_waiting_s", "mean_waiting_s"),
            "Average waiting time (s)",
        ),
        (
            ("average_time_loss_s", "mean_time_loss_s"),
            "Average time loss (s)",
        ),
        (
            ("average_route_length_m", "mean_route_length_m"),
            "Average route length (m)",
        ),
        (("collisions",), "Collisions"),
        (("teleports",), "Teleports"),
        (("real_time_factor",), "Real-time factor"),
    ):
        value = next((baseline[key] for key in keys if key in baseline), None)
        lines.append(f"| {label} | {_format_value(value)} |")

    lines.extend(
        [
            "",
            "## 6. Traffic Analysis",
            "",
            f"Traffic analysis status: **{traffic.get('status', 'not reported')}**.",
        ]
    )
    if limitations:
        lines.extend(["", "Recorded limitations:"])
        lines.extend(f"- {item}" for item in limitations)
    else:
        lines.extend(["", "No traffic-analysis limitations were supplied."])
    flow_balance = traffic.get("end_to_end_flow_balance", {})
    if flow_balance:
        lines.extend(
            [
                "",
                "### End-to-end boundary flow balance",
                "",
                "| Direction | Origin demand | Internal on-ramps | Internal off-ramps | Expected destination | Observed destination | Observed - expected | Status |",
                "|---|---:|---:|---:|---:|---:|---:|---|",
            ]
        )
        for direction in enabled_directions(config):
            balance = flow_balance.get(direction)
            if not isinstance(balance, dict):
                continue
            lines.append(
                f"| {direction} | "
                f"{_format_value(balance.get('origin_boundary_veh_h'))} | "
                f"{_format_value(balance.get('internal_on_ramp_veh_h'))} | "
                f"{_format_value(balance.get('internal_off_ramp_veh_h'))} | "
                f"{_format_value(balance.get('expected_destination_veh_h'))} | "
                f"{_format_value(balance.get('observed_destination_veh_h'))} | "
                f"{_format_value(balance.get('observed_minus_expected_veh_h'))} | "
                f"{balance.get('status', 'not reported')} |"
            )

    lines.extend(["", "## 7. Scenario Results", ""])
    if scenario is None:
        lines.append("No scenario comparison was supplied; no scenario results are reported.")
    elif scenario_rows:
        lines.extend(
            [
                f"Scenario comparison status: **{_scenario_status(scenario)}**.",
                "",
            ]
        )
        if scenario.get("baseline_comparison_status") == "OMITTED_DURATION_MISMATCH":
            lines.append(
                "Baseline deltas were omitted because scenario and baseline "
                "durations differ."
            )
            lines.append("")
        lines.extend(
            [
                "| Scenario | Demand multiplier | Duration (s) | Status | Loaded | Inserted | Waiting | Completed trips | Collisions | Teleports | Mean speed (m/s) |",
                "|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for row in scenario_rows:
            if not isinstance(row, dict):
                continue
            metrics = _scenario_metrics(row)
            lines.append(
                f"| {row.get('scenario', 'not reported')} | "
                f"{_format_value(row.get('demand_multiplier'))} | "
                f"{_format_value(row.get('duration_seconds'))} | "
                f"{row.get('status', 'not reported')} | "
                f"{_format_value(metrics.get('loaded'))} | "
                f"{_format_value(metrics.get('inserted'))} | "
                f"{_format_value(metrics.get('waiting'))} | "
                f"{_format_value(metrics.get('completed_trips'))} | "
                f"{_format_value(metrics.get('collisions'))} | "
                f"{_format_value(metrics.get('teleports'))} | "
                f"{_format_value(metrics.get('mean_speed_m_s'))} |"
            )
    else:
        lines.append("The supplied scenario comparison contains no scenario rows.")

    lines.extend(
        [
            "",
            "## 8. Calibration",
            "",
            (
                "Calibration was disabled by the corridor configuration; "
                "this report makes no field-calibration claim."
                if calibration_status == "DISABLED_BY_CONFIGURATION"
                else f"Calibration status: **{calibration_status}**."
            ),
            "",
            "## 9. Conclusion",
            "",
            (
                f"This report records the simulation outputs for {project['name']} "
                "and the directions configured for this run. Results should be "
                "interpreted with the recorded shortfalls and limitations."
            ),
            "",
        ]
    )
    return "\n".join(lines)


def _legacy_config(corridor: Path) -> dict[str, Any]:
    return {
        "project": {"id": "i4", "name": "I-4 Corridor"},
        "boundaries": {
            "west": {"name": "I-275"},
            "east": {"name": "Florida Turnpike"},
            "north": {"name": "Florida Turnpike"},
            "south": {"name": "I-275"},
        },
        "directions": {
            "EB": {
                "enabled": True,
                "origin_boundary": "west",
                "destination_boundary": "east",
            },
            "WB": {
                "enabled": True,
                "origin_boundary": "east",
                "destination_boundary": "west",
            },
            "NB": {"enabled": False},
            "SB": {"enabled": False},
        },
        "analysis": {"calibration_enabled": True},
        "outputs": {
            "simulation": corridor / "simulation_v1",
            "traffic_analysis": corridor / "traffic_analysis_agent_v1",
            "scenario": corridor / "scenario_analysis_agent_v1",
            "calibration": corridor / "calibration_agent_v1",
        },
        "accepted_shortfalls": {},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corridor", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--scenario-comparison", type=Path)
    parser.add_argument("--run-id", default="20261123_v4_report")
    args = parser.parse_args()

    started = time.monotonic()
    manifest = None
    manifest_output = None
    if args.config:
        project_root = (
            args.project_root.resolve()
            if args.project_root
            else Path(__file__).resolve().parents[3]
        )
        config_path = args.config.resolve()
        config = load_corridor_config(config_path)
        outputs = config["outputs"]
        run_path = run_directory(
            project_root,
            outputs["runs"],
            args.run_id,
        )
        if args.output is None:
            output = run_path / "report"
        else:
            output = _project_path(project_root, args.output)
        output = output.resolve()
        try:
            output.relative_to(run_path)
        except ValueError as exc:
            raise ValueError(
                f"Report output must be inside the run directory "
                f"{run_path}: {output}"
            ) from exc
        manifest = create_run_manifest(
            args.run_id,
            config["project"]["id"],
            "Report Agent",
        )
        manifest_output = (
            _project_path(project_root, outputs["runs"])
            / args.run_id
            / "report_agent.json"
        )
    else:
        if args.corridor is None or args.output is None:
            parser.error("--corridor and --output are required without --config")
        corridor = args.corridor.resolve()
        project_root = (
            args.project_root.resolve()
            if args.project_root
            else corridor.parents[1]
        )
        config_path = None
        config = _legacy_config(corridor)
        output = args.output.resolve()

    output.mkdir(parents=True, exist_ok=True)
    input_files: list[Path] = []
    try:
        simulation_root = _project_path(
            project_root,
            config["outputs"]["simulation"],
        )
        traffic_root = _project_path(
            project_root,
            config["outputs"]["traffic_analysis"],
        )
        scenario_root = _project_path(
            project_root,
            config["outputs"]["scenario"],
        )
        run_artifacts = None
        if config_path is not None:
            run_artifacts = _configured_run_inputs(
                project_root,
                config["outputs"]["runs"],
                args.run_id,
            )
            validation_path = run_artifacts["validation_report"]
            production_path = run_artifacts["production_simulation_report"]
            traffic_path = run_artifacts["traffic_analysis_summary"]
        else:
            validation_path = simulation_root / "validation_report.json"
            production_path = simulation_root / "production_3600_report.json"
            traffic_path = traffic_root / "corridor_performance_summary.json"
        input_files.extend(
            [validation_path, production_path, traffic_path]
        )
        if config_path is not None:
            input_files.insert(0, config_path)
            input_files.append(
                _project_path(project_root, config["outputs"]["runs"])
                / args.run_id
                / "artifacts.json"
            )

        validation = _load(validation_path)
        production = _load(production_path)
        traffic = _load(traffic_path)

        if args.scenario_comparison is not None:
            scenario_path = _project_path(
                project_root,
                args.scenario_comparison,
            )
        elif run_artifacts is not None:
            scenario_path = run_artifacts.get("scenario_comparison")
        else:
            scenario_path = scenario_root / "scenario_comparison.json"
        scenario = None
        if scenario_path is not None and scenario_path.exists():
            scenario = _load(scenario_path)
            input_files.append(scenario_path)
        elif args.scenario_comparison is not None:
            raise FileNotFoundError(
                f"Scenario comparison not found: {scenario_path}"
            )

        calibration_status = "DISABLED_BY_CONFIGURATION"
        if config.get("analysis", {}).get("calibration_enabled", False):
            calibration_root = config["outputs"].get("calibration")
            if not calibration_root:
                raise ValueError(
                    "Calibration is enabled but outputs.calibration is not configured"
                )
            calibration_path = (
                _project_path(project_root, calibration_root)
                / "calibration_report.json"
            )
            calibration = _load(calibration_path)
            calibration_status = str(
                calibration.get("status", "not reported")
            )
            input_files.append(calibration_path)

        report = _build_report(
            config,
            validation,
            production,
            traffic,
            scenario,
            calibration_status,
        )
        project_id = re.sub(
            r"[^A-Za-z0-9_-]+",
            "_",
            str(config["project"]["id"]),
        ).strip("_")
        report_path = output / f"{project_id.upper()}_Technical_Report.md"
        report_path.write_text(report, encoding="utf-8")

        status = {
            "agent": "Report Agent",
            "project_id": config["project"]["id"],
            "status": "PASS",
            "output": str(report_path),
            "publication_status": "LOCAL_ONLY",
            "baseline_acceptance_status": config.get(
                "baseline_acceptance",
                {},
            ).get("status", "NOT_ACCEPTED"),
            "validation_status": validation.get("status", "not reported"),
            "traffic_analysis_status": traffic.get("status", "not reported"),
            "calibration_status": calibration_status,
            "scenario_status": _scenario_status(scenario),
        }
        status_path = output / "report_status.json"
        status_path.write_text(
            json.dumps(status, indent=2) + "\n",
            encoding="utf-8",
        )

        if manifest is not None:
            artifact_manifest = register_run_artifacts(
                project_root,
                config["outputs"]["runs"],
                args.run_id,
                "Report Agent",
                {"report_status": status_path},
            )
            manifest["status"] = "PASS"
            manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
            manifest["runtime_seconds"] = round(
                time.monotonic() - started,
                3,
            )
            manifest["accepted_shortfalls"] = config.get(
                "accepted_shortfalls",
                validation.get("accepted_shortfalls", {}),
            )
            manifest["input_files"] = [
                str(path.resolve()) for path in input_files
            ]
            manifest["output_files"] = [
                str(report_path.resolve()),
                str(status_path.resolve()),
                str(artifact_manifest.resolve()),
                str(manifest_output.resolve()),
            ]
            write_run_manifest(manifest, manifest_output)
        print(json.dumps(status, indent=2))
    except Exception as exc:
        if manifest is not None and manifest_output is not None:
            manifest["status"] = "FAIL"
            manifest["errors"] = [str(exc)]
            manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
            manifest["runtime_seconds"] = round(
                time.monotonic() - started,
                3,
            )
            manifest["input_files"] = [
                str(path.resolve()) for path in input_files
            ]
            write_run_manifest(manifest, manifest_output)
        raise


if __name__ == "__main__":
    main()
