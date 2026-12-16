"""Execution-scoped adapters for existing corridor workflow agents."""

from __future__ import annotations

import copy
import csv
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Mapping

import yaml
from shapely.geometry import LineString, shape

from corridor_config import AGENT_SCRIPT_KEYS, enabled_directions
from run_artifacts import register_run_artifacts
from run_registry import open_registry, register_manifest, register_scenarios
from simulation_readiness import WORKFLOW_ID
from workflow_execution import (
    ArtifactOutput,
    WorkflowExecution,
    run_gated_stage,
)

def _project_path(execution: WorkflowExecution, value: str | Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = execution.project_root / path
    return path.resolve()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sumo_network_edge_ids(network_path: Path) -> set[str]:
    edge_ids: set[str] = set()
    root_element = None
    for event, element in ET.iterparse(network_path, events=("start", "end")):
        if event == "start" and root_element is None:
            root_element = element
            if element.tag != "net":
                raise ValueError("Configured network XML root must be <net>.")
        if event == "end":
            if element.tag == "edge":
                edge_id = element.get("id")
                if edge_id:
                    edge_ids.add(edge_id)
            if element is not root_element:
                element.clear()
    if root_element is None or not edge_ids:
        raise ValueError("Configured network contains no SUMO edges.")
    return edge_ids


def _sumo_network_edge_types(
    network_path: Path,
) -> tuple[dict[str, str], set[tuple[str, str]]]:
    edge_types: dict[str, str] = {}
    connections: set[tuple[str, str]] = set()
    root_tag = None
    for event, element in ET.iterparse(
        network_path,
        events=("start", "end"),
    ):
        if event == "start" and root_tag is None:
            root_tag = element.tag
            if root_tag != "net":
                raise ValueError("Configured network XML root must be <net>.")
        elif event == "end":
            if element.tag == "edge":
                edge_id = element.get("id")
                if edge_id:
                    edge_types[edge_id] = element.get("type", "")
            elif element.tag == "connection":
                source = element.get("from")
                destination = element.get("to")
                if source and destination:
                    connections.add((source, destination))
            element.clear()
    if root_tag is None or not edge_types:
        raise ValueError("Configured network contains no SUMO edges.")
    return edge_types, connections


def _directional_corridor_edges(
    network_path: Path,
    corridor_sequence_path: Path,
    buffer_m: float,
    directions: Mapping[str, Mapping[str, Any]],
    excluded_edge_ids: set[str],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    data = json.loads(corridor_sequence_path.read_text(encoding="utf-8"))
    if data.get("type") == "FeatureCollection":
        features = data.get("features")
        if not isinstance(features, list) or len(features) != 1:
            raise ValueError(
                "Directional route constraints require one ordered corridor "
                "sequence feature."
            )
        corridor_data = features[0].get("geometry")
    elif data.get("type") == "Feature":
        corridor_data = data.get("geometry")
    else:
        corridor_data = data
    corridor = shape(corridor_data)
    if not isinstance(corridor, LineString) or corridor.length <= 0:
        raise ValueError(
            "Directional route constraints require a non-empty corridor LineString."
        )

    orders: dict[str, int] = {}
    for direction, direction_config in directions.items():
        order = direction_config.get("corridor_order")
        if order not in {"ascending", "descending"}:
            raise ValueError(
                f"Configured {direction} corridor_order must be ascending "
                "or descending."
            )
        orders[direction] = 1 if order == "ascending" else -1

    net_offset: tuple[float, float] | None = None
    mainline_edges: dict[str, set[str]] = {
        direction: set() for direction in directions
    }
    connector_edges: dict[str, set[str]] = {
        direction: set() for direction in directions
    }
    corridor_buffer = corridor.buffer(buffer_m)
    node_positions: dict[str, tuple[float, float]] = {}
    for _, element in ET.iterparse(network_path, events=("end",)):
        if element.tag == "junction":
            node_id = element.get("id")
            try:
                x = float(element.get("x", ""))
                y = float(element.get("y", ""))
            except ValueError:
                x = y = math.nan
            if (
                node_id
                and math.isfinite(x)
                and math.isfinite(y)
            ):
                node_positions[node_id] = (x, y)
        element.clear()

    for event, element in ET.iterparse(
        network_path,
        events=("start", "end"),
    ):
        if event == "start" and element.tag == "net":
            continue
        if event != "end":
            continue
        if element.tag == "location":
            raw_offset = element.get("netOffset")
            if raw_offset is None:
                raise ValueError("Configured network location has no netOffset.")
            values = raw_offset.split(",")
            if len(values) != 2:
                raise ValueError("Configured network netOffset is invalid.")
            try:
                net_offset = (float(values[0]), float(values[1]))
            except ValueError as exc:
                raise ValueError("Configured network netOffset is invalid.") from exc
            if not all(math.isfinite(value) for value in net_offset):
                raise ValueError("Configured network netOffset must be finite.")
        elif element.tag == "edge":
            edge_id = element.get("id")
            edge_shape = element.get("shape")
            if not edge_shape:
                lane = element.find("lane")
                edge_shape = lane.get("shape") if lane is not None else None
            if not edge_shape:
                start = node_positions.get(element.get("from", ""))
                end = node_positions.get(element.get("to", ""))
                if start is not None and end is not None:
                    edge_shape = (
                        f"{start[0]},{start[1]} {end[0]},{end[1]}"
                    )
            if (
                edge_id
                and edge_id not in excluded_edge_ids
                and element.get("type")
                in {"highway.motorway", "highway.motorway_link"}
                and edge_shape
                and net_offset is not None
            ):
                points = []
                for point in edge_shape.split():
                    coordinates = point.split(",")
                    if len(coordinates) < 2:
                        points = []
                        break
                    try:
                        x, y = float(coordinates[0]), float(coordinates[1])
                    except ValueError:
                        points = []
                        break
                    if not math.isfinite(x) or not math.isfinite(y):
                        points = []
                        break
                    points.append((x - net_offset[0], y - net_offset[1]))
                if len(points) >= 2:
                    edge_line = LineString(points)
                    if edge_line.length > 0 and edge_line.distance(
                        corridor
                    ) <= buffer_m:
                        position = corridor.project(
                            edge_line.interpolate(edge_line.length / 2)
                        )
                        tangent_start = corridor.interpolate(
                            max(0.0, position - 5.0)
                        )
                        tangent_end = corridor.interpolate(
                            min(corridor.length, position + 5.0)
                        )
                        edge_start = edge_line.interpolate(
                            max(0.0, edge_line.length / 2 - 5.0)
                        )
                        edge_end = edge_line.interpolate(
                            min(edge_line.length, edge_line.length / 2 + 5.0)
                        )
                        tangent_x = tangent_end.x - tangent_start.x
                        tangent_y = tangent_end.y - tangent_start.y
                        edge_x = edge_end.x - edge_start.x
                        edge_y = edge_end.y - edge_start.y
                        denominator = math.hypot(
                            tangent_x, tangent_y
                        ) * math.hypot(edge_x, edge_y)
                        if denominator > 0:
                            alignment = (
                                tangent_x * edge_x + tangent_y * edge_y
                            ) / denominator
                            if abs(alignment) >= 0.5:
                                edge_sets = (
                                    mainline_edges
                                    if element.get("type") == "highway.motorway"
                                    else connector_edges
                                )
                                for direction, direction_sign in orders.items():
                                    if alignment * direction_sign > 0:
                                        edge_sets[direction].add(edge_id)
            element.clear()
    if net_offset is None:
        raise ValueError("Configured network has no location netOffset.")
    if any(not edge_ids for edge_ids in mainline_edges.values()):
        raise ValueError(
            "Could not identify direction-specific mainline edges from the "
            "corridor sequence and network geometry."
        )
    return mainline_edges, connector_edges


def _input_reference(
    execution: WorkflowExecution,
    value: str | Path,
    *,
    provenance: str,
) -> dict[str, Any]:
    path = _project_path(execution, value)
    try:
        relative = path.relative_to(execution.project_root).as_posix()
    except ValueError:
        return {
            "kind": "external_input",
            "path": str(path),
            "required": True,
            "provenance": provenance,
        }
    return {"kind": "project_input", "path": relative, "required": True}


def _configured_input_references(
    execution: WorkflowExecution,
    config_path: str | Path,
    input_keys: tuple[str, ...],
) -> tuple[dict[str, Any], ...]:
    inputs = execution.config.get("inputs")
    if not isinstance(inputs, Mapping):
        raise ValueError("Corridor configuration inputs must be a mapping.")
    references = [
        _input_reference(
            execution,
            config_path,
            provenance="Source corridor configuration for this execution.",
        )
    ]
    for key in input_keys:
        value = inputs.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Configured input {key!r} is missing.")
        references.append(
            _input_reference(
                execution,
                value,
                provenance=f"Configured corridor input {key}.",
            )
        )
    return tuple(references)


def _preparation_review_references(
    execution: WorkflowExecution,
) -> tuple[dict[str, Any], ...]:
    preparation = execution.config.get("preparation")
    if not isinstance(preparation, Mapping) or preparation.get("required") is not True:
        return ()
    inputs = execution.config.get("inputs")
    if not isinstance(inputs, Mapping):
        raise ValueError("G0 preparation requires configured inputs.")
    manifest_value = inputs.get("preparation_manifest")
    review_value = inputs.get("preparation_acceptance")
    if not isinstance(manifest_value, str) or not manifest_value.strip():
        raise ValueError("G0 preparation_manifest is missing.")
    if not isinstance(review_value, str) or not review_value.strip():
        raise ValueError("G0 preparation_acceptance is missing.")

    def project_file(value: str, label: str) -> Path:
        path = _project_path(execution, value)
        try:
            path.relative_to(execution.project_root)
        except ValueError as exc:
            raise ValueError(f"G0 {label} must remain inside the project root.") from exc
        if not path.is_file():
            raise FileNotFoundError(f"G0 {label} is not a file: {path}")
        return path

    manifest_path = project_file(manifest_value, "preparation_manifest")
    review_path = project_file(review_value, "preparation_acceptance")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    review = json.loads(review_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, Mapping) or not isinstance(review, Mapping):
        raise ValueError("G0 preparation manifest and acceptance must be JSON objects.")
    if (
        manifest.get("schema_version") != 1
        or manifest.get("corridor_id") != execution.corridor_id
        or manifest.get("run_id") != preparation.get("run_id")
        or manifest.get("status") != "PENDING_REVIEW"
    ):
        raise ValueError("G0 preparation manifest does not match this execution.")
    if (
        review.get("schema_version") != 1
        or review.get("corridor_id") != execution.corridor_id
        or review.get("run_id") != preparation.get("run_id")
        or review.get("review_scope") != "G0_corridor_inputs"
        or review.get("decision") != "accept"
        or not isinstance(review.get("reviewer"), str)
        or not review.get("reviewer", "").strip()
        or not isinstance(review.get("review_notes"), str)
        or not review.get("review_notes", "").strip()
    ):
        raise ValueError("G0 preparation acceptance does not match this execution.")

    raw_inputs = manifest.get("raw_inputs")
    reviewed_raw = review.get("raw_input_sha256")
    if not isinstance(raw_inputs, Mapping) or not isinstance(reviewed_raw, Mapping):
        raise ValueError("G0 preparation raw-input checksums are missing.")
    if set(raw_inputs) != set(reviewed_raw):
        raise ValueError("G0 accepted raw-input list does not match its manifest.")
    for key, record in raw_inputs.items():
        if not isinstance(record, Mapping):
            raise ValueError(f"G0 raw-input record {key!r} is invalid.")
        raw_path = record.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"G0 raw-input record {key!r} has no path.")
        path = project_file(raw_path, f"raw input {key}")
        expected = record.get("sha256")
        if (
            not isinstance(expected, str)
            or reviewed_raw.get(key) != expected
            or _sha256_file(path) != expected
        ):
            raise ValueError(f"G0 raw input {key!r} changed after generation.")

    generated = manifest.get("generated_outputs")
    reviewed_outputs = review.get("generated_output_sha256")
    if not isinstance(generated, Mapping) or not isinstance(reviewed_outputs, Mapping):
        raise ValueError("G0 generated-output checksums are missing.")
    if set(generated) != set(reviewed_outputs):
        raise ValueError("G0 accepted output list does not match its manifest.")
    for key, record in generated.items():
        if not isinstance(record, Mapping):
            raise ValueError(f"G0 generated-output record {key!r} is invalid.")
        output_value = record.get("path")
        if not isinstance(output_value, str) or not output_value.strip():
            raise ValueError(f"G0 generated-output record {key!r} has no path.")
        path = project_file(output_value, f"generated output {key}")
        expected = reviewed_outputs.get(key)
        if not isinstance(expected, str) or _sha256_file(path) != expected:
            raise ValueError(f"G0 generated output {key!r} changed after acceptance.")
        configured_key = key if key != "ramp_review_candidates" else None
        if configured_key is not None:
            configured_path = inputs.get(configured_key)
            if (
                not isinstance(configured_path, str)
                or project_file(configured_path, configured_key) != path
            ):
                raise ValueError(
                    f"Configured {configured_key!r} does not match the G0 output."
                )

    baseline_acceptance = execution.config.get("baseline_acceptance")
    if (
        not isinstance(baseline_acceptance, Mapping)
        or str(baseline_acceptance.get("status", "")).upper()
        not in {"ACCEPTED", "ACCEPTED_BY_USER"}
        or baseline_acceptance.get("run_id") != preparation.get("run_id")
    ):
        raise ValueError("G0 network baseline acceptance is missing or mismatched.")
    acceptance_value = baseline_acceptance.get("acceptance_record")
    if not isinstance(acceptance_value, str) or not acceptance_value.strip():
        raise ValueError("G0 network baseline acceptance record is missing.")
    acceptance_path = project_file(acceptance_value, "network baseline acceptance")
    network_acceptance = json.loads(
        acceptance_path.read_text(encoding="utf-8")
    )
    network_value = inputs.get("corridor_network")
    if not isinstance(network_acceptance, Mapping) or not isinstance(
        network_value, str
    ):
        raise ValueError("G0 network baseline acceptance record is invalid.")
    network_path = project_file(network_value, "corridor_network")
    network_record = generated.get("corridor_network")
    accepted_network_value = network_acceptance.get("baseline_network")
    if not isinstance(accepted_network_value, str) or not accepted_network_value.strip():
        raise ValueError("G0 network acceptance has no baseline network path.")
    if (
        not isinstance(network_record, Mapping)
        or network_acceptance.get("run_id") != preparation.get("run_id")
        or network_acceptance.get("project_id") != execution.corridor_id
        or network_acceptance.get("acceptance_status") != "accepted"
        or network_acceptance.get("accepted_by_user") is not True
        or network_acceptance.get("acceptance_scope") != "network baseline only"
        or network_acceptance.get("preparation_review")
        != review_path.relative_to(execution.project_root).as_posix()
        or _project_path(execution, accepted_network_value) != network_path
        or network_acceptance.get("baseline_network_sha256")
        != reviewed_outputs.get("corridor_network")
    ):
        raise ValueError("G0 network acceptance does not match the reviewed network.")

    return (
        _input_reference(
            execution,
            manifest_path,
            provenance="G0 raw-source and generated-candidate manifest.",
        ),
        _input_reference(
            execution,
            review_path,
            provenance="User review and checksum acceptance of G0 outputs.",
        ),
    )


def _write_execution_config(
    execution: WorkflowExecution,
    stage_root: Path,
    *,
    data_output: bool = False,
    agent_runs_root: Path | None = None,
) -> Path:
    config = copy.deepcopy(dict(execution.config))
    outputs = config.setdefault("outputs", {})
    if not isinstance(outputs, dict):
        raise ValueError("Corridor configuration outputs must be a mapping.")
    legacy_runs = (
        agent_runs_root.resolve()
        if agent_runs_root is not None
        else execution.run_root / "legacy-agent-runs"
    )
    try:
        legacy_runs.relative_to(execution.run_root)
    except ValueError as exc:
        raise ValueError("Legacy agent runs must remain inside this execution.") from exc
    outputs["runs"] = legacy_runs.relative_to(execution.project_root).as_posix()
    if data_output:
        data_output_root = stage_root / "data_agent"
        outputs["data_agent"] = data_output_root.relative_to(
            execution.project_root
        ).as_posix()
    config_path = stage_root / "execution_config.yaml"
    config_path.write_text(
        yaml.safe_dump(config, sort_keys=False),
        encoding="utf-8",
    )
    return config_path


def _run_agent(
    command: list[str],
    project_root: Path,
    agent: str,
    *,
    timeout: int | None = None,
) -> None:
    completed = subprocess.run(
        command,
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        details = completed.stderr.strip() or completed.stdout.strip()
        raise RuntimeError(
            f"{agent} exited with code {completed.returncode}"
            + (f": {details}" if details else ".")
        )


def _agent_script(execution: WorkflowExecution, relative_path: str) -> Path:
    path = (execution.project_root / relative_path).resolve(strict=True)
    try:
        path.relative_to(execution.project_root)
    except ValueError as exc:
        raise ValueError("Agent script must remain inside the project root.") from exc
    if not path.is_file():
        raise ValueError(f"Agent script is not a file: {path}")
    return path


def _configured_agent_script(execution: WorkflowExecution, key: str) -> Path:
    if key not in AGENT_SCRIPT_KEYS:
        raise ValueError(f"Unknown configured agent script key: {key!r}")
    agents = execution.config.get("agents")
    value = agents.get(key) if isinstance(agents, Mapping) else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Configured agent script {key!r} is missing.")
    return _agent_script(execution, value)


def run_corridor_definition_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Run G1 and bind the existing boundary agent to this execution."""
    config_reference = _input_reference(
        execution,
        config_path,
        provenance="Source corridor configuration for this execution.",
    )
    inputs = execution.config.get("inputs")
    aadt_path = inputs.get("gis_aadt") if isinstance(inputs, Mapping) else None
    if not isinstance(aadt_path, str) or not aadt_path.strip():
        raise ValueError("Configured input 'gis_aadt' is missing.")
    aadt_reference = _input_reference(
        execution,
        aadt_path,
        provenance="Configured AADT dataset used for corridor validation.",
    )
    preparation_references = _preparation_review_references(execution)
    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        script = _configured_agent_script(execution, "corridor_definition")
        execution_config = _write_execution_config(execution, stage_root)
        report_path = stage_root / "corridor_definition_report.json"
        _run_agent(
            [
                sys.executable,
                str(script),
                "--config",
                str(execution_config),
                "--project-root",
                str(execution.project_root),
                "--run-id",
                execution.run_id,
                "--output",
                str(report_path),
            ],
            execution.project_root,
            "Corridor Definition Agent",
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        configured_directions = enabled_directions(dict(execution.config))
        if (
            report.get("status") != "validated"
            or report.get("project", {}).get("id") != execution.corridor_id
            or report.get("enabled_directions") != configured_directions
        ):
            raise ValueError(
                "Corridor Definition Agent output does not match the execution config."
            )
        report["definition_status"] = report["status"]
        report["status"] = "PASS"
        report["corridor_id"] = execution.corridor_id
        report_path.write_text(
            json.dumps(report, indent=2) + "\n",
            encoding="utf-8",
        )
        return {
            "g1_execution_config": ArtifactOutput(
                execution_config,
                "Workflow Adapter",
                "application/yaml",
                agent_output=False,
            ),
            "corridor_definition_report": ArtifactOutput(
                report_path,
                "Corridor Definition Agent",
                "application/json",
                inputs=("g1_execution_config",),
            ),
        }

    return run_gated_stage(
        execution,
        "G1",
        "Corridor Definition Agent",
        operation,
        input_references=(
            config_reference,
            aadt_reference,
            *preparation_references,
        ),
    )


def run_data_preparation_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Run G2 into an execution-local directory and link its G1 dependency."""
    configured_directions = enabled_directions(dict(execution.config))
    references = _configured_input_references(
        execution,
        config_path,
        ("gis_aadt", "gis_truck_volume", "corridor_sequence"),
    )

    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        artifact_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        report_record = artifact_manifest.get("artifacts", {}).get(
            "corridor_definition_report"
        )
        if not isinstance(report_record, dict):
            raise ValueError(
                "G2 requires this execution's corridor definition report."
            )
        report_path = (execution.run_root / report_record["path"]).resolve(strict=True)
        try:
            report_path.relative_to(execution.run_root)
        except ValueError as exc:
            raise ValueError("G1 report is outside this execution root.") from exc
        corridor_report = json.loads(report_path.read_text(encoding="utf-8"))
        if (
            corridor_report.get("corridor_id") != execution.corridor_id
            or corridor_report.get("enabled_directions") != configured_directions
        ):
            raise ValueError(
                "G1 report does not match this execution's corridor config."
            )
        script = _configured_agent_script(execution, "data_preparation")
        execution_config = _write_execution_config(
            execution,
            stage_root,
            data_output=True,
        )
        data_output_root = stage_root / "data_agent"
        _run_agent(
            [
                sys.executable,
                str(script),
                "--config",
                str(execution_config),
                "--project-root",
                str(execution.project_root),
                "--run-id",
                execution.run_id,
            ],
            execution.project_root,
            "Data Agent",
        )
        summary_path = stage_root / "data_agent" / "data_agent_summary.json"
        summaries = json.loads(summary_path.read_text(encoding="utf-8"))
        if not isinstance(summaries, dict) or any(
            direction not in summaries for direction in configured_directions
        ):
            raise ValueError("Data Agent output does not cover enabled directions.")
        statuses = [
            summaries[direction].get("status")
            for direction in configured_directions
            if isinstance(summaries[direction], dict)
        ]
        if len(statuses) != len(configured_directions):
            raise ValueError("Data Agent produced an invalid direction summary.")
        status = (
            "FAIL"
            if any(value == "FAIL" for value in statuses)
            else "CONDITIONAL_PASS"
            if any(value == "CONDITIONAL_PASS" for value in statuses)
            else "PASS"
            if all(value == "PASS" for value in statuses)
            else "FAIL"
        )
        summary = {
            "status": status,
            "corridor_id": execution.corridor_id,
            "enabled_directions": configured_directions,
            "directions": summaries,
        }
        summary_path.write_text(
            json.dumps(summary, indent=2) + "\n",
            encoding="utf-8",
        )
        data_artifacts = {}
        data_summary_output = None
        for path in sorted(data_output_root.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(data_output_root)
            if relative.as_posix() == "data_agent_summary.json":
                data_summary_output = ArtifactOutput(
                    path,
                    "Data Agent",
                    "application/json",
                    inputs=("corridor_definition_report", "g2_execution_config"),
                )
                continue
            else:
                stem = "_".join(relative.with_suffix("").parts).lower()
                name = "data_" + re.sub(r"[^a-z0-9_]+", "_", stem).strip("_")
            media_type = {
                ".csv": "text/csv",
                ".geojson": "application/geo+json",
                ".json": "application/json",
            }.get(path.suffix.lower(), "application/octet-stream")
            data_artifacts[name] = ArtifactOutput(
                path,
                "Data Agent",
                media_type,
                inputs=("corridor_definition_report", "g2_execution_config"),
            )
        if data_summary_output is None:
            raise FileNotFoundError(
                f"Data Agent summary is missing: {summary_path}"
            )
        artifacts = {
            "g2_execution_config": ArtifactOutput(
                execution_config,
                "Workflow Adapter",
                "application/yaml",
                agent_output=False,
            ),
            **data_artifacts,
            "data_summary": data_summary_output,
        }
        return artifacts

    return run_gated_stage(
        execution,
        "G2",
        "Data Agent",
        operation,
        input_references=references,
    )


def run_network_baseline_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Register and validate the already accepted network without regenerating it."""
    inputs = execution.config.get("inputs")
    network_value = (
        inputs.get("corridor_network") if isinstance(inputs, Mapping) else None
    )
    if not isinstance(network_value, str) or not network_value.strip():
        raise ValueError("Configured input 'corridor_network' is missing.")
    network_source = _project_path(execution, network_value).resolve(strict=True)
    if not network_source.is_file():
        raise ValueError(f"Configured corridor network is not a file: {network_source}")

    simulation = execution.config.get("simulation")
    sumo_value = (
        simulation.get("sumo_executable")
        if isinstance(simulation, Mapping)
        else None
    )
    if not isinstance(sumo_value, str) or not sumo_value.strip():
        raise ValueError("Configured simulation.sumo_executable is missing.")
    sumo_path = Path(sumo_value).expanduser()
    if not sumo_path.is_absolute():
        project_sumo_path = execution.project_root / sumo_path
        if project_sumo_path.is_file():
            sumo_path = project_sumo_path
        else:
            resolved_executable = shutil.which(sumo_value)
            if resolved_executable is None:
                raise FileNotFoundError(
                    f"Configured SUMO executable was not found: {sumo_value}"
                )
            sumo_path = Path(resolved_executable)
    sumo_path = sumo_path.resolve(strict=True)
    if not sumo_path.is_file():
        raise ValueError(f"Configured SUMO executable is not a file: {sumo_path}")

    network_sha256 = _sha256_file(network_source)
    project = execution.config.get("project")
    project_name = (
        project.get("name")
        if isinstance(project, Mapping) and isinstance(project.get("name"), str)
        else execution.corridor_id
    )
    config_reference = _input_reference(
        execution,
        config_path,
        provenance="Source corridor configuration for this execution.",
    )
    network_reference = _input_reference(
        execution,
        network_source,
        provenance=f"Previously accepted {project_name} network baseline.",
    )
    network_reference["sha256"] = network_sha256
    baseline_acceptance = execution.config.get("baseline_acceptance")
    preparation = execution.config.get("preparation")
    if (
        isinstance(preparation, Mapping)
        and preparation.get("required") is True
        and baseline_acceptance is None
    ):
        raise ValueError(
            "A generated G0 network candidate requires explicit network acceptance."
        )
    acceptance_reference = None
    acceptance_run_id = (
        baseline_acceptance.get("run_id")
        if isinstance(baseline_acceptance, Mapping)
        else None
    )
    acceptance_record_value = (
        baseline_acceptance.get("acceptance_record")
        if isinstance(baseline_acceptance, Mapping)
        else None
    )
    if isinstance(acceptance_record_value, str) and acceptance_record_value.strip():
        acceptance_reference = _input_reference(
            execution,
            acceptance_record_value,
            provenance=f"Recorded user acceptance for the {project_name} network baseline.",
        )
    network_id = str(uuid.uuid4())
    configured_directions = enabled_directions(dict(execution.config))

    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        acceptance_evidence: dict[str, Any] = {
            "kind": "configured_baseline_reference",
            "statement": (
                f"The configured {project_name} network is registered as the "
                "baseline for this execution."
            ),
        }
        source_acceptance_path = None
        if baseline_acceptance is not None:
            if not isinstance(baseline_acceptance, Mapping):
                raise ValueError("baseline_acceptance must be a mapping.")
            if not isinstance(acceptance_run_id, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_-]*",
                acceptance_run_id,
            ):
                raise ValueError(
                    "baseline_acceptance.run_id must be a valid project run ID."
                )
            if str(baseline_acceptance.get("status", "")).upper() not in {
                "ACCEPTED",
                "ACCEPTED_BY_USER",
            }:
                raise ValueError(
                    "The configured network baseline is not marked accepted."
                )
            if (
                not isinstance(acceptance_record_value, str)
                or not acceptance_record_value.strip()
            ):
                raise ValueError(
                    "baseline_acceptance.acceptance_record must be configured."
                )
            acceptance_record_relative = Path(acceptance_record_value)
            if (
                acceptance_record_relative.is_absolute()
                or ".." in acceptance_record_relative.parts
            ):
                raise ValueError(
                    "baseline_acceptance.acceptance_record must be project-relative."
                )
            source_acceptance_path = _project_path(
                execution,
                acceptance_record_relative,
            ).resolve(strict=True)
            try:
                source_acceptance_path.relative_to(execution.runs_root.resolve())
            except ValueError as exc:
                raise ValueError(
                    "The source baseline acceptance must remain inside outputs.runs."
                ) from exc
            source_acceptance = json.loads(
                source_acceptance_path.read_text(encoding="utf-8")
            )
            source_network_path = source_acceptance.get("baseline_network")
            source_network_sha256 = source_acceptance.get(
                "baseline_network_sha256"
            )
            if (
                source_acceptance.get("run_id") != acceptance_run_id
                or source_acceptance.get("project_id") != execution.corridor_id
                or source_acceptance.get("acceptance_status") != "accepted"
                or source_acceptance.get("accepted_by_user") is not True
                or source_acceptance.get("acceptance_scope")
                != "network baseline only"
                or not isinstance(source_network_path, str)
                or _project_path(execution, source_network_path) != network_source
                or not isinstance(source_network_sha256, str)
                or source_network_sha256.lower() != network_sha256
            ):
                raise ValueError(
                    "The recorded baseline acceptance does not match the "
                    "configured network and corridor."
                )
            acceptance_evidence = {
                "kind": "prior_user_acceptance_record",
                "source_run_id": acceptance_run_id,
                "source_acceptance_path": source_acceptance_path.relative_to(
                    execution.project_root
                ).as_posix(),
                "source_acceptance_sha256": _sha256_file(
                    source_acceptance_path
                ),
                "accepted_at": source_acceptance.get("accepted_at"),
            }

        network_copy = stage_root / network_source.name
        shutil.copyfile(network_source, network_copy)
        if _sha256_file(network_copy) != network_sha256:
            raise ValueError(
                "Execution network copy does not match the accepted baseline."
            )

        edge_ids = _sumo_network_edge_ids(network_copy)

        directions = execution.config.get("directions")
        if not isinstance(directions, Mapping):
            raise ValueError("Corridor configuration directions must be a mapping.")
        boundary_edges: set[str] = set()
        for direction in configured_directions:
            direction_config = directions.get(direction)
            if not isinstance(direction_config, Mapping):
                raise ValueError(f"Enabled direction {direction!r} is missing.")
            for key in ("origin_edges", "destination_edges"):
                values = direction_config.get(key, [])
                if not isinstance(values, list) or any(
                    not isinstance(value, str) or not value.strip()
                    for value in values
                ):
                    raise ValueError(
                        f"Configured {direction} {key} must be a list of edge IDs."
                    )
                boundary_edges.update(values)
        missing_edges = sorted(boundary_edges - edge_ids)
        if missing_edges:
            raise ValueError(
                "Accepted network is missing configured boundary edges: "
                + ", ".join(missing_edges)
            )

        completed = subprocess.run(
            [
                str(sumo_path),
                "--net-file",
                str(network_copy),
                "--end",
                "0",
                "--no-step-log",
                "true",
                "--duration-log.disable",
                "true",
            ],
            cwd=execution.project_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            details = completed.stderr.strip() or completed.stdout.strip()
            raise RuntimeError(
                f"SUMO could not load the accepted network (exit "
                f"{completed.returncode})"
                + (f": {details}" if details else ".")
            )
        sumo_warnings = [
            line.strip()
            for line in (completed.stdout + "\n" + completed.stderr).splitlines()
            if line.strip().startswith("Warning:")
        ]

        summary_path = stage_root / "network_summary.json"
        summary_path.write_text(
            json.dumps(
                {
                    "status": "PASS",
                    "corridor_id": execution.corridor_id,
                    "network_artifact_id": network_id,
                    "network_sha256": network_sha256,
                    "source_network": network_reference["path"],
                    "edge_count": len(edge_ids),
                    "configured_boundary_edges": sorted(boundary_edges),
                    "sumo_load_status": "PASS",
                    "sumo_warnings": sumo_warnings,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        acceptance_path = stage_root / "baseline_acceptance.json"
        acceptance_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "corridor_id": execution.corridor_id,
                    "decisions": [
                        {
                            "scope": "network_baseline",
                            "status": "accepted",
                            "subject": {
                                "artifact_id": network_id,
                                "sha256": network_sha256,
                            },
                            "evidence": acceptance_evidence,
                        }
                    ],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return {
            "network": ArtifactOutput(
                network_copy,
                "Accepted Network Baseline",
                "application/xml",
                artifact_id=network_id,
            ),
            "network_summary": ArtifactOutput(
                summary_path,
                "SUMO Network Load Check",
                "application/json",
                inputs=("network",),
            ),
            "baseline_acceptance": ArtifactOutput(
                acceptance_path,
                "Baseline Acceptance",
                "application/json",
                inputs=("network",),
            ),
        }

    return run_gated_stage(
        execution,
        "G3",
        "Accepted Network Baseline",
        operation,
        input_references=(
            (config_reference, network_reference, acceptance_reference)
            if acceptance_reference is not None
            else (config_reference, network_reference)
        ),
    )


def run_ramp_mapping_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Audit configured ramp mappings against inventory and this run's network."""
    references = _configured_input_references(
        execution,
        config_path,
        ("ramp_mapping", "ramp_inventory"),
    )
    inputs = execution.config["inputs"]
    mapping_source = _project_path(execution, inputs["ramp_mapping"]).resolve(
        strict=True
    )
    inventory_source = _project_path(execution, inputs["ramp_inventory"]).resolve(
        strict=True
    )
    if not mapping_source.is_file() or not inventory_source.is_file():
        raise ValueError("Ramp mapping and inventory inputs must be files.")
    references[1]["sha256"] = _sha256_file(mapping_source)
    references[2]["sha256"] = _sha256_file(inventory_source)
    review_value = inputs.get("ramp_mapping_review")
    review_source = None
    if isinstance(review_value, str) and review_value.strip():
        candidate = _project_path(execution, review_value)
        if candidate.is_file():
            review_source = candidate.resolve(strict=True)
            review_reference = _input_reference(
                execution,
                review_source,
                provenance="Manual G4 ramp-mapping review record.",
            )
            review_reference["sha256"] = _sha256_file(review_source)
            references = references + (review_reference,)
    configured_directions = enabled_directions(dict(execution.config))

    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        artifact_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        artifacts = artifact_manifest.get("artifacts")
        if not isinstance(artifacts, dict):
            raise ValueError("Execution artifact manifest has no artifact mapping.")

        def artifact_file(name: str) -> tuple[dict[str, Any], Path]:
            record = artifacts.get(name)
            if not isinstance(record, dict):
                raise ValueError(f"G4 requires this execution's {name!r} artifact.")
            relative = record.get("path")
            if not isinstance(relative, str) or not relative.strip():
                raise ValueError(f"Execution artifact {name!r} has no path.")
            path = (execution.run_root / relative).resolve(strict=True)
            try:
                path.relative_to(execution.run_root)
            except ValueError as exc:
                raise ValueError(
                    f"Execution artifact {name!r} is outside this run."
                ) from exc
            expected_hash = record.get("sha256")
            if not isinstance(expected_hash, str) or _sha256_file(path) != expected_hash:
                raise ValueError(f"Execution artifact {name!r} checksum mismatch.")
            return record, path

        network_record, network_path = artifact_file("network")
        data_summary_record, data_summary_path = artifact_file("data_summary")
        data_summary = json.loads(data_summary_path.read_text(encoding="utf-8"))
        if (
            not isinstance(data_summary, dict)
            or data_summary.get("status") not in {"PASS", "CONDITIONAL_PASS"}
            or data_summary.get("corridor_id") != execution.corridor_id
            or data_summary.get("enabled_directions") != configured_directions
        ):
            raise ValueError("G4 requires a passing data summary for this corridor.")
        network_edge_ids = _sumo_network_edge_ids(network_path)

        mapping_source_copy = stage_root / mapping_source.name
        mapping_is_json = mapping_source.suffix.lower() == ".json"
        mapping_copy = (
            stage_root / "ramp_mapping_input.csv"
            if mapping_is_json
            else mapping_source_copy
        )
        network_source = None
        if mapping_is_json:
            network_value = inputs.get("corridor_network")
            if not isinstance(network_value, str) or not network_value.strip():
                raise ValueError("Configured input 'corridor_network' is missing.")
            network_source = _project_path(execution, network_value).resolve(
                strict=True
            )
        inventory_copy = stage_root / inventory_source.name
        shutil.copyfile(mapping_source, mapping_source_copy)
        shutil.copyfile(inventory_source, inventory_copy)
        if (
            _sha256_file(mapping_source_copy) != references[1]["sha256"]
            or _sha256_file(inventory_copy) != references[2]["sha256"]
        ):
            raise ValueError("Ramp input snapshots do not match their source files.")

        def normalized_ramp_role(value: Any) -> str:
            role = str(value or "").strip().upper()
            return f"{role}_RAMP" if role in {"ON", "OFF"} else role

        if mapping_is_json:
            mapping_document = json.loads(
                mapping_source_copy.read_text(encoding="utf-8")
            )
            mapping_records = (
                mapping_document.get("ramps")
                if isinstance(mapping_document, dict)
                else None
            )
            if not isinstance(mapping_records, list):
                raise ValueError(
                    "JSON ramp mapping must contain a 'ramps' array."
                )
            source_network_value = mapping_document.get("network_file")
            if (
                not isinstance(source_network_value, str)
                or network_source is None
                or _project_path(execution, source_network_value) != network_source
            ):
                raise ValueError(
                    "JSON ramp mapping was validated against a different network."
                )
            mapping_validation = mapping_document.get("validation", {})
            user_confirmed_scope = (
                isinstance(mapping_validation, dict)
                and mapping_validation.get("boundary_scope_resolution_status")
                == "user_confirmed"
            )
            inventory_demand_by_key: dict[tuple[str, str, str], str] = {}
            inventory_position_by_key: dict[tuple[str, str, str], str] = {}
            with inventory_copy.open(encoding="utf-8-sig", newline="") as stream:
                inventory_reader = csv.DictReader(stream)
                for inventory_record in inventory_reader:
                    demand = (
                        inventory_record.get("demand_veh_h")
                        or inventory_record.get("demand_veh_per_hour")
                        or ""
                    ).strip()
                    key = (
                        str(inventory_record.get("direction", "")).strip().upper(),
                        normalized_ramp_role(
                            inventory_record.get("ramp_role", "")
                        ),
                        str(inventory_record.get("roadway_id", "")).strip(),
                    )
                    if all(key):
                        if demand:
                            inventory_demand_by_key.setdefault(key, demand)
                        position = str(
                            inventory_record.get("along_corridor_m", "")
                        ).strip()
                        if position:
                            inventory_position_by_key.setdefault(key, position)
            with mapping_copy.open(
                "w",
                encoding="utf-8",
                newline="",
            ) as stream:
                fieldnames = (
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
                writer = csv.DictWriter(stream, fieldnames=fieldnames)
                writer.writeheader()
                for record in mapping_records:
                    if not isinstance(record, dict):
                        raise ValueError(
                            "Every JSON ramp mapping record must be an object."
                        )
                    role = normalized_ramp_role(record.get("ramp_role", ""))
                    edge_values = record.get("sumo_edge_ids")
                    edge_values_valid = (
                        isinstance(edge_values, list)
                        and bool(edge_values)
                        and all(
                            isinstance(edge, str) and edge.strip()
                            for edge in edge_values
                        )
                    )
                    edge_ids = (
                        [edge.strip() for edge in edge_values]
                        if edge_values_valid
                        else []
                    )
                    source_status = str(
                        record.get("mapping_status", "")
                    ).strip().upper()
                    if source_status == "PASS":
                        mapping_status = "mapped"
                    elif source_status == "USER_CONFIRMED" and user_confirmed_scope:
                        mapping_status = "mapped_manual"
                    else:
                        mapping_status = source_status.lower()
                    direction = str(
                        record.get("direction", "")
                    ).strip().upper()
                    roadway_id = str(record.get("roadway_id", "")).strip()
                    movement = (direction, role, roadway_id)
                    writer.writerow(
                        {
                            "direction": direction,
                            "ramp_role": role,
                            "gis_fid": record.get("gis_fid", ""),
                            "roadway_id": roadway_id,
                            "along_corridor_m": inventory_position_by_key.get(
                                movement,
                                "",
                            ),
                            "sumo_edge_id": (
                                edge_ids[-1]
                                if role == "OFF_RAMP" and edge_ids
                                else edge_ids[0]
                                if edge_ids
                                else ""
                            ),
                            "sumo_edge_ids": ";".join(edge_ids),
                            "mapping_status": mapping_status,
                            "demand_veh_h": inventory_demand_by_key.get(
                                movement,
                                "",
                            ),
                        }
                    )

        inventory_fields = {
            "direction",
            "ramp_role",
            "roadway_id",
        }
        mapping_fields = inventory_fields | {
            "sumo_edge_id",
            "mapping_status",
        }

        def read_rows(
            path: Path,
            label: str,
            required_fields: set[str],
        ) -> list[dict[str, str]]:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream)
                missing_fields = required_fields - set(reader.fieldnames or ())
                if missing_fields:
                    raise ValueError(
                        f"{label} is missing required columns: "
                        + ", ".join(sorted(missing_fields))
                    )
                return list(reader)

        inventory_rows = read_rows(
            inventory_copy,
            "Ramp inventory",
            inventory_fields,
        )
        mapping_rows = read_rows(
            mapping_copy,
            "Ramp mapping",
            mapping_fields,
        )

        def movement_key(row: Mapping[str, Any]) -> tuple[str, str, str] | None:
            direction = str(row.get("direction", "")).strip().upper()
            role = normalized_ramp_role(row.get("ramp_role", ""))
            roadway_id = str(row.get("roadway_id", "")).strip()
            if not direction or not role or not roadway_id:
                return None
            return direction, role, roadway_id

        directions = execution.config.get("directions")
        if not isinstance(directions, Mapping):
            raise ValueError("Corridor configuration directions must be a mapping.")
        boundary_movements: set[tuple[str, str, str]] = set()
        for direction in configured_directions:
            direction_config = directions.get(direction)
            if not isinstance(direction_config, Mapping):
                raise ValueError(f"Enabled direction {direction!r} is missing.")
            for field, role in (
                ("origin_roadways", "ON_RAMP"),
                ("destination_roadways", "OFF_RAMP"),
            ):
                roadway_ids = direction_config.get(field, [])
                if not isinstance(roadway_ids, list) or any(
                    not isinstance(value, str) or not value.strip()
                    for value in roadway_ids
                ):
                    raise ValueError(
                        f"Configured {direction} {field} must be a list of roadway IDs."
                    )
                boundary_movements.update(
                    (direction, role, value.strip()) for value in roadway_ids
                )

        inventory_by_key: dict[tuple[str, str, str], dict[str, str]] = {}
        invalid_inventory_rows: list[dict[str, Any]] = []
        duplicate_inventory_keys: set[tuple[str, str, str]] = set()
        for row_number, row in enumerate(inventory_rows, start=2):
            key = movement_key(row)
            if (
                key is None
                or key[0] not in configured_directions
                or key[1] not in {"ON_RAMP", "OFF_RAMP"}
            ):
                invalid_inventory_rows.append(
                    {"row": row_number, "movement": dict(row)}
                )
                continue
            if key in inventory_by_key:
                duplicate_inventory_keys.add(key)
            inventory_by_key[key] = row

        mapping_by_key: dict[
            tuple[str, str, str], list[dict[str, str]]
        ] = {}
        invalid_mapping_rows: list[dict[str, Any]] = []
        missing_sumo_edges: set[str] = set()
        unusable_mapping_keys: set[tuple[str, str, str]] = set()
        for row_number, row in enumerate(mapping_rows, start=2):
            key = movement_key(row)
            if (
                key is None
                or key[0] not in configured_directions
                or key[1] not in {"ON_RAMP", "OFF_RAMP"}
            ):
                invalid_mapping_rows.append(
                    {"row": row_number, "movement": dict(row)}
                )
                continue
            mapping_by_key.setdefault(key, []).append(row)
            edge_path = [
                edge.strip()
                for edge in row.get("sumo_edge_ids", "").split(";")
                if edge.strip()
            ]
            edge_id = row.get("sumo_edge_id", "").strip()
            if not edge_path and edge_id:
                edge_path = [edge_id]
            status = row.get("mapping_status", "").strip().lower()
            reasons = []
            if status not in {"mapped", "mapped_manual"}:
                reasons.append(f"unsupported mapping_status {status!r}")
            if not edge_path:
                reasons.append("sumo_edge_id and sumo_edge_ids are empty")
            for path_edge_id in edge_path:
                if path_edge_id not in network_edge_ids:
                    missing_sumo_edges.add(path_edge_id)
                    reasons.append(
                        f"SUMO edge {path_edge_id!r} is missing from this network"
                    )
            if reasons:
                unusable_mapping_keys.add(key)
                invalid_mapping_rows.append(
                    {"row": row_number, "movement": dict(row), "reasons": reasons}
                )

        inventory_keys = set(inventory_by_key)
        boundary_exclusions = sorted(
            inventory_keys & boundary_movements
        )
        required_inventory_keys = inventory_keys - boundary_movements
        mapping_keys = set(mapping_by_key)
        missing_mapping_keys = required_inventory_keys - mapping_keys
        mapping_only_keys = mapping_keys - inventory_keys
        duplicate_mapping_keys = {
            key for key, rows in mapping_by_key.items() if len(rows) > 1
        }
        unusable_mapping_keys.update(duplicate_mapping_keys)
        unmapped_keys = (
            missing_mapping_keys
            | (unusable_mapping_keys & required_inventory_keys)
        )
        unmapped_movements = len(unmapped_keys) + len(invalid_inventory_rows)

        def key_record(key: tuple[str, str, str]) -> dict[str, str]:
            return {
                "direction": key[0],
                "ramp_role": key[1],
                "roadway_id": key[2],
            }

        mapping_counts: dict[str, int] = {}
        inventory_counts: dict[str, int] = {}
        for key in mapping_by_key:
            label = f"{key[0]}/{key[1]}"
            mapping_counts[label] = mapping_counts.get(label, 0) + len(
                mapping_by_key[key]
            )
        for key in inventory_by_key:
            label = f"{key[0]}/{key[1]}"
            inventory_counts[label] = inventory_counts.get(label, 0) + 1

        conditions = []
        if unmapped_movements:
            conditions.append(
                f"{unmapped_movements} required inventory movements lack a valid mapping."
            )
        if mapping_only_keys:
            conditions.append(
                f"{len(mapping_only_keys)} mapping rows are absent from the inventory."
            )
        if duplicate_inventory_keys:
            conditions.append("The inventory contains duplicate movement keys.")
        if duplicate_mapping_keys:
            conditions.append("The mapping contains duplicate movement keys.")
        if invalid_mapping_rows:
            conditions.append(
                "The mapping contains invalid movement roles or unusable mappings."
            )
        if invalid_inventory_rows:
            conditions.append("The inventory contains invalid movement rows.")
        blockers = []
        if missing_sumo_edges:
            blockers.append("One or more mapped SUMO edges are absent from this network.")

        finding_payload = {
            "missing_sumo_edges": sorted(missing_sumo_edges),
            "unmapped_movements": unmapped_movements,
            "inventory_movements_missing_mapping": [
                key_record(key) for key in sorted(missing_mapping_keys)
            ],
            "mapping_movements_not_in_inventory": [
                key_record(key) for key in sorted(mapping_only_keys)
            ],
            "invalid_inventory_rows": invalid_inventory_rows,
            "invalid_mapping_rows": invalid_mapping_rows,
            "duplicate_inventory_movements": [
                key_record(key) for key in sorted(duplicate_inventory_keys)
            ],
            "duplicate_mapping_movements": [
                key_record(key) for key in sorted(duplicate_mapping_keys)
            ],
        }
        finding_signature = hashlib.sha256(
            json.dumps(
                finding_payload,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        input_sha256 = {
            "network": str(network_record["sha256"]).lower(),
            "ramp_mapping": _sha256_file(mapping_copy),
            "ramp_inventory": str(references[2]["sha256"]).lower(),
        }
        if mapping_is_json:
            input_sha256["ramp_mapping_source"] = str(
                references[1]["sha256"]
            ).lower()
        audit_status = (
            "FAIL"
            if missing_sumo_edges
            else "CONDITIONAL_PASS"
            if conditions
            else "PASS"
        )
        review_copy = None
        review_record = None
        review_errors = []
        if review_source is not None:
            review_copy = stage_root / "ramp_mapping_review.json"
            shutil.copyfile(review_source, review_copy)
            try:
                review_record = json.loads(review_copy.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                review_errors.append(f"Manual review record is invalid JSON: {exc}")
            if not isinstance(review_record, dict):
                review_errors.append("Manual review record must be a JSON object.")
            else:
                if type(review_record.get("schema_version")) is not int or (
                    review_record["schema_version"] != 1
                ):
                    review_errors.append("Manual review schema_version must be 1.")
                if review_record.get("corridor_id") != execution.corridor_id:
                    review_errors.append("Manual review corridor_id does not match.")
                if review_record.get("review_scope") != "G4_ramp_mapping":
                    review_errors.append("Manual review scope must be G4_ramp_mapping.")
                if not isinstance(review_record.get("reviewer"), str) or not (
                    review_record["reviewer"].strip()
                ):
                    review_errors.append("Manual review reviewer is missing.")
                if not isinstance(review_record.get("reviewed_at"), str) or not (
                    review_record["reviewed_at"].strip()
                ):
                    review_errors.append("Manual review reviewed_at is missing.")
                if not isinstance(review_record.get("review_notes"), str) or not (
                    review_record["review_notes"].strip()
                ):
                    review_errors.append("Manual review notes are missing.")
                if review_record.get("reviewed_input_sha256") != input_sha256:
                    review_errors.append(
                        "Manual review input checksums do not match this execution."
                    )
                if review_record.get("finding_signature") != finding_signature:
                    review_errors.append(
                        "Manual review does not match the current reconciliation findings."
                    )
                if review_record.get("conditions") != conditions:
                    review_errors.append(
                        "Manual review conditions do not match the current audit."
                    )
                decision = review_record.get("decision")
                if not isinstance(decision, str) or decision not in {
                    "accept",
                    "accept_conditional_pass",
                    "reject",
                }:
                    review_errors.append("Manual review decision is not recognized.")
                elif conditions and decision not in {
                    "accept_conditional_pass",
                    "reject",
                }:
                    review_errors.append(
                        "Findings require an explicit conditional-pass decision."
                    )
                elif not conditions and decision not in {"accept", "reject"}:
                    review_errors.append(
                        "A clean audit requires an explicit accept or reject decision."
                    )
        review_status = (
            "MISSING"
            if review_source is None
            else "VALID"
            if not review_errors
            else "INVALID"
        )
        report_inputs = (
            "network",
            "data_summary",
            "ramp_mapping_input",
            "ramp_inventory_input",
        )
        if mapping_is_json:
            report_inputs += ("ramp_mapping_source",)
        report_artifact_id = str(uuid.uuid4())
        reconciliation_artifact_id = str(uuid.uuid4())
        review_artifact_id = str(uuid.uuid4()) if review_copy is not None else None
        report_path = stage_root / "ramp_mapping_report.json"
        report_path.write_text(
            json.dumps(
                {
                    "status": audit_status,
                    "corridor_id": execution.corridor_id,
                    "enabled_directions": configured_directions,
                    "network_artifact_id": network_record["artifact_id"],
                    "data_summary_artifact_id": data_summary_record["artifact_id"],
                    "finding_signature": finding_signature,
                    "input_sha256": input_sha256,
                    "manual_review_status": review_status,
                    "manual_review_errors": review_errors,
                    "inventory_movement_count": len(inventory_rows),
                    "required_inventory_movement_count": len(required_inventory_keys),
                    "boundary_excluded_movements": [
                        key_record(key) for key in boundary_exclusions
                    ],
                    "inventory_counts": inventory_counts,
                    "mapping_counts": mapping_counts,
                    "missing_sumo_edges": sorted(missing_sumo_edges),
                    "unmapped_movements": unmapped_movements,
                    **finding_payload,
                    "blockers": blockers,
                    "conditions": conditions,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        reconciliation_path = stage_root / "ramp_mapping_reconciliation.json"
        reconciliation_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "corridor_id": execution.corridor_id,
                    "status": (
                        "RECONCILED_WITH_CONDITIONS"
                        if conditions
                        else "NO_UNRESOLVED_FINDINGS"
                    ),
                    "report_artifact_id": report_artifact_id,
                    "report_sha256": _sha256_file(report_path),
                    "finding_signature": finding_signature,
                    "input_sha256": input_sha256,
                    "findings": finding_payload,
                    "conditions": conditions,
                    "hard_blockers": blockers,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        outputs = {
            "ramp_mapping_input": ArtifactOutput(
                mapping_copy,
                "Configured Ramp Mapping Input",
                "text/csv",
                agent_output=False,
            ),
            "ramp_inventory_input": ArtifactOutput(
                inventory_copy,
                "Configured Ramp Inventory Input",
                "text/csv",
                agent_output=False,
            ),
        }
        if mapping_is_json:
            outputs["ramp_mapping_source"] = ArtifactOutput(
                mapping_source_copy,
                "Configured JSON Ramp Mapping Source",
                "application/json",
                agent_output=False,
            )
        outputs["ramp_mapping_report"] = ArtifactOutput(
            report_path,
            "Ramp Mapping Validator",
            "application/json",
            artifact_id=report_artifact_id,
            inputs=report_inputs,
        )
        outputs["ramp_mapping_reconciliation"] = ArtifactOutput(
            reconciliation_path,
            "Ramp Mapping Reconciliation",
            "application/json",
            artifact_id=reconciliation_artifact_id,
            inputs=(
                "ramp_mapping_report",
                "ramp_mapping_input",
                "ramp_inventory_input",
            ),
        )
        if review_copy is not None and isinstance(review_record, dict):
            outputs["ramp_mapping_review"] = ArtifactOutput(
                review_copy,
                "Manual Ramp Mapping Review",
                "application/json",
                artifact_id=review_artifact_id,
                inputs=(
                    "ramp_mapping_report",
                    "ramp_mapping_reconciliation",
                ),
            )
            if not review_errors:
                acceptance_path = stage_root / "ramp_mapping_acceptance.json"
                accepted = review_record["decision"] != "reject"
                acceptance_path.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "corridor_id": execution.corridor_id,
                            "decisions": [
                                {
                                    "scope": "workflow_baseline",
                                    "status": "accepted" if accepted else "rejected",
                                    "subject": {
                                        "artifact_id": report_artifact_id,
                                        "sha256": _sha256_file(report_path),
                                    },
                                    "review_artifact_id": review_artifact_id,
                                    "finding_signature": finding_signature,
                                    "conditions": review_record["conditions"],
                                    "accepted_by": review_record["reviewer"],
                                    "accepted_at": review_record["reviewed_at"],
                                    "review_notes": review_record["review_notes"],
                                }
                            ],
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                outputs["ramp_mapping_acceptance"] = ArtifactOutput(
                    acceptance_path,
                    "Ramp Mapping Acceptance",
                    "application/json",
                    inputs=(
                        "ramp_mapping_report",
                        "ramp_mapping_review",
                    ),
                )
        return outputs

    return run_gated_stage(
        execution,
        "G4",
        "Ramp Mapping Validator",
        operation,
        input_references=references,
    )


def run_od_generation_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Run the OD agent from this execution's accepted network and G4 mapping."""
    inputs = execution.config.get("inputs")
    if not isinstance(inputs, Mapping):
        raise ValueError("Corridor configuration inputs must be a mapping.")
    aadt_value = inputs.get("gis_aadt")
    if not isinstance(aadt_value, str) or not aadt_value.strip():
        raise ValueError("Configured input 'gis_aadt' is missing.")
    boundary_value = inputs.get("boundary_demand")
    if not isinstance(boundary_value, str) or not boundary_value.strip():
        raise ValueError("Configured input 'boundary_demand' is missing.")
    aadt_source = _project_path(execution, aadt_value).resolve(strict=True)
    boundary_source = _project_path(execution, boundary_value).resolve(strict=True)
    if not aadt_source.is_file() or not boundary_source.is_file():
        raise ValueError("OD demand inputs must be files.")
    references = [
        _input_reference(
            execution,
            config_path,
            provenance="Source corridor configuration for this execution.",
        ),
        _input_reference(
            execution,
            aadt_source,
            provenance="AADT dataset used to derive OD demand.",
        ),
        _input_reference(
            execution,
            boundary_source,
            provenance="Explicit boundary OD demand by SUMO edge.",
        ),
    ]
    attachment_value = inputs.get("ramp_attachments")
    attachment_source = None
    if isinstance(attachment_value, str) and attachment_value.strip():
        attachment_source = _project_path(execution, attachment_value).resolve(
            strict=True
        )
        if not attachment_source.is_file():
            raise ValueError("Configured ramp attachment input must be a file.")
        references.append(
            _input_reference(
                execution,
                attachment_source,
                provenance="Ramp attachment positions and network edges.",
            )
        )
    configured_directions = enabled_directions(dict(execution.config))
    accepted_shortfalls = execution.config.get("accepted_shortfalls", {})
    if not isinstance(accepted_shortfalls, Mapping):
        raise ValueError("Configured accepted_shortfalls must be a mapping.")

    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        artifact_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        artifact_records = artifact_manifest.get("artifacts")
        if not isinstance(artifact_records, dict):
            raise ValueError("Execution artifact manifest has no artifact mapping.")
        def artifact_file(name: str) -> tuple[dict[str, Any], Path]:
            record = artifact_records.get(name)
            if not isinstance(record, dict):
                raise ValueError(f"G5 requires this execution's {name!r} artifact.")
            relative = record.get("path")
            if not isinstance(relative, str) or not relative.strip():
                raise ValueError(f"Execution artifact {name!r} has no path.")
            path = (execution.run_root / relative).resolve(strict=True)
            try:
                path.relative_to(execution.run_root)
            except ValueError as exc:
                raise ValueError(
                    f"Execution artifact {name!r} is outside this run."
                ) from exc
            expected_hash = record.get("sha256")
            if not isinstance(expected_hash, str) or (
                _sha256_file(path) != expected_hash
            ):
                raise ValueError(
                    f"Execution artifact {name!r} checksum mismatch."
                )
            return record, path

        network_record, network_path = artifact_file("network")
        _, data_summary_path = artifact_file("data_summary")
        mapping_record, mapping_path = artifact_file("ramp_mapping_input")
        _, mapping_report_path = artifact_file(
            "ramp_mapping_report"
        )
        data_summary = json.loads(data_summary_path.read_text(encoding="utf-8"))
        if (
            not isinstance(data_summary, dict)
            or data_summary.get("status") not in ("PASS", "CONDITIONAL_PASS")
            or data_summary.get("corridor_id") != execution.corridor_id
            or data_summary.get("enabled_directions") != configured_directions
        ):
            raise ValueError("G5 data summary does not match this corridor.")
        mapping_report = json.loads(
            mapping_report_path.read_text(encoding="utf-8")
        )
        mapping_report_hashes = (
            mapping_report.get("input_sha256")
            if isinstance(mapping_report, dict)
            else None
        )
        if (
            not isinstance(mapping_report, dict)
            or mapping_report.get("corridor_id") != execution.corridor_id
            or mapping_report.get("enabled_directions") != configured_directions
            or mapping_report.get("network_artifact_id")
            != network_record["artifact_id"]
            or not isinstance(mapping_report.get("status"), str)
            or mapping_report.get("status")
            not in ("PASS", "CONDITIONAL_PASS")
            or mapping_report.get("missing_sumo_edges") != []
            or mapping_report.get("manual_review_status")
            not in {"VALID", "MISSING"}
            or not isinstance(mapping_report_hashes, dict)
            or mapping_report_hashes.get("network")
            != network_record["sha256"]
            or mapping_report_hashes.get("ramp_mapping")
            != mapping_record["sha256"]
        ):
            raise ValueError(
                "G5 requires a passing, reviewed G4 report for this network and mapping."
            )

        script = _configured_agent_script(execution, "od_generation")
        agent_runs_root = stage_root / "od_agent_runs"
        execution_config_path = _write_execution_config(
            execution,
            stage_root,
            agent_runs_root=agent_runs_root,
        )
        execution_config = yaml.safe_load(
            execution_config_path.read_text(encoding="utf-8")
        )
        if not isinstance(execution_config, dict) or not isinstance(
            execution_config.get("inputs"), dict
        ):
            raise ValueError("Generated OD execution config has an invalid shape.")
        execution_config["inputs"]["corridor_network"] = str(network_path)
        execution_config["inputs"]["ramp_mapping"] = str(mapping_path)
        execution_config["inputs"]["gis_aadt"] = str(aadt_source)
        execution_config["inputs"]["boundary_demand"] = str(boundary_source)
        if attachment_source is not None:
            execution_config["inputs"]["ramp_attachments"] = str(attachment_source)
        execution_config_path.write_text(
            yaml.safe_dump(execution_config, sort_keys=False),
            encoding="utf-8",
        )
        od_output_root = agent_runs_root / execution.run_id / "od"
        _run_agent(
            [
                sys.executable,
                str(script),
                "--config",
                str(execution_config_path),
                "--project-root",
                str(execution.project_root),
                "--run-id",
                execution.run_id,
                "--output",
                str(od_output_root),
            ],
            execution.project_root,
            "OD Agent",
        )
        agent_summary_path = od_output_root / "od_summary.json"
        summaries = json.loads(agent_summary_path.read_text(encoding="utf-8"))
        if not isinstance(summaries, dict) or set(summaries) != set(
            configured_directions
        ):
            raise ValueError(
                "OD Agent output does not cover exactly the enabled directions."
            )

        normalized_summaries = {}
        for direction in configured_directions:
            summary = summaries[direction]
            if not isinstance(summary, dict) or summary.get("direction") != direction:
                raise ValueError(
                    f"OD Agent produced an invalid {direction} summary."
                )
            shortfalls = {}
            for measure in (
                "unallocated_origin_demand_veh_h",
                "unserved_destination_demand_veh_h",
            ):
                value = summary.get(measure)
                if (
                    not isinstance(value, (int, float))
                    or isinstance(value, bool)
                    or value < 0
                ):
                    raise ValueError(
                        f"{direction} {measure} must be finite and non-negative."
                    )
                try:
                    value = float(value)
                except (OverflowError, TypeError, ValueError) as exc:
                    raise ValueError(
                        f"{direction} {measure} must be finite and non-negative."
                    ) from exc
                if not math.isfinite(value):
                    raise ValueError(
                        f"{direction} {measure} must be finite and non-negative."
                    )
                shortfalls[measure] = value

            normalized = dict(summary)
            source_status = summary.get("status")
            accepted_limits = {}
            exceeds_limit = False
            measure_limit_keys = (
                (
                    "unallocated_origin_demand_veh_h",
                    f"{direction}_OD_unallocated_veh_h",
                ),
                (
                    "unserved_destination_demand_veh_h",
                    f"{direction}_destination_shortfall_veh_h",
                ),
            )
            for measure, limit_key in measure_limit_keys:
                shortfall = shortfalls[measure]
                if shortfall <= 1e-6:
                    continue
                raw_limit = accepted_shortfalls.get(limit_key, 0)
                if isinstance(raw_limit, bool) or not isinstance(
                    raw_limit, (int, float)
                ):
                    raise ValueError(
                        f"Configured {limit_key} must be a finite non-negative number."
                    )
                try:
                    limit = float(raw_limit)
                except (OverflowError, TypeError, ValueError) as exc:
                    raise ValueError(
                        f"Configured {limit_key} must be a finite non-negative number."
                    ) from exc
                if not math.isfinite(limit) or limit < 0:
                    raise ValueError(
                        f"Configured {limit_key} must be a finite non-negative number."
                    )
                if shortfall <= limit + 1e-6 and source_status in (
                    "PASS",
                    "FAIL",
                    "CONDITIONAL_PASS",
                ):
                    accepted_limits[measure] = limit
                else:
                    exceeds_limit = True

            origin_shortfall = shortfalls["unallocated_origin_demand_veh_h"]
            if exceeds_limit or (
                origin_shortfall > 1e-6
                and source_status not in ("FAIL", "CONDITIONAL_PASS")
            ):
                normalized["status"] = "FAIL"
            elif source_status not in ("PASS", "CONDITIONAL_PASS", "FAIL") or (
                source_status == "FAIL" and origin_shortfall <= 1e-6
            ):
                normalized["status"] = "FAIL"
            elif accepted_limits or source_status == "CONDITIONAL_PASS":
                normalized["status"] = "CONDITIONAL_PASS"
                normalized["source_agent_status"] = source_status
                normalized["accepted_shortfall_limits_veh_h"] = accepted_limits
                if "unallocated_origin_demand_veh_h" in accepted_limits:
                    normalized["accepted_limit_veh_h"] = accepted_limits[
                        "unallocated_origin_demand_veh_h"
                    ]
                if "unserved_destination_demand_veh_h" in accepted_limits:
                    normalized["accepted_destination_limit_veh_h"] = (
                        accepted_limits["unserved_destination_demand_veh_h"]
                    )
            else:
                normalized["status"] = "PASS"
            normalized_summaries[direction] = normalized

        summary_path = stage_root / "od_summary.json"
        summary_path.write_text(
            json.dumps(normalized_summaries, indent=2) + "\n",
            encoding="utf-8",
        )
        input_artifacts = (
            "network",
            "data_summary",
            "ramp_mapping_report",
            "ramp_mapping_input",
            "od_execution_config",
        )
        artifacts: dict[str, ArtifactOutput] = {
            "od_execution_config": ArtifactOutput(
                execution_config_path,
                "Workflow Adapter",
                "application/yaml",
                agent_output=False,
                inputs=(
                    "network",
                    "data_summary",
                    "ramp_mapping_report",
                    "ramp_mapping_input",
                ),
            ),
            "od_summary": ArtifactOutput(
                summary_path,
                "OD Agent",
                "application/json",
                inputs=input_artifacts,
            ),
        }
        for direction in configured_directions:
            pairs_path = od_output_root / direction.lower() / "od_pairs.csv"
            if not pairs_path.is_file():
                raise FileNotFoundError(
                    f"OD Agent did not produce {direction} OD pairs: {pairs_path}"
                )
            artifacts[f"od_pairs_{direction.lower()}"] = ArtifactOutput(
                pairs_path,
                "OD Agent",
                "text/csv",
                inputs=input_artifacts,
            )
        return artifacts

    return run_gated_stage(
        execution,
        "G5",
        "OD Agent",
        operation,
        input_references=tuple(references),
    )


def run_route_generation_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Generate direction-constrained routes from this execution's G5 outputs."""
    inputs = execution.config.get("inputs")
    if not isinstance(inputs, Mapping):
        raise ValueError("Corridor configuration inputs must be a mapping.")
    route_options = execution.config.get("route", {})
    if not isinstance(route_options, Mapping) or route_options.get(
        "path_method"
    ) != "directed_breadth_first":
        raise ValueError(
            "G6 requires route.path_method='directed_breadth_first'."
        )
    accepted_shortfalls = execution.config.get("accepted_shortfalls", {})
    if not isinstance(accepted_shortfalls, Mapping):
        raise ValueError("Configured accepted_shortfalls must be a mapping.")
    configured_directions = enabled_directions(dict(execution.config))
    references = [
        _input_reference(
            execution,
            config_path,
            provenance="Source corridor configuration for this execution.",
        )
    ]

    optional_sources: dict[str, tuple[Path, Path]] = {}
    attachment_value = inputs.get("ramp_attachments")
    if isinstance(attachment_value, str) and attachment_value.strip():
        attachment_source = _project_path(
            execution,
            attachment_value,
        ).resolve(strict=True)
        if not attachment_source.is_file():
            raise ValueError("Configured ramp attachment input must be a file.")
        references.append(
            _input_reference(
                execution,
                attachment_source,
                provenance="Ramp attachment positions used for route generation.",
            )
        )
        optional_sources["route_ramp_attachments_input"] = (
            attachment_source,
            Path("ramp_attachments.csv"),
        )

    corridor_sequence_source = None
    corridor_buffer = route_options.get("mainline_corridor_buffer_m")
    if (
        isinstance(corridor_buffer, bool)
        or not isinstance(corridor_buffer, (int, float))
        or not math.isfinite(float(corridor_buffer))
        or corridor_buffer <= 0
    ):
        raise ValueError(
            "G6 requires route.mainline_corridor_buffer_m to be a finite "
            "positive number."
        )
    corridor_sequence_value = inputs.get("corridor_sequence")
    if not isinstance(corridor_sequence_value, str) or not (
        corridor_sequence_value.strip()
    ):
        raise ValueError(
            "Configured input 'corridor_sequence' is required for directional routes."
        )
    corridor_sequence_source = _project_path(
        execution,
        corridor_sequence_value,
    ).resolve(strict=True)
    if not corridor_sequence_source.is_file():
        raise ValueError("Configured corridor sequence must be a file.")
    references.append(
        _input_reference(
            execution,
            corridor_sequence_source,
            provenance="Corridor geometry used to constrain route edges.",
        )
    )
    optional_sources["route_corridor_sequence_input"] = (
        corridor_sequence_source,
        Path("corridor_sequence.geojson"),
    )

    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        artifact_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        artifact_records = artifact_manifest.get("artifacts")
        if not isinstance(artifact_records, dict):
            raise ValueError("Execution artifact manifest has no artifact mapping.")
        if corridor_sequence_source is None:
            raise ValueError("G6 requires the configured corridor sequence.")
        corridor_sequence_snapshot = (
            stage_root / optional_sources["route_corridor_sequence_input"][1]
        )
        corridor_sequence_snapshot.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(corridor_sequence_source, corridor_sequence_snapshot)

        def artifact_file(name: str) -> tuple[dict[str, Any], Path]:
            record = artifact_records.get(name)
            if not isinstance(record, dict):
                raise ValueError(f"G6 requires this execution's {name!r} artifact.")
            relative = record.get("path")
            if not isinstance(relative, str) or not relative.strip():
                raise ValueError(f"Execution artifact {name!r} has no path.")
            path = (execution.run_root / relative).resolve(strict=True)
            try:
                path.relative_to(execution.run_root)
            except ValueError as exc:
                raise ValueError(
                    f"Execution artifact {name!r} is outside this run."
                ) from exc
            expected_hash = record.get("sha256")
            if not isinstance(expected_hash, str) or (
                _sha256_file(path) != expected_hash
            ):
                raise ValueError(
                    f"Execution artifact {name!r} checksum mismatch."
                )
            return record, path

        network_record, network_path = artifact_file("network")
        od_record, od_summary_path = artifact_file("od_summary")
        mapping_record, mapping_path = artifact_file("ramp_mapping_input")
        od_summary = json.loads(od_summary_path.read_text(encoding="utf-8"))
        if not isinstance(od_summary, dict) or set(od_summary) != set(
            configured_directions
        ):
            raise ValueError("G6 OD summary does not match enabled directions.")
        for direction in configured_directions:
            summary = od_summary[direction]
            if (
                not isinstance(summary, dict)
                or summary.get("direction") != direction
                or summary.get("status")
                not in ("PASS", "CONDITIONAL_PASS")
            ):
                raise ValueError(
                    f"G6 requires passing {direction} OD evidence."
                )

        pair_artifact_names = tuple(
            f"od_pairs_{direction.lower()}"
            for direction in configured_directions
        )
        pair_paths: dict[str, Path] = {}
        od_input_root = stage_root / "od_inputs"
        for direction in configured_directions:
            name = f"od_pairs_{direction.lower()}"
            record, source_path = artifact_file(name)
            copied_path = (
                od_input_root / direction.lower() / "od_pairs.csv"
            )
            copied_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_path, copied_path)
            if _sha256_file(copied_path) != record["sha256"]:
                raise ValueError(f"G6 OD-pair snapshot mismatch for {direction}.")
            pair_paths[direction] = copied_path

        network_edge_types, network_connections = _sumo_network_edge_types(
            network_path
        )
        directions_config = execution.config.get("directions")
        if not isinstance(directions_config, Mapping):
            raise ValueError("Corridor configuration directions must be a mapping.")
        boundary_edges: dict[str, set[str]] = {}
        for direction in configured_directions:
            direction_config = directions_config.get(direction)
            if not isinstance(direction_config, Mapping):
                raise ValueError(f"Enabled direction {direction!r} is missing.")
            edges = set()
            for key in ("origin_edges", "destination_edges"):
                values = direction_config.get(key, [])
                if not isinstance(values, list) or any(
                    not isinstance(value, str) or not value.strip()
                    for value in values
                ):
                    raise ValueError(
                        f"Configured {direction} {key} must be a list of edge IDs."
                    )
                edges.update(value.strip() for value in values)
            if not edges.issubset(network_edge_types):
                raise ValueError(
                    f"Configured {direction} route boundaries are absent from this network."
                )
            boundary_edges[direction] = edges

        mapped_access: dict[str, set[str]] = {
            direction: set() for direction in configured_directions
        }
        ramp_sequences: dict[str, dict[str, list[list[str]]]] = {
            direction: {"origins": [], "destinations": []}
            for direction in configured_directions
        }
        with mapping_path.open(
            encoding="utf-8-sig",
            newline="",
        ) as stream:
            reader = csv.DictReader(stream)
            required_fields = {
                "direction",
                "ramp_role",
                "sumo_edge_id",
                "mapping_status",
            }
            missing_fields = required_fields - set(reader.fieldnames or ())
            if missing_fields:
                raise ValueError(
                    "G6 ramp mapping is missing columns: "
                    + ", ".join(sorted(missing_fields))
                )
            for row in reader:
                direction = str(row.get("direction", "")).strip().upper()
                if direction not in configured_directions:
                    continue
                status = str(row.get("mapping_status", "")).strip().lower()
                if status not in {"mapped", "mapped_manual"}:
                    continue
                values = str(row.get("sumo_edge_ids", "")).strip()
                sequence = [
                    item.strip()
                    for item in values.split(";")
                    if item.strip() and item.strip().lower() != "nan"
                ]
                if not sequence:
                    edge = str(row.get("sumo_edge_id", "")).strip()
                    if edge and edge.lower() != "nan":
                        sequence = [edge]
                if not sequence:
                    continue
                if any(edge not in network_edge_types for edge in sequence):
                    raise ValueError(
                        f"G6 {direction} ramp mapping references an edge outside the network."
                    )
                role = str(row.get("ramp_role", "")).strip().upper()
                if role in {"ON", "ON_RAMP"}:
                    ramp_sequences[direction]["origins"].append(sequence)
                elif role in {"OFF", "OFF_RAMP"}:
                    ramp_sequences[direction]["destinations"].append(sequence)
                else:
                    raise ValueError(f"Unsupported G6 ramp role: {role!r}")
                mapped_access[direction].update(sequence)

        all_boundaries = set().union(*boundary_edges.values())
        all_access_edges = set().union(*mapped_access.values())
        corridor_sequence_record_id = str(uuid.uuid4())
        (
            directional_mainline_edges,
            directional_connector_edges,
        ) = _directional_corridor_edges(
            network_path,
            corridor_sequence_snapshot,
            float(corridor_buffer),
            {
                direction: directions_config[direction]
                for direction in configured_directions
            },
            all_boundaries | all_access_edges,
        )
        directional_allowed_edges = {
            direction: (
                directional_mainline_edges[direction]
                | directional_connector_edges[direction]
                | boundary_edges[direction]
                | mapped_access[direction]
            )
            for direction in configured_directions
        }
        for index, direction in enumerate(configured_directions):
            for other_direction in configured_directions[index + 1 :]:
                overlap = (
                    directional_allowed_edges[direction]
                    & directional_allowed_edges[other_direction]
                )
                if overlap:
                    raise ValueError(
                        f"G6 {direction}/{other_direction} directional edge "
                        f"constraints overlap: {sorted(overlap)[:10]}."
                    )
        directional_route_edges = directional_allowed_edges
        exclusive_route_edges = directional_route_edges
        exclusive_mainline_edges = directional_mainline_edges
        all_directional_mainline_edges = set().union(
            *exclusive_mainline_edges.values()
        )
        route_allowed_edges = set().union(
            *directional_allowed_edges.values()
        )

        route_direction_constraints_path = (
            stage_root / "route_direction_constraints.json"
        )
        route_direction_constraints_artifact_id = str(uuid.uuid4())
        route_direction_constraints_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "artifact_id": route_direction_constraints_artifact_id,
                    "corridor_id": execution.corridor_id,
                    "network_artifact_id": network_record["artifact_id"],
                    "ramp_mapping_artifact_id": mapping_record["artifact_id"],
                    "corridor_sequence_artifact_id": (
                        corridor_sequence_record_id
                    ),
                    "enabled_directions": configured_directions,
                    "directions": {
                        direction: {
                            "allowed_edges": sorted(
                                directional_allowed_edges[direction]
                            ),
                            "mainline_edges": sorted(
                                exclusive_mainline_edges[direction]
                            ),
                        }
                        for direction in configured_directions
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        config_path_for_agent = _write_execution_config(
            execution,
            stage_root,
            agent_runs_root=stage_root / "route_agent_runs",
        )
        route_config = yaml.safe_load(
            config_path_for_agent.read_text(encoding="utf-8")
        )
        if not isinstance(route_config, dict) or not isinstance(
            route_config.get("inputs"), dict
        ):
            raise ValueError("Generated route execution config has an invalid shape.")
        route_config["inputs"]["corridor_network"] = str(network_path)
        route_config["inputs"]["ramp_mapping"] = str(mapping_path)
        route_config["inputs"]["directional_route_constraints"] = str(
            route_direction_constraints_path.resolve()
        )
        route_config["inputs"]["corridor_sequence"] = str(
            corridor_sequence_snapshot
        )
        if attachment_value and "route_ramp_attachments_input" in optional_sources:
            attachment_source, attachment_relative = optional_sources[
                "route_ramp_attachments_input"
            ]
            attachment_snapshot = stage_root / attachment_relative
            shutil.copyfile(attachment_source, attachment_snapshot)
            route_config["inputs"]["ramp_attachments"] = str(
                attachment_snapshot
            )
        route_config.setdefault("route", {})["path_method"] = (
            "directed_breadth_first"
        )
        config_path_for_agent.write_text(
            yaml.safe_dump(route_config, sort_keys=False),
            encoding="utf-8",
        )

        route_output_root = (
            stage_root / "route_agent_runs" / execution.run_id / "routes"
        )
        script = _configured_agent_script(execution, "route_generation")
        _run_agent(
            [
                sys.executable,
                str(script),
                "--config",
                str(config_path_for_agent),
                "--project-root",
                str(execution.project_root),
                "--run-id",
                execution.run_id,
                "--od-root",
                str(od_input_root),
                "--output",
                str(route_output_root),
            ],
            execution.project_root,
            "Route Agent",
        )

        agent_summary_path = route_output_root / "route_summary.json"
        agent_summaries = json.loads(
            agent_summary_path.read_text(encoding="utf-8")
        )
        if not isinstance(agent_summaries, dict) or set(agent_summaries) != set(
            configured_directions
        ):
            raise ValueError("Route Agent output does not cover enabled directions.")
        if any(
            not isinstance(agent_summaries[direction], dict)
            or agent_summaries[direction].get(
                "directional_route_constraints_artifact_id"
            )
            != route_direction_constraints_artifact_id
            for direction in configured_directions
        ):
            raise ValueError(
                "Route Agent summaries do not reference the directional "
                "constraints used for generation."
            )

        route_type_attributes: dict[str, dict[str, str]] = {}
        route_elements: dict[str, ET.Element] = {}
        flow_elements: dict[str, ET.Element] = {}
        route_element_directions: dict[str, str] = {}
        flow_element_directions: dict[str, str] = {}
        route_expected_demands: dict[str, float] = {}
        combined_root = ET.Element("routes")
        route_validation_directions: dict[str, dict[str, Any]] = {}
        normalized_summaries: dict[str, dict[str, Any]] = {}
        constraint_counts = {
            "local_road_routes": 0,
            "opposite_direction_contamination": 0,
            "invalid_routes": 0,
            "interchange_bypass_routes": 0,
        }
        invalid_route_directions: set[str] = set()

        for direction in configured_directions:
            direction_summary = agent_summaries[direction]
            validation_path = (
                route_output_root
                / direction.lower()
                / "route_validation_report.csv"
            )
            route_path = (
                route_output_root / direction.lower() / "routes.rou.xml"
            )
            if (
                not isinstance(direction_summary, dict)
                or direction_summary.get("path_method")
                != "directed_breadth_first"
                or direction_summary.get("direction") != direction
            ):
                raise ValueError(
                    f"Route Agent {direction} summary is invalid or used an unsupported path method."
                )
            source_status = direction_summary.get("status")
            raw_routes = ET.parse(route_path).getroot()
            if raw_routes.tag != "routes":
                raise ValueError(
                    f"Route Agent {direction} output root must be <routes>."
                )
            for element in raw_routes:
                if element.tag == "vType":
                    type_id = element.get("id")
                    if not type_id:
                        raise ValueError("Route vehicle type has no ID.")
                    attributes = dict(element.attrib)
                    existing = route_type_attributes.get(type_id)
                    if existing is not None and existing != attributes:
                        raise ValueError(
                            f"Route vehicle type {type_id!r} differs by direction."
                        )
                    if existing is None:
                        route_type_attributes[type_id] = attributes
                        combined_root.append(copy.deepcopy(element))
                elif element.tag == "route":
                    route_id = element.get("id")
                    if not route_id or route_id in route_elements:
                        raise ValueError(
                            f"Route Agent produced a missing or duplicate route ID: {route_id!r}."
                        )
                    route_elements[route_id] = copy.deepcopy(element)
                    route_element_directions[route_id] = direction
                    combined_root.append(copy.deepcopy(element))
                elif element.tag == "flow":
                    flow_id = element.get("id")
                    if not flow_id or flow_id in flow_elements:
                        raise ValueError(
                            f"Route Agent produced a missing or duplicate flow ID: {flow_id!r}."
                        )
                    flow_elements[flow_id] = copy.deepcopy(element)
                    flow_element_directions[flow_id] = direction
                    combined_root.append(copy.deepcopy(element))
                else:
                    raise ValueError(
                        f"Unsupported route XML element: {element.tag!r}."
                    )

            expected_pairs: dict[str, dict[str, Any]] = {}
            with pair_paths[direction].open(
                encoding="utf-8-sig",
                newline="",
            ) as stream:
                reader = csv.DictReader(stream)
                required_fields = {
                    "od_id",
                    "direction",
                    "origin_sumo_edge",
                    "destination_sumo_edge",
                    "od_demand_veh_h",
                }
                missing_fields = required_fields - set(reader.fieldnames or ())
                if missing_fields:
                    raise ValueError(
                        f"{direction} OD pairs are missing columns: "
                        + ", ".join(sorted(missing_fields))
                    )
                for row in reader:
                    od_id = str(row.get("od_id", "")).strip()
                    row_direction = str(row.get("direction", "")).strip().upper()
                    try:
                        demand = float(row.get("od_demand_veh_h", ""))
                    except (OverflowError, TypeError, ValueError) as exc:
                        raise ValueError(
                            f"{direction} OD demand contains a non-numeric value."
                        ) from exc
                    if (
                        not od_id
                        or od_id in expected_pairs
                        or row_direction != direction
                        or not math.isfinite(demand)
                        or demand < 0
                    ):
                        raise ValueError(
                            f"{direction} OD pairs contain an invalid or duplicate row."
                        )
                    expected_pairs[od_id] = {
                        "demand": demand,
                        "origin": str(row["origin_sumo_edge"]).strip(),
                        "destination": str(row["destination_sumo_edge"]).strip(),
                    }
            if not expected_pairs:
                raise ValueError(f"{direction} OD-pair input is empty.")

            validation_rows = []
            with validation_path.open(
                encoding="utf-8-sig",
                newline="",
            ) as stream:
                reader = csv.DictReader(stream)
                required_fields = {
                    "od_id",
                    "direction",
                    "origin_sumo_edge",
                    "destination_sumo_edge",
                    "route_status",
                    "route_edges",
                    "od_demand_veh_h",
                }
                missing_fields = required_fields - set(reader.fieldnames or ())
                if missing_fields:
                    raise ValueError(
                        f"{direction} route validation is missing columns: "
                        + ", ".join(sorted(missing_fields))
                    )
                validation_rows = list(reader)
            report_by_id: dict[str, dict[str, Any]] = {}
            failed_rows = []
            successful_rows = []
            for row in validation_rows:
                od_id = str(row.get("od_id", "")).strip()
                row_direction = str(row.get("direction", "")).strip().upper()
                if (
                    not od_id
                    or od_id in report_by_id
                    or od_id not in expected_pairs
                    or row_direction != direction
                    or row.get("route_status") not in {"PASS", "FAIL"}
                ):
                    raise ValueError(
                        f"{direction} route validation has an invalid or duplicate OD row."
                    )
                pair = expected_pairs[od_id]
                if (
                    str(row.get("origin_sumo_edge", "")).strip()
                    != pair["origin"]
                    or str(row.get("destination_sumo_edge", "")).strip()
                    != pair["destination"]
                ):
                    raise ValueError(
                        f"{direction} route validation endpoints do not match OD input."
                    )
                try:
                    row_demand = float(row.get("od_demand_veh_h", ""))
                except (OverflowError, TypeError, ValueError) as exc:
                    raise ValueError(
                        f"{direction} route validation has invalid OD demand."
                    ) from exc
                if (
                    not math.isfinite(row_demand)
                    or abs(row_demand - pair["demand"]) > 1e-6
                ):
                    raise ValueError(
                        f"{direction} route validation demand does not match OD input."
                    )
                report_by_id[od_id] = row
                if row["route_status"] == "PASS":
                    successful_rows.append(row)
                else:
                    failed_rows.append(row)
            if set(report_by_id) != set(expected_pairs):
                raise ValueError(
                    f"{direction} route validation does not cover every OD pair."
                )

            direction_constraints = dict.fromkeys(constraint_counts, 0)
            expected_route_ids = {
                f"route_{row['od_id']}" for row in successful_rows
            }
            route_expected_demands.update(
                {
                    f"route_{row['od_id']}": expected_pairs[row["od_id"]][
                        "demand"
                    ]
                    for row in successful_rows
                }
            )
            actual_route_ids = {
                route_id
                for route_id, route_direction in route_element_directions.items()
                if route_direction == direction
            }
            if actual_route_ids != expected_route_ids:
                direction_constraints["invalid_routes"] += len(
                    actual_route_ids ^ expected_route_ids
                ) or 1
            for row in successful_rows:
                od_id = row["od_id"]
                route_id = f"route_{od_id}"
                route_element = route_elements.get(route_id)
                if route_element is None:
                    continue
                route_edges = (route_element.get("edges") or "").split()
                report_edges = str(row.get("route_edges", "")).split()
                pair = expected_pairs[od_id]
                if (
                    route_edges != report_edges
                    or not route_edges
                    or route_edges[0] != pair["origin"]
                    or route_edges[-1] != pair["destination"]
                    or any(edge not in network_edge_types for edge in route_edges)
                ):
                    direction_constraints["invalid_routes"] += 1
                    continue
                if any(
                    (first, second) not in network_connections
                    for first, second in zip(route_edges, route_edges[1:])
                ):
                    direction_constraints["invalid_routes"] += 1
                if not set(route_edges).issubset(
                    route_allowed_edges
                ):
                    direction_constraints["local_road_routes"] += 1
                other_directions = set(configured_directions) - {direction}
                opposite_edges = set().union(
                    *(boundary_edges[name] | mapped_access[name] for name in other_directions)
                ) if other_directions else set()
                route_mainline_edges = (
                    set(route_edges) & all_directional_mainline_edges
                )
                other_direction_route_edges = set().union(
                    *(
                        directional_route_edges[other]
                        for other in configured_directions
                        if other != direction
                    )
                ) if len(configured_directions) > 1 else set()
                if (
                    set(route_edges) & opposite_edges
                    or set(route_edges) & other_direction_route_edges
                    or route_mainline_edges
                    - exclusive_mainline_edges[direction]
                ):
                    direction_constraints[
                        "opposite_direction_contamination"
                    ] += 1
                elif (
                    set(route_edges) - exclusive_route_edges[direction]
                    or not route_mainline_edges
                ):
                    direction_constraints["interchange_bypass_routes"] += 1

                origin_ramps = [
                    sequence
                    for sequence in ramp_sequences[direction]["origins"]
                    if sequence[0] == pair["origin"]
                ]
                destination_ramps = [
                    sequence
                    for sequence in ramp_sequences[direction]["destinations"]
                    if sequence[-1] == pair["destination"]
                ]
                origin_is_boundary = pair["origin"] in (
                    directions_config[direction].get("origin_edges", [])
                )
                destination_is_boundary = pair["destination"] in (
                    directions_config[direction].get("destination_edges", [])
                )
                if not origin_is_boundary and not origin_ramps:
                    direction_constraints["interchange_bypass_routes"] += 1
                elif origin_ramps and not any(
                    route_edges[: len(sequence)] == sequence
                    for sequence in origin_ramps
                ):
                    direction_constraints["interchange_bypass_routes"] += 1
                if not destination_is_boundary and not destination_ramps:
                    direction_constraints["interchange_bypass_routes"] += 1
                elif destination_ramps and not any(
                    route_edges[-len(sequence) :] == sequence
                    for sequence in destination_ramps
                ):
                    direction_constraints["interchange_bypass_routes"] += 1

            for key, value in direction_constraints.items():
                constraint_counts[key] += value
            if any(direction_constraints.values()):
                invalid_route_directions.add(direction)

            od_demand = sum(pair["demand"] for pair in expected_pairs.values())
            unrouted_demand = sum(
                expected_pairs[row["od_id"]]["demand"] for row in failed_rows
            )
            routed_demand = sum(
                expected_pairs[row["od_id"]]["demand"]
                for row in successful_rows
            )
            source_difference = direction_summary.get("demand_difference_veh_h")
            try:
                source_difference = float(source_difference)
            except (OverflowError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"{direction} route summary has an invalid demand difference."
                ) from exc
            try:
                source_od_demand = float(
                    direction_summary.get("od_demand_veh_h")
                )
                source_routed_demand = float(
                    direction_summary.get("routed_demand_veh_h")
                )
            except (OverflowError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"{direction} route summary has invalid demand totals."
                ) from exc
            if (
                not math.isfinite(source_difference)
                or source_difference < -1e-6
                or abs(source_difference - unrouted_demand) > 1e-5
                or not math.isfinite(source_od_demand)
                or abs(source_od_demand - od_demand) > 1e-5
                or not math.isfinite(source_routed_demand)
                or abs(source_routed_demand - routed_demand) > 1e-5
                or abs(od_demand - routed_demand - unrouted_demand) > 1e-5
                or direction_summary.get("od_pair_count") != len(expected_pairs)
                or direction_summary.get("valid_route_count")
                != len(successful_rows)
                or direction_summary.get("failed_route_count") != len(failed_rows)
            ):
                raise ValueError(
                    f"{direction} route summary does not reconcile with route evidence."
                )
            source_status = direction_summary.get("status")
            if not failed_rows:
                if source_status != "PASS" or source_difference > 1e-6:
                    raise ValueError(
                        f"{direction} Route Agent status conflicts with its route evidence."
                    )
                normalized_summaries[direction] = dict(direction_summary)
                normalized_summaries[direction][
                    "demand_difference_veh_h"
                ] = max(0.0, source_difference)
            else:
                limit_key = f"{direction}_route_veh_h"
                raw_limit = accepted_shortfalls.get(limit_key, 0)
                if isinstance(raw_limit, bool) or not isinstance(
                    raw_limit, (int, float)
                ):
                    raise ValueError(
                        f"Configured {limit_key} must be a finite non-negative number."
                    )
                try:
                    limit = float(raw_limit)
                except (OverflowError, TypeError, ValueError) as exc:
                    raise ValueError(
                        f"Configured {limit_key} must be a finite non-negative number."
                    ) from exc
                if not math.isfinite(limit) or limit < 0:
                    raise ValueError(
                        f"Configured {limit_key} must be a finite non-negative number."
                    )
                normalized = dict(direction_summary)
                if (
                    source_status == "FAIL"
                    and source_difference <= limit + 1e-6
                    and not any(direction_constraints.values())
                ):
                    normalized["status"] = "CONDITIONAL_PASS"
                    normalized["source_agent_status"] = source_status
                    normalized["accepted_limit_veh_h"] = limit
                else:
                    normalized["status"] = "FAIL"
                normalized_summaries[direction] = normalized
            route_validation_directions[direction] = {
                "od_pair_count": len(expected_pairs),
                "valid_route_count": len(successful_rows),
                "directional_mainline_edge_count": len(
                    exclusive_mainline_edges[direction]
                ),
                "unrouted_od_pair_count": len(failed_rows),
                "unrouted_demand_veh_h": unrouted_demand,
                "constraints_verified": direction_constraints,
                "unrouted_pairs": [
                    {
                        "od_id": row["od_id"],
                        "origin_sumo_edge": expected_pairs[row["od_id"]]["origin"],
                        "destination_sumo_edge": expected_pairs[row["od_id"]][
                            "destination"
                        ],
                        "demand_veh_h": expected_pairs[row["od_id"]]["demand"],
                        "failure_reason": row.get("failure_reason", ""),
                    }
                    for row in failed_rows
                ],
            }

        combined_path = stage_root / "combined_routes.rou.xml"
        combined_path.write_bytes(
            ET.tostring(
                combined_root,
                encoding="utf-8",
                xml_declaration=True,
            )
            + b"\n"
        )
        combined_tree = ET.parse(combined_path).getroot()
        route_ids = {
            element.get("id")
            for element in combined_tree.findall("route")
            if element.get("id")
        }
        flow_ids = {
            element.get("id")
            for element in combined_tree.findall("flow")
            if element.get("id")
        }
        route_flow_totals: dict[str, float] = {}
        route_flow_counts: dict[str, int] = {}
        for flow in combined_tree.findall("flow"):
            route_id = flow.get("route")
            flow_type = flow.get("type")
            flow_id = flow.get("id")
            try:
                flow_demand = float(flow.get("vehsPerHour", ""))
            except (OverflowError, TypeError, ValueError):
                flow_demand = math.nan
            if (
                route_id not in route_ids
                or flow_type not in route_type_attributes
                or not math.isfinite(flow_demand)
                or flow_demand < 0
                or route_element_directions.get(route_id)
                != flow_element_directions.get(flow_id)
            ):
                constraint_counts["invalid_routes"] += 1
                if flow_id in flow_element_directions:
                    invalid_route_directions.add(flow_element_directions[flow_id])
                continue
            route_flow_totals[route_id] = (
                route_flow_totals.get(route_id, 0.0) + flow_demand
            )
            route_flow_counts[route_id] = route_flow_counts.get(route_id, 0) + 1
        for route_id, expected_demand in route_expected_demands.items():
            if (
                (
                    expected_demand > 0
                    and route_flow_counts.get(route_id, 0) == 0
                )
                or abs(route_flow_totals.get(route_id, 0.0) - expected_demand)
                > 1e-5
            ):
                constraint_counts["invalid_routes"] += 1
                direction = route_element_directions.get(route_id)
                if direction:
                    invalid_route_directions.add(direction)
        if len(route_ids) != len(route_elements) or len(flow_ids) != len(flow_elements):
            constraint_counts["invalid_routes"] += 1
        route_artifact_id = str(uuid.uuid4())
        report_status = (
            "PASS"
            if all(value == 0 for value in constraint_counts.values())
            else "FAIL"
        )
        route_validation_path = stage_root / "route_validation_report.json"
        route_validation_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "status": report_status,
                    "corridor_id": execution.corridor_id,
                    "enabled_directions": configured_directions,
                    "network_artifact_id": network_record["artifact_id"],
                    "od_artifact_id": od_record["artifact_id"],
                    "route_direction_constraints_artifact_id": (
                        route_direction_constraints_artifact_id
                    ),
                    "route_artifact_id": route_artifact_id,
                    "constraints_verified": constraint_counts,
                    "directions": route_validation_directions,
                    "conditional_directions": [
                        direction
                        for direction, summary in normalized_summaries.items()
                        if summary.get("status") == "CONDITIONAL_PASS"
                    ],
                    "blocked_directions": sorted(invalid_route_directions),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        route_summary_path = stage_root / "route_summary.json"
        route_summary_path.write_text(
            json.dumps(normalized_summaries, indent=2) + "\n",
            encoding="utf-8",
        )

        route_input_names = (
            "network",
            "od_summary",
            "ramp_mapping_input",
            "route_direction_constraints",
            "route_execution_config",
            *pair_artifact_names,
            *optional_sources.keys(),
        )
        artifacts: dict[str, ArtifactOutput] = {}
        for name, (source_path, relative_path) in optional_sources.items():
            snapshot_path = stage_root / relative_path
            if not snapshot_path.is_file():
                shutil.copyfile(source_path, snapshot_path)
            artifacts[name] = ArtifactOutput(
                snapshot_path,
                "Workflow Adapter",
                "application/geo+json"
                if name == "route_corridor_sequence_input"
                else "text/csv",
                agent_output=False,
                artifact_id=(
                    corridor_sequence_record_id
                    if name == "route_corridor_sequence_input"
                    else None
                ),
            )
        route_config_inputs = (
            "network",
            "od_summary",
            "ramp_mapping_input",
            "route_direction_constraints",
            *pair_artifact_names,
            *optional_sources.keys(),
        )
        artifacts["route_direction_constraints"] = ArtifactOutput(
            route_direction_constraints_path,
            "Workflow Adapter",
            "application/json",
            inputs=(
                "network",
                "ramp_mapping_input",
                "route_corridor_sequence_input",
            ),
            agent_output=False,
            artifact_id=route_direction_constraints_artifact_id,
        )
        artifacts["route_execution_config"] = ArtifactOutput(
            config_path_for_agent,
            "Workflow Adapter",
            "application/yaml",
            agent_output=False,
            inputs=route_config_inputs,
        )
        artifacts["route_summary"] = ArtifactOutput(
            route_summary_path,
            "Route Agent",
            "application/json",
            inputs=route_input_names,
        )
        artifacts["combined_route_file"] = ArtifactOutput(
            combined_path,
            "Route Agent",
            "application/xml",
            inputs=route_input_names,
            artifact_id=route_artifact_id,
        )
        artifacts["route_validation_report"] = ArtifactOutput(
            route_validation_path,
            "Route Validation",
            "application/json",
            inputs=(
                *route_input_names,
                "route_summary",
                "combined_route_file",
            ),
        )
        return artifacts

    return run_gated_stage(
        execution,
        "G6",
        "Route Agent",
        operation,
        input_references=tuple(references),
    )


def run_smoke_simulation_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Run smoke simulation using this execution's accepted network and routes."""
    references = [
        _input_reference(
            execution,
            config_path,
            provenance="Source corridor configuration for this execution.",
        )
    ]
    artifact_manifest = json.loads(
        (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
    )
    artifact_records = artifact_manifest.get("artifacts")
    if not isinstance(artifact_records, dict):
        raise ValueError("Execution artifact manifest has no artifact mapping.")

    input_artifacts: dict[str, tuple[dict[str, Any], Path]] = {}
    for name in ("network", "combined_route_file"):
        record = artifact_records.get(name)
        if not isinstance(record, dict):
            raise ValueError(f"G7 requires this execution's {name!r} artifact.")
        relative = record.get("path")
        if not isinstance(relative, str) or not relative.strip():
            raise ValueError(f"Execution artifact {name!r} has no path.")
        path = (execution.run_root / relative).resolve(strict=True)
        try:
            path.relative_to(execution.run_root)
        except ValueError as exc:
            raise ValueError(f"G7 artifact {name!r} is outside this run.") from exc
        expected_hash = record.get("sha256")
        if not isinstance(expected_hash, str) or _sha256_file(path) != expected_hash:
            raise ValueError(f"G7 artifact {name!r} checksum mismatch.")
        artifact_id = record.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise ValueError(f"Execution artifact {name!r} has no artifact ID.")
        input_artifacts[name] = (record, path)
        references.append(
            {
                "kind": "artifact",
                "artifact_id": artifact_id,
                "name": name,
                "required": True,
            }
        )

    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        network_record, network_path = input_artifacts["network"]
        route_record, routes_path = input_artifacts["combined_route_file"]
        agent_path = _configured_agent_script(execution, "simulation")
        command = [
            sys.executable,
            str(agent_path),
            "--config",
            str(_project_path(execution, config_path)),
            "--project-root",
            str(execution.project_root),
            "--execution-network",
            str(network_path),
            "--execution-routes",
            str(routes_path),
            "--execution-output",
            str(stage_root),
            "--network-artifact-id",
            str(network_record["artifact_id"]),
            "--route-artifact-id",
            str(route_record["artifact_id"]),
        ]
        completed = subprocess.run(
            command,
            cwd=execution.project_root,
            text=True,
            capture_output=True,
            timeout=3600,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                "Simulation Agent failed: " + completed.stdout + completed.stderr
            )

        report_path = stage_root / "smoke_simulation_report.json"
        config_output = stage_root / "smoke.sumocfg"
        statistics_path = stage_root / "statistics.xml"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if (
            not isinstance(report, dict)
            or report.get("network_artifact_id") != network_record["artifact_id"]
            or report.get("route_artifact_id") != route_record["artifact_id"]
        ):
            raise ValueError(
                "Smoke report does not identify this execution's network and routes."
            )
        for output_path in (config_output, statistics_path):
            if not output_path.is_file():
                raise FileNotFoundError(
                    f"Simulation Agent did not produce expected output: {output_path}"
                )
        return {
            "smoke_simulation_report": ArtifactOutput(
                report_path,
                "Simulation Agent",
                "application/json",
                inputs=("network", "combined_route_file"),
            ),
            "smoke_simulation_config": ArtifactOutput(
                config_output,
                "Simulation Agent",
                "application/xml",
                inputs=("network", "combined_route_file"),
            ),
            "smoke_simulation_statistics": ArtifactOutput(
                statistics_path,
                "Simulation Agent",
                "application/xml",
                inputs=("network", "combined_route_file"),
            ),
        }

    return run_gated_stage(
        execution,
        "G7",
        "Simulation Agent",
        operation,
        input_references=tuple(references),
    )


def run_validation_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Validate G8 evidence from this execution's registered artifacts."""
    references = [
        _input_reference(
            execution,
            config_path,
            provenance="Source corridor configuration for this execution.",
        )
    ]
    artifact_manifest = json.loads(
        (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
    )
    artifact_records = artifact_manifest.get("artifacts")
    if not isinstance(artifact_records, dict):
        raise ValueError("Execution artifact manifest has no artifact mapping.")

    input_artifacts: dict[str, tuple[dict[str, Any], Path]] = {}
    for name in (
        "network",
        "od_summary",
        "route_summary",
        "combined_route_file",
        "smoke_simulation_report",
    ):
        record = artifact_records.get(name)
        if not isinstance(record, dict):
            raise ValueError(f"G8 requires this execution's {name!r} artifact.")
        relative = record.get("path")
        if not isinstance(relative, str) or not relative.strip():
            raise ValueError(f"Execution artifact {name!r} has no path.")
        path = (execution.run_root / relative).resolve(strict=True)
        try:
            path.relative_to(execution.run_root)
        except ValueError as exc:
            raise ValueError(f"G8 artifact {name!r} is outside this run.") from exc
        expected_hash = record.get("sha256")
        if not isinstance(expected_hash, str) or _sha256_file(path) != expected_hash:
            raise ValueError(f"G8 artifact {name!r} checksum mismatch.")
        artifact_id = record.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise ValueError(f"Execution artifact {name!r} has no artifact ID.")
        input_artifacts[name] = (record, path)
        references.append(
            {
                "kind": "artifact",
                "artifact_id": artifact_id,
                "name": name,
                "required": True,
            }
        )

    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        agent_path = _configured_agent_script(execution, "validation")
        network_record, network_path = input_artifacts["network"]
        od_record, od_path = input_artifacts["od_summary"]
        route_summary_record, route_summary_path = input_artifacts["route_summary"]
        route_record, _ = input_artifacts["combined_route_file"]
        smoke_record, smoke_path = input_artifacts["smoke_simulation_report"]
        command = [
            sys.executable,
            str(agent_path),
            "--config",
            str(_project_path(execution, config_path)),
            "--project-root",
            str(execution.project_root),
            "--execution-network",
            str(network_path),
            "--execution-od-summary",
            str(od_path),
            "--execution-route-summary",
            str(route_summary_path),
            "--execution-smoke-report",
            str(smoke_path),
            "--execution-output",
            str(stage_root),
            "--network-artifact-id",
            str(network_record["artifact_id"]),
            "--od-artifact-id",
            str(od_record["artifact_id"]),
            "--route-summary-artifact-id",
            str(route_summary_record["artifact_id"]),
            "--route-artifact-id",
            str(route_record["artifact_id"]),
            "--smoke-artifact-id",
            str(smoke_record["artifact_id"]),
        ]
        completed = subprocess.run(
            command,
            cwd=execution.project_root,
            text=True,
            capture_output=True,
            timeout=3600,
            check=False,
        )
        if completed.returncode != 0:
            details = completed.stderr.strip() or completed.stdout.strip()
            raise RuntimeError(
                f"Validation Agent exited with code {completed.returncode}"
                + (f": {details}" if details else ".")
            )

        report_path = stage_root / "validation_report.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        expected_lineage = {
            "network_artifact_id": network_record["artifact_id"],
            "od_artifact_id": od_record["artifact_id"],
            "route_summary_artifact_id": route_summary_record["artifact_id"],
            "route_artifact_id": route_record["artifact_id"],
            "smoke_artifact_id": smoke_record["artifact_id"],
        }
        if not isinstance(report, dict) or any(
            report.get(key) != value
            for key, value in expected_lineage.items()
        ):
            raise ValueError(
                "Validation report does not identify this execution's inputs."
            )
        return {
            "validation_report": ArtifactOutput(
                report_path,
                "Validation Agent",
                "application/json",
                inputs=(
                    "network",
                    "od_summary",
                    "route_summary",
                    "combined_route_file",
                    "smoke_simulation_report",
                ),
            )
        }

    return run_gated_stage(
        execution,
        "G8",
        "Validation Agent",
        operation,
        input_references=tuple(references),
    )


def run_production_simulation_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Run G9 from this execution's accepted network, routes, and validation."""
    references = [
        _input_reference(
            execution,
            config_path,
            provenance="Source corridor configuration for this execution.",
        )
    ]
    artifact_manifest = json.loads(
        (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
    )
    artifact_records = artifact_manifest.get("artifacts")
    if not isinstance(artifact_records, dict):
        raise ValueError("Execution artifact manifest has no artifact mapping.")

    input_artifacts: dict[str, tuple[dict[str, Any], Path]] = {}
    for name in ("network", "combined_route_file", "validation_report"):
        record = artifact_records.get(name)
        if not isinstance(record, dict):
            raise ValueError(f"G9 requires this execution's {name!r} artifact.")
        relative = record.get("path")
        if not isinstance(relative, str) or not relative.strip():
            raise ValueError(f"Execution artifact {name!r} has no path.")
        path = (execution.run_root / relative).resolve(strict=True)
        try:
            path.relative_to(execution.run_root)
        except ValueError as exc:
            raise ValueError(f"G9 artifact {name!r} is outside this run.") from exc
        expected_hash = record.get("sha256")
        if not isinstance(expected_hash, str) or _sha256_file(path) != expected_hash:
            raise ValueError(f"G9 artifact {name!r} checksum mismatch.")
        artifact_id = record.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise ValueError(f"Execution artifact {name!r} has no artifact ID.")
        input_artifacts[name] = (record, path)
        references.append(
            {
                "kind": "artifact",
                "artifact_id": artifact_id,
                "name": name,
                "required": True,
            }
        )

    validation_record, validation_path = input_artifacts["validation_report"]
    validation = json.loads(validation_path.read_text(encoding="utf-8"))
    network_record, _ = input_artifacts["network"]
    route_record, _ = input_artifacts["combined_route_file"]
    if (
        not isinstance(validation, dict)
        or validation.get("status") not in {"PASS", "CONDITIONAL_PASS"}
        or validation.get("network_artifact_id") != network_record["artifact_id"]
        or validation.get("route_artifact_id") != route_record["artifact_id"]
        or validation.get("network_loaded") is not True
    ):
        raise ValueError(
            "G9 validation report does not match this execution's accepted inputs."
        )

    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        agent_path = _configured_agent_script(execution, "simulation")
        _, network_path = input_artifacts["network"]
        _, routes_path = input_artifacts["combined_route_file"]
        simulation = execution.config.get("simulation")
        if not isinstance(simulation, Mapping):
            raise ValueError("Configured simulation must be a mapping.")
        duration_value = simulation.get("production_duration")
        if (
            isinstance(duration_value, bool)
            or not isinstance(duration_value, int)
            or duration_value <= 0
        ):
            raise ValueError(
                "Configured production_duration must be a positive integer."
            )
        command = [
            sys.executable,
            str(agent_path),
            "--config",
            str(_project_path(execution, config_path)),
            "--project-root",
            str(execution.project_root),
            "--mode",
            "production",
            "--execution-network",
            str(network_path),
            "--execution-routes",
            str(routes_path),
            "--execution-output",
            str(stage_root),
            "--network-artifact-id",
            str(network_record["artifact_id"]),
            "--route-artifact-id",
            str(route_record["artifact_id"]),
            "--validation-artifact-id",
            str(validation_record["artifact_id"]),
        ]
        completed = subprocess.run(
            command,
            cwd=execution.project_root,
            text=True,
            capture_output=True,
            timeout=max(1800, duration_value * 3),
            check=False,
        )
        if completed.returncode != 0:
            details = completed.stderr.strip() or completed.stdout.strip()
            raise RuntimeError(
                f"Simulation Agent exited with code {completed.returncode}"
                + (f": {details}" if details else ".")
            )

        report_path = stage_root / "production_simulation_report.json"
        config_output = stage_root / "production.sumocfg"
        statistics_path = stage_root / "statistics.xml"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if (
            not isinstance(report, dict)
            or report.get("duration_s") != duration_value
            or report.get("network_artifact_id") != network_record["artifact_id"]
            or report.get("route_artifact_id") != route_record["artifact_id"]
            or report.get("validation_artifact_id")
            != validation_record["artifact_id"]
        ):
            raise ValueError(
                "Production report does not match this execution's configured inputs."
            )
        for output_path in (config_output, statistics_path):
            if not output_path.is_file():
                raise FileNotFoundError(
                    f"Simulation Agent did not produce expected output: {output_path}"
                )
        inputs = ("network", "combined_route_file", "validation_report")
        return {
            "production_simulation_report": ArtifactOutput(
                report_path,
                "Production Simulation Agent",
                "application/json",
                inputs=inputs,
            ),
            "production_simulation_config": ArtifactOutput(
                config_output,
                "Production Simulation Agent",
                "application/xml",
                inputs=inputs,
            ),
            "production_simulation_statistics": ArtifactOutput(
                statistics_path,
                "Production Simulation Agent",
                "application/xml",
                inputs=inputs,
            ),
        }

    return run_gated_stage(
        execution,
        "G9",
        "Production Simulation Agent",
        operation,
        input_references=tuple(references),
    )


def run_analysis_and_scenarios_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Run G10 analysis and scenarios using only this execution's evidence."""
    references = [
        _input_reference(
            execution,
            config_path,
            provenance="Source corridor configuration for this execution.",
        )
    ]
    configured_inputs = execution.config.get("inputs")
    if isinstance(configured_inputs, Mapping):
        boundary_demand = configured_inputs.get("boundary_demand")
        if isinstance(boundary_demand, str) and boundary_demand.strip():
            references.append(
                _input_reference(
                    execution,
                    boundary_demand,
                    provenance="Configured boundary demand used by G10 traffic analysis.",
                )
            )

    artifact_manifest = json.loads(
        (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
    )
    artifact_records = artifact_manifest.get("artifacts")
    if (
        artifact_manifest.get("schema_version") != 2
        or artifact_manifest.get("execution_id") != execution.execution_id
        or not isinstance(artifact_records, dict)
    ):
        raise ValueError("G10 requires this execution's v2 artifact manifest.")

    required_names = [
        "network",
        "ramp_mapping_input",
        "route_direction_constraints",
        "route_corridor_sequence_input",
        "combined_route_file",
        "validation_report",
        "production_simulation_report",
        "production_simulation_statistics",
    ]
    directions = enabled_directions(execution.config)
    od_pair_names = [f"od_pairs_{direction.lower()}" for direction in directions]
    required_names.extend(od_pair_names)
    input_artifacts: dict[str, tuple[dict[str, Any], Path]] = {}
    for name in required_names:
        record = artifact_records.get(name)
        if not isinstance(record, dict):
            raise ValueError(f"G10 requires this execution's {name!r} artifact.")
        relative = record.get("path")
        if not isinstance(relative, str) or not relative.strip():
            raise ValueError(f"Execution artifact {name!r} has no path.")
        path = (execution.run_root / relative).resolve(strict=True)
        try:
            path.relative_to(execution.run_root)
        except ValueError as exc:
            raise ValueError(f"G10 artifact {name!r} is outside this run.") from exc
        expected_hash = record.get("sha256")
        if not isinstance(expected_hash, str) or _sha256_file(path) != expected_hash:
            raise ValueError(f"G10 artifact {name!r} checksum mismatch.")
        artifact_id = record.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise ValueError(f"Execution artifact {name!r} has no artifact ID.")
        input_artifacts[name] = (record, path)
        references.append(
            {
                "kind": "artifact",
                "artifact_id": artifact_id,
                "name": name,
                "required": True,
            }
        )

    simulation = execution.config.get("simulation")
    if not isinstance(simulation, Mapping):
        raise ValueError("Configured simulation must be a mapping.")
    duration = simulation.get("production_duration")
    if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
        raise ValueError("Configured production_duration must be a positive integer.")

    route_options = execution.config.get("route")
    if (
        not isinstance(route_options, Mapping)
        or route_options.get("path_method") != "directed_breadth_first"
    ):
        raise ValueError(
            "G10 scenarios require directed_breadth_first routing with G6 constraints."
        )

    scenario_config = execution.config.get("scenario")
    raw_multipliers = (
        scenario_config.get("multipliers")
        if isinstance(scenario_config, Mapping)
        else None
    )
    if not isinstance(raw_multipliers, list):
        raise ValueError("scenario.multipliers must be a list.")
    multipliers: list[float] = []
    for value in raw_multipliers:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("Scenario multipliers must be numeric.")
        multiplier = float(value)
        if not math.isfinite(multiplier) or multiplier <= 0:
            raise ValueError("Scenario multipliers must be finite and positive.")
        if multiplier > 1.0:
            multipliers.append(multiplier)
    labels = [int(round((value - 1.0) * 100)) for value in multipliers]
    if len(set(labels)) != len(labels):
        raise ValueError("Scenario multipliers must produce unique percentage labels.")

    validation_record, validation_path = input_artifacts["validation_report"]
    validation = json.loads(validation_path.read_text(encoding="utf-8"))
    network_record, _ = input_artifacts["network"]
    routes_record, _ = input_artifacts["combined_route_file"]
    if (
        not isinstance(validation, dict)
        or validation.get("status") not in {"PASS", "CONDITIONAL_PASS"}
        or validation.get("network_artifact_id") != network_record["artifact_id"]
        or validation.get("route_artifact_id") != routes_record["artifact_id"]
        or validation.get("network_loaded") is not True
    ):
        raise ValueError("G10 validation report does not match this execution.")

    production_record, production_path = input_artifacts[
        "production_simulation_report"
    ]
    production = json.loads(production_path.read_text(encoding="utf-8"))
    if (
        not isinstance(production, dict)
        or production.get("duration_s") != duration
        or production.get("network_artifact_id") != network_record["artifact_id"]
        or production.get("route_artifact_id") != routes_record["artifact_id"]
        or production.get("validation_artifact_id")
        != validation_record["artifact_id"]
    ):
        raise ValueError("G10 production report does not match this execution.")

    constraint_record, constraint_path = input_artifacts[
        "route_direction_constraints"
    ]
    constraints = json.loads(constraint_path.read_text(encoding="utf-8"))
    if (
        not isinstance(constraints, dict)
        or constraints.get("artifact_id") != constraint_record["artifact_id"]
    ):
        raise ValueError("G10 route constraints do not match the G6 artifact.")

    def project_relative(path: Path) -> str:
        try:
            return path.resolve(strict=True).relative_to(
                execution.project_root
            ).as_posix()
        except ValueError as exc:
            raise ValueError(
                "G10 inputs and outputs must remain inside the project root."
            ) from exc

    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        agent_runs_root = stage_root / "legacy-agent-runs"
        execution_config_path = _write_execution_config(
            execution,
            stage_root,
            agent_runs_root=agent_runs_root,
        )
        execution_config = yaml.safe_load(
            execution_config_path.read_text(encoding="utf-8")
        )
        if not isinstance(execution_config, dict):
            raise ValueError("G10 execution configuration must be a mapping.")
        inputs = execution_config.setdefault("inputs", {})
        outputs = execution_config.setdefault("outputs", {})
        if not isinstance(inputs, dict) or not isinstance(outputs, dict):
            raise ValueError("G10 execution configuration paths must be mappings.")
        for config_key, artifact_name in (
            ("corridor_network", "network"),
            ("ramp_mapping", "ramp_mapping_input"),
            ("directional_route_constraints", "route_direction_constraints"),
            ("corridor_sequence", "route_corridor_sequence_input"),
        ):
            inputs[config_key] = project_relative(input_artifacts[artifact_name][1])
        execution_config_path.write_text(
            yaml.safe_dump(execution_config, sort_keys=False),
            encoding="utf-8",
        )

        runs_value = outputs.get("runs")
        if not isinstance(runs_value, str) or not runs_value.strip():
            raise ValueError("G10 execution outputs.runs must be a project-relative path.")
        legacy_runs_root = (execution.project_root / runs_value).resolve()
        try:
            legacy_runs_root.relative_to(execution.run_root)
        except ValueError as exc:
            raise ValueError("G10 legacy run outputs must remain in this execution.") from exc
        legacy_run_root = legacy_runs_root / execution.run_id
        legacy_run_root.mkdir(parents=True, exist_ok=False)

        bridge_artifacts: dict[str, Path] = {}
        for artifact_name, filename in (
            ("production_simulation_report", "production_simulation_report.json"),
            ("validation_report", "validation_report.json"),
            ("production_simulation_statistics", "statistics.xml"),
        ):
            destination = legacy_run_root / filename
            shutil.copy2(input_artifacts[artifact_name][1], destination)
            bridge_artifacts[artifact_name] = destination
        od_root = legacy_run_root / "od"
        for direction, artifact_name in zip(directions, od_pair_names):
            destination = od_root / direction.lower() / "od_pairs.csv"
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(input_artifacts[artifact_name][1], destination)
        register_run_artifacts(
            execution.project_root,
            runs_value,
            execution.run_id,
            "G10 Execution Input Bridge",
            bridge_artifacts,
        )

        traffic_agent = _configured_agent_script(execution, "traffic_analysis")
        _run_agent(
            [
                sys.executable,
                str(traffic_agent),
                "--config",
                str(execution_config_path),
                "--project-root",
                str(execution.project_root),
                "--run-id",
                execution.run_id,
            ],
            execution.project_root,
            "Traffic Analysis Agent",
            timeout=max(1800, duration * 3),
        )
        traffic_output = legacy_run_root / "traffic_analysis"
        traffic_summary_path = traffic_output / "corridor_performance_summary.json"
        traffic_report = json.loads(
            traffic_summary_path.read_text(encoding="utf-8")
        )
        corridor_performance = (
            traffic_report.get("corridor_performance")
            if isinstance(traffic_report, dict)
            else None
        )
        simulation_end = (
            corridor_performance.get("simulation_end_s")
            if isinstance(corridor_performance, dict)
            else None
        )
        if (
            not isinstance(traffic_report, dict)
            or traffic_report.get("status")
            not in {"PASS", "PASS_WITH_REPORTED_LIMITATIONS"}
            or simulation_end != duration
        ):
            raise ValueError(
                "Traffic analysis status or duration does not match production."
            )
        traffic_report["simulation_end_s"] = simulation_end
        traffic_report["production_artifact_id"] = production_record["artifact_id"]
        traffic_report["validation_artifact_id"] = validation_record["artifact_id"]
        traffic_summary_path.write_text(
            json.dumps(traffic_report, indent=2) + "\n",
            encoding="utf-8",
        )

        if multipliers:
            scenario_agent = _configured_agent_script(execution, "scenario_analysis")
            scenario_timeout = (
                max(3600, duration * 2) * len(multipliers)
            ) + 300
            _run_agent(
                [
                    sys.executable,
                    str(scenario_agent),
                    "--config",
                    str(execution_config_path),
                    "--project-root",
                    str(execution.project_root),
                    "--run-id",
                    execution.run_id,
                ],
                execution.project_root,
                "Scenario Analysis Agent",
                timeout=scenario_timeout,
            )
            scenario_output = legacy_run_root / "scenario"
            scenario_summary_path = scenario_output / "scenario_summary.json"
            comparison_path = scenario_output / "scenario_comparison.json"
            scenario_summary = json.loads(
                scenario_summary_path.read_text(encoding="utf-8")
            )
            comparison = json.loads(comparison_path.read_text(encoding="utf-8"))
            results = (
                scenario_summary.get("scenarios")
                if isinstance(scenario_summary, dict)
                else None
            )
            comparison_rows = (
                comparison.get("scenarios")
                if isinstance(comparison, dict)
                else None
            )
            if (
                not isinstance(scenario_summary, dict)
                or scenario_summary.get("status")
                not in {"PASS", "CONDITIONAL_PASS", "FAIL"}
                or not isinstance(results, list)
                or len(results) != len(multipliers)
                or not isinstance(comparison, dict)
                or not isinstance(comparison_rows, list)
                or len(comparison_rows) != len(multipliers)
            ):
                raise ValueError(
                    "Scenario analysis did not produce every configured scenario."
                )
            for result, row, multiplier in zip(
                results,
                comparison_rows,
                multipliers,
            ):
                if (
                    not isinstance(result, dict)
                    or not isinstance(row, dict)
                    or result.get("demand_multiplier") != multiplier
                    or result.get("duration_seconds") != duration
                    or row.get("demand_multiplier") != multiplier
                    or row.get("duration_seconds") != duration
                ):
                    raise ValueError(
                        "Scenario output does not match configured multipliers or duration."
                    )
                route_summary = result.get("route_summary")
                if not isinstance(route_summary, dict) or any(
                    not isinstance(route_summary.get(direction), dict)
                    or route_summary[direction].get(
                        "directional_route_constraints_artifact_id"
                    )
                    != constraint_record["artifact_id"]
                    for direction in directions
                ):
                    raise ValueError(
                        "Scenario routes did not use this execution's G6 directional constraints."
                    )
            lineage = {
                "production_artifact_id": production_record["artifact_id"],
                "validation_artifact_id": validation_record["artifact_id"],
                "route_direction_constraints_artifact_id": constraint_record[
                    "artifact_id"
                ],
            }
            scenario_summary.update(lineage)
            comparison.update(lineage)
            comparison["status"] = (
                "FAIL"
                if scenario_summary["status"] == "FAIL"
                else "PASS"
            )
            scenario_summary_path.write_text(
                json.dumps(scenario_summary, indent=2) + "\n",
                encoding="utf-8",
            )
            comparison_path.write_text(
                json.dumps(comparison, indent=2) + "\n",
                encoding="utf-8",
            )
        else:
            scenario_output = stage_root / "scenario-analysis"
            scenario_output.mkdir()
            scenario_summary_path = scenario_output / "scenario_summary.json"
            comparison_path = scenario_output / "scenario_comparison.json"
            skipped = {
                "run_id": execution.run_id,
                "status": "SKIPPED",
                "duration_seconds": duration,
                "scenarios": [],
                "production_artifact_id": production_record["artifact_id"],
                "validation_artifact_id": validation_record["artifact_id"],
                "route_direction_constraints_artifact_id": constraint_record[
                    "artifact_id"
                ],
            }
            scenario_summary_path.write_text(
                json.dumps(skipped, indent=2) + "\n",
                encoding="utf-8",
            )
            comparison_path.write_text(
                json.dumps(
                    {
                        "run_id": execution.run_id,
                        "duration_seconds": duration,
                        "status": "SKIPPED",
                        "scenarios": [],
                        "production_artifact_id": production_record["artifact_id"],
                        "validation_artifact_id": validation_record["artifact_id"],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

        analysis_config_inputs = (
            "network",
            "ramp_mapping_input",
            "route_direction_constraints",
            "route_corridor_sequence_input",
            *od_pair_names,
        )
        traffic_inputs = (
            "analysis_execution_config",
            "production_simulation_report",
            "production_simulation_statistics",
            "validation_report",
            "ramp_mapping_input",
        )
        scenario_inputs = (
            "analysis_execution_config",
            "production_simulation_report",
            "production_simulation_statistics",
            "validation_report",
            "network",
            "ramp_mapping_input",
            "route_direction_constraints",
            "route_corridor_sequence_input",
            *od_pair_names,
        )
        return {
            "analysis_execution_config": ArtifactOutput(
                execution_config_path,
                "G10 Analysis Adapter",
                "application/yaml",
                inputs=analysis_config_inputs,
            ),
            "traffic_analysis_summary": ArtifactOutput(
                traffic_summary_path,
                "Traffic Analysis Agent G10",
                "application/json",
                inputs=traffic_inputs,
            ),
            "traffic_analysis_report": ArtifactOutput(
                traffic_output / "traffic_analysis_report.csv",
                "Traffic Analysis Agent G10",
                "text/csv",
                inputs=traffic_inputs,
            ),
            "corridor_flow_balance": ArtifactOutput(
                traffic_output / "corridor_flow_balance.csv",
                "Traffic Analysis Agent G10",
                "text/csv",
                inputs=traffic_inputs,
            ),
            "scenario_analysis_summary": ArtifactOutput(
                scenario_summary_path,
                "Scenario Analysis Agent G10",
                "application/json",
                inputs=scenario_inputs,
            ),
            "scenario_comparison": ArtifactOutput(
                comparison_path,
                "Scenario Analysis Agent G10",
                "application/json",
                inputs=scenario_inputs,
            ),
        }

    return run_gated_stage(
        execution,
        "G10",
        "Traffic and Scenario Analysis Agent G10",
        operation,
        input_references=tuple(references),
    )


def run_report_and_registry_stage(
    execution: WorkflowExecution,
    config_path: str | Path,
) -> dict[str, Any]:
    """Generate an execution-scoped report and index its run evidence."""
    manifest_path = execution.run_root / "artifacts.json"
    artifact_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    artifact_records = artifact_manifest.get("artifacts")
    if (
        artifact_manifest.get("schema_version") != 2
        or artifact_manifest.get("execution_id") != execution.execution_id
        or not isinstance(artifact_records, dict)
        or "report_status" in artifact_records
        or "technical_report" in artifact_records
    ):
        raise ValueError("G11 requires an unreported v2 execution manifest.")

    upstream_names = tuple(sorted(artifact_records))
    references = [
        _input_reference(
            execution,
            config_path,
            provenance="Source corridor configuration for this execution.",
        )
    ]
    for name in upstream_names:
        record = artifact_records[name]
        artifact_id = record.get("artifact_id") if isinstance(record, dict) else None
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise ValueError(f"G11 upstream artifact {name!r} has no artifact ID.")
        references.append(
            {
                "kind": "artifact",
                "artifact_id": artifact_id,
                "name": name,
                "required": True,
            }
        )

    source_names = (
        "validation_report",
        "production_simulation_report",
        "traffic_analysis_summary",
        "scenario_comparison",
    )
    source_artifacts: dict[str, tuple[dict[str, Any], Path]] = {}
    for name in source_names:
        record = artifact_records.get(name)
        if not isinstance(record, dict):
            raise ValueError(f"G11 requires this execution's {name!r} artifact.")
        relative = record.get("path")
        artifact_id = record.get("artifact_id")
        expected_hash = record.get("sha256")
        if (
            not isinstance(relative, str)
            or not relative.strip()
            or not isinstance(artifact_id, str)
            or not artifact_id.strip()
            or not isinstance(expected_hash, str)
        ):
            raise ValueError(f"G11 artifact {name!r} has invalid metadata.")
        path = (execution.run_root / relative).resolve(strict=True)
        try:
            path.relative_to(execution.run_root)
        except ValueError as exc:
            raise ValueError(f"G11 artifact {name!r} is outside this run.") from exc
        if _sha256_file(path) != expected_hash:
            raise ValueError(f"G11 artifact {name!r} checksum mismatch.")
        source_artifacts[name] = (record, path)

    scenario_comparison = json.loads(
        source_artifacts["scenario_comparison"][1].read_text(encoding="utf-8")
    )
    scenarios = scenario_comparison.get("scenarios")
    if not isinstance(scenarios, list):
        raise ValueError("G11 scenario comparison must contain a scenarios list.")
    scenario_config = execution.config.get("scenario")
    multipliers = (
        scenario_config.get("multipliers")
        if isinstance(scenario_config, Mapping)
        else []
    )
    scenario_required = isinstance(multipliers, list) and any(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value > 1
        for value in multipliers
    )

    def operation(stage_root: Path) -> Mapping[str, ArtifactOutput]:
        agent_runs_root = stage_root / "legacy-agent-runs"
        execution_config_path = _write_execution_config(
            execution,
            stage_root,
            agent_runs_root=agent_runs_root,
        )
        execution_config = yaml.safe_load(
            execution_config_path.read_text(encoding="utf-8")
        )
        if not isinstance(execution_config, dict):
            raise ValueError("G11 execution configuration must be a mapping.")
        runs_value = execution_config.get("outputs", {}).get("runs")
        if not isinstance(runs_value, str) or not runs_value.strip():
            raise ValueError("G11 execution outputs.runs must be configured.")
        legacy_run_root = _project_path(execution, runs_value) / execution.run_id
        try:
            legacy_run_root.relative_to(execution.run_root)
        except ValueError as exc:
            raise ValueError("G11 report outputs must remain in this execution.") from exc
        legacy_run_root.mkdir(parents=True, exist_ok=False)

        report_inputs = legacy_run_root / "report-inputs"
        report_inputs.mkdir()
        bridge_artifacts: dict[str, Path] = {}
        for name, (record, source_path) in source_artifacts.items():
            destination = report_inputs / f"{name}.json"
            shutil.copy2(source_path, destination)
            bridge_artifacts[name] = destination
        register_run_artifacts(
            execution.project_root,
            runs_value,
            execution.run_id,
            "G11 Execution Input Bridge",
            bridge_artifacts,
        )

        report_agent = _configured_agent_script(execution, "report")
        report_output = legacy_run_root / "report"
        _run_agent(
            [
                sys.executable,
                str(report_agent),
                "--config",
                str(execution_config_path),
                "--project-root",
                str(execution.project_root),
                "--run-id",
                execution.run_id,
                "--output",
                str(report_output),
            ],
            execution.project_root,
            "Report Agent",
            timeout=300,
        )

        report_manifest_path = legacy_run_root / "report_agent.json"
        report_manifest = json.loads(
            report_manifest_path.read_text(encoding="utf-8")
        )
        if (
            not isinstance(report_manifest, dict)
            or report_manifest.get("run_id") != execution.run_id
            or report_manifest.get("corridor_id") != execution.corridor_id
            or report_manifest.get("agent") != "Report Agent"
            or report_manifest.get("status") != "PASS"
        ):
            raise ValueError("G11 Report Agent manifest does not match this execution.")
        report_manifest["schema_version"] = 1
        report_manifest["workflow_id"] = WORKFLOW_ID
        report_manifest["execution_id"] = execution.execution_id
        report_manifest_path.write_text(
            json.dumps(report_manifest, indent=2) + "\n",
            encoding="utf-8",
        )

        report_status_path = report_output / "report_status.json"
        report_status = json.loads(report_status_path.read_text(encoding="utf-8"))
        if not isinstance(report_status, dict):
            raise ValueError("G11 Report Agent status must be a JSON object.")
        report_output_value = report_status.get("output")
        if not isinstance(report_output_value, str) or not report_output_value.strip():
            raise ValueError("G11 Report Agent status must identify its report output.")
        report_path = Path(report_output_value)
        if not report_path.is_absolute():
            report_path = legacy_run_root / report_path
        report_path = report_path.resolve(strict=True)
        try:
            report_path.relative_to(legacy_run_root)
        except ValueError as exc:
            raise ValueError("G11 technical report is outside its run directory.") from exc
        if (
            report_status.get("status") != "PASS"
            or report_status.get("project_id") != execution.corridor_id
        ):
            raise ValueError("G11 Report Agent status does not match the corridor.")

        acceptance_artifact_names = (
            "baseline_acceptance",
            "workflow_baseline_acceptance_g5",
            "workflow_baseline_acceptance_g6",
            "workflow_baseline_acceptance_g8",
            "workflow_acceptance_g10",
        )
        acceptance_references = []
        baseline_acceptance_status = "NOT_ACCEPTED"
        for name in acceptance_artifact_names:
            record = artifact_records.get(name)
            if record is None:
                if name == "baseline_acceptance":
                    raise ValueError("G11 requires the registered G3 baseline acceptance.")
                continue
            if not isinstance(record, dict):
                raise ValueError(f"G11 acceptance artifact {name!r} is invalid.")
            relative = record.get("path")
            artifact_id = record.get("artifact_id")
            expected_hash = record.get("sha256")
            if (
                not isinstance(relative, str)
                or not relative.strip()
                or not isinstance(artifact_id, str)
                or not artifact_id.strip()
                or not isinstance(expected_hash, str)
            ):
                raise ValueError(f"G11 acceptance artifact {name!r} has invalid metadata.")
            path = (execution.run_root / relative).resolve(strict=True)
            try:
                path.relative_to(execution.run_root)
            except ValueError as exc:
                raise ValueError(
                    f"G11 acceptance artifact {name!r} is outside this run."
                ) from exc
            if _sha256_file(path) != expected_hash:
                raise ValueError(f"G11 acceptance artifact {name!r} checksum mismatch.")
            acceptance_document = json.loads(path.read_text(encoding="utf-8"))
            decisions = (
                acceptance_document.get("decisions")
                if isinstance(acceptance_document, dict)
                else None
            )
            if not isinstance(decisions, list):
                raise ValueError(
                    f"G11 acceptance artifact {name!r} has no decisions list."
                )
            for decision in decisions:
                if not isinstance(decision, dict):
                    continue
                subject = decision.get("subject")
                subject = subject if isinstance(subject, dict) else {}
                reference = {
                    "acceptance_name": name,
                    "acceptance_artifact_id": artifact_id,
                    "acceptance_sha256": expected_hash,
                    "scope": decision.get("scope", "unspecified scope"),
                    "status": decision.get("status", "unspecified status"),
                    "gate_id": decision.get("gate_id"),
                    "subject_artifact_id": subject.get("artifact_id"),
                    "subject_sha256": subject.get("sha256"),
                    "accepted_by": decision.get("accepted_by"),
                }
                acceptance_references.append(reference)
                if (
                    name == "baseline_acceptance"
                    and reference["scope"] == "network_baseline"
                    and reference["status"] == "accepted"
                ):
                    baseline_acceptance_status = "ACCEPTED"
        if not acceptance_references:
            raise ValueError("G11 found no recorded acceptance decisions.")

        traffic_summary = json.loads(
            source_artifacts["traffic_analysis_summary"][1].read_text(
                encoding="utf-8"
            )
        )
        scenario_manifest = None
        if scenario_required:
            scenario_manifest_path = (
                source_artifacts["scenario_comparison"][1].parent.parent
                / "scenario_agent.json"
            )
            scenario_manifest = json.loads(
                scenario_manifest_path.read_text(encoding="utf-8")
            )
            if (
                not isinstance(scenario_manifest, dict)
                or scenario_manifest.get("run_id") != execution.run_id
                or scenario_manifest.get("corridor_id") != execution.corridor_id
                or scenario_manifest.get("agent") != "Scenario Analysis Agent"
            ):
                raise ValueError(
                    "G11 scenario agent manifest does not match this execution."
                )
            registry_manifest_root = stage_root / "registry-manifests"
            registry_manifest_root.mkdir()
            scenario_manifest_path = (
                registry_manifest_root / "scenario_analysis_agent.json"
            )
            scenario_manifest["schema_version"] = 1
            scenario_manifest["workflow_id"] = WORKFLOW_ID
            scenario_manifest["execution_id"] = execution.execution_id
            scenario_manifest_path.write_text(
                json.dumps(scenario_manifest, indent=2) + "\n",
                encoding="utf-8",
            )

        database = execution.runs_root / "runs.db"
        if not database.is_file():
            raise FileNotFoundError(f"G11 run registry is missing: {database}")
        connection = open_registry(database)
        try:
            register_manifest(connection, report_manifest, report_manifest_path)
            if scenario_manifest is not None:
                register_manifest(
                    connection,
                    scenario_manifest,
                    scenario_manifest_path,
                )
            register_scenarios(
                connection,
                execution.run_id,
                scenarios,
                execution_id=execution.execution_id,
            )
            registered_agents = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT agent, status FROM runs
                    WHERE run_id=? AND execution_id=?
                    ORDER BY agent
                    """,
                    (execution.run_id, execution.execution_id),
                ).fetchall()
            ]
            registered_scenarios = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT scenario_name, demand_multiplier,
                           duration_seconds, status
                    FROM scenarios
                    WHERE run_id=? AND execution_id=?
                    ORDER BY demand_multiplier, scenario_name
                    """,
                    (execution.run_id, execution.execution_id),
                ).fetchall()
            ]
        finally:
            connection.close()

        lineage_names = tuple(sorted(artifact_records))
        technical_report_id = str(uuid.uuid4())
        report_status_id = str(uuid.uuid4())
        acceptance_lines = [
            "- "
            + f"{reference['scope']} ({reference['status']})"
            + (
                f", {reference['gate_id']}"
                if reference["gate_id"]
                else ""
            )
            + f"; acceptance artifact `{reference['acceptance_artifact_id']}` "
            + f"(SHA-256 `{reference['acceptance_sha256']}`); "
            + f"subject `{reference['subject_artifact_id']}` "
            + f"(SHA-256 `{reference['subject_sha256']}`)."
            for reference in acceptance_references
        ]
        limitation_lines = [
            f"- {item}"
            for item in traffic_summary.get("limitations", [])
            if isinstance(item, str)
        ]
        warning_lines = [
            f"- {item}"
            for item in (
                scenario_manifest.get("warnings", [])
                if isinstance(scenario_manifest, dict)
                else []
            )
            if isinstance(item, str)
        ]
        report_lines = [
            "",
            "## Execution lineage, limitations, and acceptance",
            "",
            f"- Workflow ID: `{WORKFLOW_ID}`",
            f"- Run ID: `{execution.run_id}`",
            f"- Execution ID: `{execution.execution_id}`",
            "- G8 validation artifact: "
            + f"`{source_artifacts['validation_report'][0]['artifact_id']}`",
            "- G9 production artifact: "
            + f"`{source_artifacts['production_simulation_report'][0]['artifact_id']}`",
            "- G10 traffic analysis artifact: "
            + f"`{source_artifacts['traffic_analysis_summary'][0]['artifact_id']}`",
            "- G10 scenario comparison artifact: "
            + f"`{source_artifacts['scenario_comparison'][0]['artifact_id']}`",
            "",
            "### Reported limitations",
            "",
            *(limitation_lines or ["- No traffic-analysis limitations reported."]),
            "",
            "### Scenario warnings",
            "",
            *(warning_lines or ["- No scenario warnings reported."]),
            "",
            "### Recorded acceptance decisions",
            "",
            *acceptance_lines,
            "",
            "### Run registry",
            "",
            f"- Registered agent manifests: {len(registered_agents)}",
            f"- Registered scenario results: {len(registered_scenarios)}",
        ]
        with report_path.open("a", encoding="utf-8") as stream:
            stream.write("\n".join(report_lines))

        upstream_ids = [
            artifact_records[name]["artifact_id"] for name in lineage_names
        ]
        report_status["workflow_id"] = WORKFLOW_ID
        report_status["execution_id"] = execution.execution_id
        report_status["baseline_acceptance_status"] = baseline_acceptance_status
        report_status["acceptance_references"] = acceptance_references
        report_status["artifact_ids"] = sorted(
            {*upstream_ids, technical_report_id, report_status_id}
        )
        report_status["registry_summary"] = {
            "agents": registered_agents,
            "scenarios": registered_scenarios,
        }
        report_status_path.write_text(
            json.dumps(report_status, indent=2) + "\n",
            encoding="utf-8",
        )
        return {
            "technical_report": ArtifactOutput(
                report_path,
                "Report Agent G11",
                "text/markdown",
                inputs=lineage_names,
                artifact_id=technical_report_id,
            ),
            "report_status": ArtifactOutput(
                report_status_path,
                "Report and Run Registry Agent G11",
                "application/json",
                inputs=(*lineage_names, "technical_report"),
                artifact_id=report_status_id,
            ),
        }

    readiness_report = run_gated_stage(
        execution,
        "G11",
        "Report and Run Registry Agent G11",
        operation,
        input_references=tuple(references),
    )
    stage_manifest_path = (
        execution.run_root
        / "agents"
        / "g11_report_and_run_registry_agent_g11.json"
    )
    stage_manifest = json.loads(stage_manifest_path.read_text(encoding="utf-8"))
    if not isinstance(stage_manifest, dict) or stage_manifest.get("status") != "PASS":
        raise ValueError("G11 finalized stage manifest is missing or not passing.")

    connection = open_registry(execution.runs_root / "runs.db")
    try:
        registered_agents = [
            dict(row)
            for row in connection.execute(
                """
                SELECT agent, status FROM runs
                WHERE run_id=? AND execution_id=?
                ORDER BY agent
                """,
                (execution.run_id, execution.execution_id),
            ).fetchall()
        ]
        registered_scenarios = [
            dict(row)
            for row in connection.execute(
                """
                SELECT scenario_name, demand_multiplier,
                       duration_seconds, status
                FROM scenarios
                WHERE run_id=? AND execution_id=?
                ORDER BY demand_multiplier, scenario_name
                """,
                (execution.run_id, execution.execution_id),
            ).fetchall()
        ]
    finally:
        connection.close()

    artifact_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    artifacts = artifact_manifest["artifacts"]
    report_path = execution.run_root / artifacts["technical_report"]["path"]
    report_status_path = execution.run_root / artifacts["report_status"]["path"]
    report_text = report_path.read_text(encoding="utf-8")
    registry_marker = "\n### Run registry\n"
    if registry_marker not in report_text:
        raise ValueError("G11 technical report is missing its registry summary.")
    report_text = report_text.split(registry_marker, 1)[0] + (
        registry_marker
        + "\n"
        + f"- Registered agent manifests after G11 finalization: "
        + f"{len(registered_agents)}\n"
        + f"- Registered scenario results: {len(registered_scenarios)}\n"
        + f"- G11 stage record: `{stage_manifest['agent']}` "
        + f"({stage_manifest['status']}).\n"
    )
    report_path.write_text(report_text, encoding="utf-8")

    report_status = json.loads(report_status_path.read_text(encoding="utf-8"))
    report_status["registry_summary"] = {
        "agents": registered_agents,
        "scenarios": registered_scenarios,
    }
    report_status["g11_stage_record"] = {
        "agent": stage_manifest["agent"],
        "stage": stage_manifest["stage"],
        "status": stage_manifest["status"],
        "artifact_ids": stage_manifest.get("artifact_ids", []),
    }
    report_status_path.write_text(
        json.dumps(report_status, indent=2) + "\n",
        encoding="utf-8",
    )
    for name in ("technical_report", "report_status"):
        artifacts[name]["sha256"] = _sha256_file(
            execution.run_root / artifacts[name]["path"]
        )
    manifest_path.write_text(
        json.dumps(artifact_manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    return readiness_report
