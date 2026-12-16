"""Evaluate full-pipeline readiness from configuration and run-scoped evidence."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Literal

from contract_normalization import (
    ContractNormalizationError,
    NormalizedArtifact,
    NormalizedArtifactManifest,
    normalize_artifact_manifest,
    verify_normalized_artifact,
)
from corridor_config import AGENT_SCRIPT_KEYS, assess_corridor_readiness, enabled_directions
from project_setup_agent import PROJECT_SETUP_REQUIRED_PATH_INPUTS
from run_artifacts import ARTIFACTS_FILENAME, run_directory


ReadinessTarget = Literal["smoke", "production", "workflow_complete"]
WORKFLOW_ID = "freeway-corridor-simulation"
GATE_STAGES = (
    "Configuration and environment",
    "Corridor definition",
    "Data preparation",
    "Network",
    "Ramp mapping",
    "OD demand",
    "Route generation",
    "Smoke simulation",
    "Smoke validation / production authorization",
    "Production simulation",
    "Traffic analysis and scenarios",
    "Report and run registry",
)
TARGET_GATE_INDEX = {"smoke": 6, "production": 8, "workflow_complete": 11}
OD_LIMIT_KEYS = {
    "EB": "EB_OD_unallocated_veh_h",
    "WB": "WB_OD_unallocated_veh_h",
}
OD_DESTINATION_LIMIT_KEYS = {
    "EB": "EB_destination_shortfall_veh_h",
    "WB": "WB_destination_shortfall_veh_h",
}
ROUTE_LIMIT_KEYS = {
    "EB": "EB_route_veh_h",
    "WB": "WB_route_veh_h",
}
JSON_ARTIFACTS = {
    "corridor_definition_report",
    "data_summary",
    "network_summary",
    "ramp_mapping_report",
    "ramp_mapping_source",
    "ramp_mapping_reconciliation",
    "ramp_mapping_review",
    "ramp_mapping_acceptance",
    "od_summary",
    "route_direction_constraints",
    "route_summary",
    "route_validation_report",
    "baseline_acceptance",
    "workflow_baseline_acceptance_g5",
    "workflow_baseline_acceptance_g6",
    "workflow_baseline_acceptance_g8",
    "workflow_acceptance_g10",
    "smoke_simulation_report",
    "validation_report",
    "production_simulation_report",
    "traffic_analysis_summary",
    "scenario_analysis_summary",
    "scenario_comparison",
    "report_status",
}
REQUIRED_ARTIFACTS = {
    "G1": ("corridor_definition_report",),
    "G2": ("data_summary",),
    "G3": ("network_summary", "network", "baseline_acceptance"),
    "G4": (
        "ramp_mapping_report",
        "ramp_mapping_reconciliation",
        "ramp_mapping_review",
        "ramp_mapping_acceptance",
        "ramp_mapping_input",
        "ramp_inventory_input",
    ),
    "G5": ("od_summary", "od_execution_config"),
    "G6": (
        "route_corridor_sequence_input",
        "route_direction_constraints",
        "route_execution_config",
        "route_summary",
        "route_validation_report",
        "combined_route_file",
    ),
    "G7": ("smoke_simulation_report", "network", "combined_route_file"),
    "G8": (
        "od_summary",
        "route_summary",
        "smoke_simulation_report",
        "validation_report",
    ),
    "G9": (
        "network",
        "combined_route_file",
        "validation_report",
        "production_simulation_report",
    ),
    "G10": (
        "production_simulation_report",
        "traffic_analysis_summary",
        "scenario_comparison",
    ),
    "G11": ("technical_report", "report_status"),
}
REQUIRED_ARTIFACT_INPUTS = {
    "G2": {
        "data_summary": ("corridor_definition_report",),
    },
    "G4": {
        "ramp_mapping_report": (
            "network",
            "data_summary",
            "ramp_mapping_input",
            "ramp_inventory_input",
        ),
        "ramp_mapping_reconciliation": (
            "ramp_mapping_report",
            "ramp_mapping_input",
            "ramp_inventory_input",
        ),
        "ramp_mapping_review": (
            "ramp_mapping_report",
            "ramp_mapping_reconciliation",
        ),
        "ramp_mapping_acceptance": (
            "ramp_mapping_report",
            "ramp_mapping_review",
        ),
    },
    "G5": {
        "od_execution_config": (
            "network",
            "data_summary",
            "ramp_mapping_report",
            "ramp_mapping_input",
        ),
        "od_summary": (
            "network",
            "data_summary",
            "ramp_mapping_report",
            "ramp_mapping_input",
            "od_execution_config",
        ),
    },
    "G6": {
        "route_direction_constraints": (
            "network",
            "ramp_mapping_input",
            "route_corridor_sequence_input",
        ),
        "route_execution_config": (
            "network",
            "od_summary",
            "ramp_mapping_input",
            "route_direction_constraints",
        ),
        "route_summary": (
            "network",
            "od_summary",
            "ramp_mapping_input",
            "route_execution_config",
            "route_direction_constraints",
        ),
        "combined_route_file": (
            "network",
            "od_summary",
            "ramp_mapping_input",
            "route_execution_config",
            "route_direction_constraints",
        ),
        "route_validation_report": (
            "network",
            "od_summary",
            "ramp_mapping_input",
            "route_execution_config",
            "route_direction_constraints",
            "route_summary",
            "combined_route_file",
        ),
    },
    "G7": {
        "smoke_simulation_report": ("network", "combined_route_file"),
    },
    "G8": {
        "validation_report": (
            "network",
            "od_summary",
            "route_summary",
            "combined_route_file",
            "smoke_simulation_report",
        ),
    },
    "G9": {
        "production_simulation_report": (
            "network",
            "combined_route_file",
            "validation_report",
        ),
    },
    "G10": {
        "traffic_analysis_summary": (
            "analysis_execution_config",
            "production_simulation_report",
            "production_simulation_statistics",
            "validation_report",
            "ramp_mapping_input",
        ),
        "scenario_comparison": (
            "analysis_execution_config",
            "production_simulation_report",
            "production_simulation_statistics",
            "validation_report",
            "network",
            "ramp_mapping_input",
            "route_direction_constraints",
            "route_corridor_sequence_input",
        ),
    },
}


def _gate(
    index: int,
    *,
    status: str = "NOT_RUN",
    evidence: list[dict[str, Any]] | None = None,
    conditions: list[str] | None = None,
    blockers: list[str] | None = None,
    missing_evidence: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": f"G{index}",
        "stage": GATE_STAGES[index],
        "status": status,
        "evidence": evidence or [],
        "conditions": conditions or [],
        "blockers": blockers or [],
        "missing_evidence": missing_evidence or [],
    }


def _finding_message(report: dict[str, Any]) -> list[str]:
    return list(
        dict.fromkeys(item["message"] for item in report.get("blockers", []))
    )


def _sumo_executable(config: dict[str, Any], project_root: Path) -> Path | None:
    simulation = config.get("simulation", {})
    configured = simulation.get("sumo_executable") if isinstance(simulation, dict) else None
    if isinstance(configured, str) and configured.strip():
        candidate = Path(configured).expanduser()
        if candidate.is_absolute() or "\\" in configured or "/" in configured:
            if not candidate.is_absolute():
                candidate = project_root / candidate
            return candidate.resolve()
        located = shutil.which(configured)
        if located:
            return Path(located).resolve()
    located = shutil.which("sumo")
    return Path(located).resolve() if located else None


def _output_root_findings(config: dict[str, Any], project_root: Path) -> list[str]:
    outputs = config.get("outputs")
    if not isinstance(outputs, dict):
        return ["outputs.runs must identify the project run root."]
    value = outputs.get("runs")
    if not isinstance(value, str) or not value.strip():
        return ["outputs.runs must identify the project run root."]
    configured = Path(value).expanduser()
    if configured.is_absolute() or any(part == ".." for part in configured.parts):
        return ["outputs.runs must remain inside the project root."]
    destination = (project_root / configured).resolve()
    try:
        destination.relative_to(project_root.resolve())
    except ValueError:
        return ["outputs.runs resolves outside the project root."]
    ancestor = destination
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if not ancestor.is_dir():
        return [f"Run-root parent is not a directory: {ancestor}"]
    if not os.access(ancestor, os.W_OK | os.X_OK):
        return [f"Run-root parent is not writable: {ancestor}"]
    return []


def _read_manifest(
    *,
    project_root: Path,
    config: dict[str, Any],
    run_id: str,
    execution_id: str | None,
) -> tuple[NormalizedArtifactManifest | None, dict[str, NormalizedArtifact], str | None]:
    outputs = config.get("outputs", {})
    runs_root_value = outputs.get("runs", "runs") if isinstance(outputs, dict) else "runs"
    if not isinstance(runs_root_value, str) or not runs_root_value.strip():
        return None, {}, "outputs.runs must be a non-empty project-relative path."
    runs_root = Path(runs_root_value).expanduser()
    if runs_root.is_absolute() or any(part == ".." for part in runs_root.parts):
        return None, {}, "outputs.runs must remain inside the project root."
    resolved_runs_root = (project_root / runs_root).resolve()
    try:
        registered_paths = _read_registered_manifest_paths(
            project_root,
            resolved_runs_root,
            run_id,
            execution_id,
        )
        run_root = _indexed_run_root(
            project_root,
            resolved_runs_root,
            run_id,
            registered_paths,
        )
        manifest_path = _artifact_manifest_path(run_root, registered_paths)
    except (OSError, ValueError) as exc:
        return None, {}, f"Run location cannot be verified: {exc}"
    if not manifest_path.is_file():
        return None, {}, f"Run artifact manifest is missing: {manifest_path}"
    try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        schema_version = raw_manifest.get("schema_version") if isinstance(raw_manifest, dict) else None
        project = config.get("project", {})
        corridor_id = project.get("id") if isinstance(project, dict) else None
        indexed_manifest_root = (
            manifest_path.parent.resolve(strict=True)
            if schema_version == 2
            else run_root
        )
        indexed_manifest_root.relative_to(resolved_runs_root)
        manifest = normalize_artifact_manifest(
            raw_manifest,
            expected_run_id=run_id,
            project_root=project_root,
            runs_root=resolved_runs_root,
            indexed_run_root=indexed_manifest_root,
            indexed_corridor_id=(
                corridor_id if schema_version == 2 and isinstance(corridor_id, str) else None
            ),
        )
        if execution_id is not None and manifest.execution_id != execution_id:
            raise ContractNormalizationError(
                "Run artifact manifest execution_id does not match the selection"
            )
        artifacts: dict[str, NormalizedArtifact] = {}
        for name, artifact in manifest.artifacts.items():
            if name in JSON_ARTIFACTS or name in {
                "network",
                "combined_route_file",
                "ramp_mapping_input",
                "ramp_inventory_input",
                "route_corridor_sequence_input",
                "od_execution_config",
                "route_execution_config",
                "analysis_execution_config",
                "production_simulation_statistics",
                "technical_report",
            }:
                verify_normalized_artifact(manifest, artifact)
                artifacts[name] = artifact
            elif name.startswith("od_pairs_"):
                verify_normalized_artifact(manifest, artifact)
                artifacts[name] = artifact
        return manifest, artifacts, None
    except (OSError, json.JSONDecodeError, ContractNormalizationError, ValueError) as exc:
        return None, {}, f"Run artifact manifest cannot be verified: {exc}"


def _read_json_artifact(artifact: NormalizedArtifact) -> dict[str, Any]:
    value = json.loads(artifact.path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Artifact {artifact.name!r} must contain a JSON object")
    return value


def _artifact_evidence(artifact: NormalizedArtifact) -> dict[str, Any]:
    return {
        "artifact_id": artifact.artifact_id,
        "name": artifact.name,
        "path": str(artifact.path),
        "sha256": artifact.sha256,
    }


def _lineage_findings(
    gate_id: str,
    artifacts: dict[str, NormalizedArtifact],
) -> tuple[list[str], list[str]]:
    dependencies = dict(REQUIRED_ARTIFACT_INPUTS.get(gate_id, {}))
    if gate_id == "G4" and "ramp_mapping_source" in artifacts:
        dependencies["ramp_mapping_report"] = (
            dependencies["ramp_mapping_report"] + ("ramp_mapping_source",)
        )
    if gate_id == "G11":
        upstream_names = {
            name
            for names in REQUIRED_ARTIFACTS.values()
            for name in names
            if name not in {"report_status", "technical_report"}
        }
        upstream_names.update(
            name for name in artifacts if name.startswith("od_pairs_")
        )
        if "workflow_acceptance_g10" in artifacts:
            upstream_names.add("workflow_acceptance_g10")
        dependencies["technical_report"] = tuple(sorted(upstream_names))
        dependencies["report_status"] = tuple(
            sorted(upstream_names | {"technical_report"})
        )
    if gate_id == "G5":
        pair_dependencies = {
            name: (
                "network",
                "data_summary",
                "ramp_mapping_report",
                "ramp_mapping_input",
                "od_execution_config",
            )
            for name in artifacts
            if name.startswith("od_pairs_")
        }
        dependencies.update(pair_dependencies)
    if gate_id == "G6":
        pair_names = tuple(
            name for name in artifacts if name.startswith("od_pairs_")
        )
        optional_input_names = tuple(
            name
            for name in (
                "route_ramp_attachments_input",
                "route_corridor_sequence_input",
            )
            if name in artifacts
        )
        for output_name in (
            "route_execution_config",
            "route_summary",
            "combined_route_file",
            "route_validation_report",
        ):
            dependencies[output_name] = tuple(
                dict.fromkeys(
                    dependencies.get(output_name, ())
                    + pair_names
                    + optional_input_names
                )
            )

    missing = []
    blockers = []
    for output_name, input_names in dependencies.items():
        output = artifacts.get(output_name)
        if output is None:
            continue
        missing_artifacts = [
            name for name in input_names if name not in artifacts
        ]
        if missing_artifacts:
            missing.append(
                f"Artifact {output_name!r} cannot verify unavailable inputs: "
                + ", ".join(missing_artifacts)
                + "."
            )
        missing_names = [
            name
            for name in input_names
            if name in artifacts
            and artifacts[name].artifact_id not in output.inputs
        ]
        if missing_names:
            blockers.append(
                f"Artifact {output_name!r} does not declare required same-run input IDs: "
                + ", ".join(missing_names)
                + "."
            )
    return missing, blockers


def _read_registered_manifest_paths(
    project_root: Path,
    runs_root: Path,
    run_id: str,
    execution_id: str | None,
) -> list[Path]:
    database = runs_root / "runs.db"
    if not database.is_file():
        return []
    try:
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise ValueError(f"Run registry could not be opened: {exc}") from exc
    try:
        try:
            rows = connection.execute(
                """
                SELECT DISTINCT execution_id, manifest_path
                FROM runs WHERE run_id = ?
                """,
                (run_id,),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such column: execution_id" not in str(exc):
                raise
            rows = [
                ("", row[0])
                for row in connection.execute(
                    "SELECT DISTINCT manifest_path FROM runs WHERE run_id = ?",
                    (run_id,),
                ).fetchall()
            ]
    except sqlite3.Error as exc:
        raise ValueError(f"Run registry manifest paths could not be read: {exc}") from exc
    finally:
        connection.close()

    available_executions = {row[0] or "" for row in rows}
    if execution_id is None and len(available_executions) > 1:
        raise ValueError(
            f"Run ID {run_id!r} maps to multiple executions; select execution_id."
        )
    selected_execution_id = execution_id
    if selected_execution_id is None and available_executions:
        selected_execution_id = next(iter(available_executions))
    if selected_execution_id is not None and available_executions:
        if selected_execution_id not in available_executions:
            raise ValueError(
                f"Execution {selected_execution_id!r} is not registered for run "
                f"{run_id!r}."
            )

    manifest_paths = []
    for row in rows:
        if (row[0] or "") != (selected_execution_id or ""):
            continue
        value = row[1]
        if not isinstance(value, str) or not value.strip():
            continue
        path = Path(value)
        if not path.is_absolute():
            path = project_root / path
        manifest_paths.append(path)
    return manifest_paths


def _indexed_run_root(
    project_root: Path,
    runs_root: Path,
    run_id: str,
    manifest_paths: list[Path],
) -> Path:
    direct_root = run_directory(project_root, runs_root, run_id).resolve()
    resolved_runs_root = runs_root.resolve()
    try:
        resolved_runs_root.relative_to(project_root.resolve())
    except ValueError as exc:
        raise ValueError("outputs.runs resolves outside the project root.") from exc
    indexed_roots = set()
    for manifest_path in manifest_paths:
        try:
            resolved_path = manifest_path.resolve()
            relative_path = resolved_path.relative_to(resolved_runs_root)
        except ValueError as exc:
            raise ValueError(
                "Registered agent manifest resolves outside outputs.runs."
            ) from exc
        if relative_path.parts:
            candidate_root = (
                resolved_runs_root / relative_path.parts[0]
            ).resolve()
            try:
                candidate_root.relative_to(resolved_runs_root)
            except ValueError as exc:
                raise ValueError(
                    "Indexed run directory resolves outside outputs.runs."
                ) from exc
            indexed_roots.add(candidate_root)

    if len(indexed_roots) > 1:
        raise ValueError(
            f"Run ID {run_id!r} maps to multiple physical run directories."
        )
    if indexed_roots:
        indexed_root = next(iter(indexed_roots))
        if not indexed_root.is_dir():
            raise ValueError(f"Indexed run directory is unavailable: {indexed_root}")
        return indexed_root
    if direct_root.is_dir():
        try:
            direct_root.relative_to(resolved_runs_root)
        except ValueError as exc:
            raise ValueError("Run directory resolves outside outputs.runs.") from exc
        return direct_root.resolve()
    return direct_root


def _artifact_manifest_path(
    indexed_run_root: Path,
    manifest_paths: list[Path],
) -> Path:
    direct_manifest = indexed_run_root / ARTIFACTS_FILENAME
    if direct_manifest.is_file():
        resolved_manifest = direct_manifest.resolve(strict=True)
        try:
            resolved_manifest.relative_to(indexed_run_root)
        except ValueError as exc:
            raise ValueError("Run artifact manifest resolves outside its run directory.") from exc
        return resolved_manifest

    nested_manifests = set()
    for manifest_path in manifest_paths:
        try:
            resolved_path = manifest_path.resolve(strict=True)
            resolved_path.relative_to(indexed_run_root)
        except FileNotFoundError:
            continue
        except ValueError as exc:
            raise ValueError(
                "Registered agent manifest resolves outside its run directory."
            ) from exc
        directory = resolved_path.parent
        while True:
            try:
                directory.relative_to(indexed_run_root)
            except ValueError:
                break
            candidate = directory / ARTIFACTS_FILENAME
            if candidate.is_file():
                resolved_candidate = candidate.resolve(strict=True)
                try:
                    resolved_candidate.relative_to(indexed_run_root)
                except ValueError as exc:
                    raise ValueError(
                        "Run artifact manifest resolves outside its run directory."
                    ) from exc
                nested_manifests.add(resolved_candidate)
            if directory == indexed_run_root:
                break
            directory = directory.parent

    if len(nested_manifests) > 1:
        raise ValueError("Run ID maps to multiple artifact manifests.")
    if nested_manifests:
        return next(iter(nested_manifests))
    return direct_manifest


def _acceptance_decision(
    acceptance: dict[str, Any] | None,
    *,
    corridor_id: str | None,
    scope: str,
    subjects: list[NormalizedArtifact],
) -> str:
    if not isinstance(acceptance, dict):
        return "missing"
    acceptance_corridor = acceptance.get("corridor_id", acceptance.get("project_id"))
    if corridor_id and acceptance_corridor != corridor_id:
        return "missing"
    decisions = acceptance.get("decisions")
    if not isinstance(decisions, list):
        return "missing"
    subject_ids = {item.artifact_id for item in subjects if item.artifact_id}
    subject_hashes = {item.sha256.lower() for item in subjects if item.sha256}
    matching_statuses: list[str] = []
    for decision in decisions:
        if not isinstance(decision, dict) or decision.get("scope") != scope:
            continue
        subject = decision.get("subject")
        if not isinstance(subject, dict):
            continue
        subject_id = subject.get("artifact_id")
        matches = (
            (
                isinstance(subject_id, str)
                and subject_id in subject_ids
            )
            or (
                isinstance(subject.get("sha256"), str)
                and subject["sha256"].lower() in subject_hashes
            )
        )
        decision_status = decision.get("status")
        if matches and isinstance(decision_status, str) and decision_status in {
            "accepted",
            "rejected",
        }:
            matching_statuses.append(decision_status)
    if "rejected" in matching_statuses:
        return "rejected"
    if "accepted" in matching_statuses:
        return "accepted"
    return "missing"


def _status_gate(
    gate: dict[str, Any],
    status: Any,
    *,
    artifacts: list[NormalizedArtifact],
    acceptance: dict[str, Any] | None,
    corridor_id: str | None,
    scope: str,
    conditions: list[str] | None = None,
) -> None:
    if not isinstance(status, str):
        gate["missing_evidence"].append("A terminal agent status is missing.")
        return
    if status in {"PASS", "PASS_WITH_REPORTED_LIMITATIONS"}:
        if status == "PASS_WITH_REPORTED_LIMITATIONS":
            conditions = conditions or ["The agent reports limitations."]
        else:
            gate["status"] = "PASS"
            gate["evidence"].extend(_artifact_evidence(item) for item in artifacts)
            return
    elif status in {"FAIL", "BLOCKED"}:
        gate["status"] = "BLOCKED"
        gate["blockers"].append(f"Agent reported {status}.")
        return
    elif status != "CONDITIONAL_PASS":
        gate["missing_evidence"].append(f"Unsupported or non-terminal status: {status}")
        return

    condition_list = conditions or ["The agent reported a conditional result."]
    decision = _acceptance_decision(
        acceptance,
        corridor_id=corridor_id,
        scope=scope,
        subjects=artifacts,
    )
    gate["status"] = "CONDITIONAL_PASS"
    gate["conditions"].extend(condition_list)
    gate["evidence"].extend(_artifact_evidence(item) for item in artifacts)
    if decision == "rejected":
        gate["status"] = "BLOCKED"
        gate["blockers"].append(f"The {scope} acceptance decision is rejected.")
    elif decision != "accepted":
        gate["missing_evidence"].append(
            f"An accepted {scope} decision referencing this evidence is required."
        )


def _direction_report(
    gate: dict[str, Any],
    *,
    summaries: Any,
    directions: list[str],
    measure: str,
    limits: dict[str, Any],
    limit_keys: dict[str, str],
    additional_measures: tuple[tuple[str, dict[str, str]], ...] = (),
    artifact: NormalizedArtifact,
    acceptance: dict[str, Any] | None,
    corridor_id: str | None,
    scope: str,
) -> None:
    if not isinstance(summaries, dict):
        gate["blockers"].append("Directional summary must be an object.")
        gate["status"] = "BLOCKED"
        return
    conditions = []
    for direction in directions:
        summary = summaries.get(direction)
        if not isinstance(summary, dict):
            gate["missing_evidence"].append(
                f"Summary for enabled direction {direction} is missing."
            )
            continue
        summary_status = summary.get("status")
        if summary_status not in {"PASS", "CONDITIONAL_PASS"}:
            gate["blockers"].append(
                f"{direction} summary has no passing terminal status."
            )
            if summary_status not in {"FAIL", "BLOCKED"}:
                continue
        for current_measure, current_limit_keys in (
            (measure, limit_keys),
            *additional_measures,
        ):
            raw_value = summary.get(current_measure)
            if not isinstance(raw_value, (int, float)) or isinstance(raw_value, bool):
                gate["blockers"].append(
                    f"{direction} {current_measure} must be a numeric value."
                )
                continue
            try:
                value = float(raw_value)
            except (OverflowError, TypeError, ValueError):
                gate["blockers"].append(
                    f"{direction} summary has no valid {current_measure}."
                )
                continue
            if not math.isfinite(value) or value < 0:
                gate["blockers"].append(
                    f"{direction} {current_measure} must be finite and non-negative."
                )
                continue
            if value <= 1e-6:
                continue
            if current_measure == "unallocated_origin_demand_veh_h":
                fallback_key = f"{direction}_OD_unallocated_veh_h"
            elif current_measure == "unserved_destination_demand_veh_h":
                fallback_key = f"{direction}_destination_shortfall_veh_h"
            else:
                fallback_key = f"{direction}_route_veh_h"
            key = current_limit_keys.get(direction, fallback_key)
            try:
                raw_limit = limits.get(key, 0) if key else 0
                if isinstance(raw_limit, bool):
                    raise ValueError
                limit = float(raw_limit)
            except (OverflowError, TypeError, ValueError):
                limit = -1.0
            if not math.isfinite(limit) or limit < 0 or value > limit + 1e-6:
                gate["blockers"].append(
                    f"{direction} {current_measure} {value:g} exceeds its configured accepted limit."
                )
            else:
                conditions.append(
                    f"{direction} {current_measure}: {value:g} veh/h."
                )
    if gate["blockers"]:
        gate["status"] = "BLOCKED"
        return
    if gate["missing_evidence"]:
        return
    if conditions:
        _status_gate(
            gate,
            "CONDITIONAL_PASS",
            artifacts=[artifact],
            acceptance=acceptance,
            corridor_id=corridor_id,
            scope=scope,
            conditions=conditions,
        )
    else:
        statuses = {
            summaries[direction].get("status")
            for direction in directions
            if isinstance(summaries.get(direction), dict)
        }
        if "CONDITIONAL_PASS" in statuses:
            _status_gate(
                gate,
                "CONDITIONAL_PASS",
                artifacts=[artifact],
                acceptance=acceptance,
                corridor_id=corridor_id,
                scope=scope,
            )
        elif statuses == {"PASS"}:
            gate["status"] = "PASS"
            gate["evidence"].append(_artifact_evidence(artifact))
        else:
            gate["status"] = "BLOCKED"
            gate["blockers"].append(
                "Directional agent statuses do not all pass."
            )


def _invalid_metrics(
    metrics: Any,
    required: set[str],
) -> list[str]:
    if not isinstance(metrics, dict):
        return sorted(required)
    invalid = []
    for key in required:
        value = metrics.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            invalid.append(key)
            continue
        try:
            numeric = float(value)
        except OverflowError:
            invalid.append(key)
            continue
        if not math.isfinite(numeric) or numeric < 0:
            invalid.append(key)
    return sorted(invalid)


def _scenario_required(config: dict[str, Any]) -> bool:
    scenario = config.get("scenario")
    if not isinstance(scenario, dict):
        return False
    multipliers = scenario.get("multipliers", [])
    return isinstance(multipliers, list) and any(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value > 1
        for value in multipliers
    )


def _registry_findings(
    project_root: Path,
    runs_root: Path,
    indexed_run_root: Path,
    run_id: str,
    corridor_id: str,
    workflow_id: str,
    execution_id: str,
    expected_scenarios: list[dict[str, Any]],
    required_agent_groups: tuple[set[str], ...],
) -> tuple[list[str], list[str]]:
    database = runs_root / "runs.db"
    if not database.is_file():
        return [], [f"Run registry database is missing: {database}"]
    connection = None
    try:
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        agent_rows = connection.execute(
            """
            SELECT agent, status, corridor_id, manifest_json, manifest_path
            FROM runs WHERE run_id = ? AND execution_id = ?
            """,
            (run_id, execution_id),
        ).fetchall()
        scenario_rows = connection.execute(
            """
            SELECT scenario_name, demand_multiplier, duration_seconds, status
            FROM scenarios WHERE run_id = ? AND execution_id = ?
            """,
            (run_id, execution_id),
        ).fetchall()
    except sqlite3.Error as exc:
        return [f"Run registry could not be queried: {exc}"], []
    finally:
        if connection is not None:
            connection.close()

    blockers = []
    missing = []
    registered_agents = {row["agent"] for row in agent_rows}
    if not agent_rows:
        missing.append(f"Run {run_id!r} is not indexed in the run registry.")
    missing_agent_groups = [
        group
        for group in required_agent_groups
        if not group.intersection(registered_agents)
    ]
    if missing_agent_groups:
        missing.append(
            "Run registry is missing required agent manifests: "
            + "; ".join(" or ".join(sorted(group)) for group in missing_agent_groups)
        )
    required_agents = set().union(*required_agent_groups)
    for row in agent_rows:
        agent = row["agent"]
        if agent not in required_agents:
            continue
        if row["status"] in {"FAIL", "BLOCKED"}:
            blockers.append(
                f"Run registry records {agent!r} with status {row['status']}."
            )
        elif row["status"] not in {"PASS", "CONDITIONAL_PASS"}:
            missing.append(
                f"Run registry status for {agent!r} is not terminal."
            )
        if row["corridor_id"] != corridor_id:
            blockers.append(
                f"Run registry corridor_id for {agent!r} does not match the selected corridor."
            )
        try:
            agent_manifest = json.loads(row["manifest_json"])
        except (TypeError, json.JSONDecodeError):
            missing.append(
                f"Run registry manifest for {agent!r} is missing or invalid."
            )
            continue
        if not isinstance(row["manifest_path"], str) or not row["manifest_path"].strip():
            missing.append(
                f"Run registry path for {agent!r} is missing."
            )
            continue
        agent_manifest_path = Path(row["manifest_path"])
        if not agent_manifest_path.is_absolute():
            agent_manifest_path = project_root / agent_manifest_path
        try:
            resolved_manifest_path = agent_manifest_path.resolve(strict=True)
        except FileNotFoundError:
            missing.append(
                f"Indexed agent manifest file for {agent!r} is missing."
            )
            continue
        except (OSError, RuntimeError) as exc:
            blockers.append(
                f"Indexed agent manifest file for {agent!r} cannot be resolved: {exc}."
            )
            continue
        try:
            resolved_manifest_path.relative_to(indexed_run_root)
        except ValueError:
            blockers.append(
                f"Indexed agent manifest file for {agent!r} is outside the selected run."
            )
            continue
        try:
            stored_manifest = json.loads(
                resolved_manifest_path.read_text(encoding="utf-8")
            )
        except OSError as exc:
            missing.append(
                f"Indexed agent manifest file for {agent!r} cannot be read: {exc}."
            )
            continue
        except json.JSONDecodeError as exc:
            blockers.append(
                f"Indexed agent manifest file for {agent!r} cannot be verified: {exc}."
            )
            continue
        if stored_manifest != agent_manifest:
            blockers.append(
                f"Indexed agent manifest file for {agent!r} differs from the registry record."
            )
            continue
        if not isinstance(agent_manifest, dict):
            missing.append(
                f"Run registry manifest for {agent!r} must be an object."
            )
            continue
        if (
            agent_manifest.get("agent") != agent
            or agent_manifest.get("status") != row["status"]
        ):
            blockers.append(
                f"Run registry row for {agent!r} does not match its stored manifest."
            )
        identity = {
            "run_id": run_id,
            "corridor_id": corridor_id,
            "workflow_id": workflow_id,
            "execution_id": execution_id,
        }
        mismatched = [
            key for key, expected in identity.items()
            if agent_manifest.get(key) != expected
        ]
        if mismatched:
            blockers.append(
                f"Run registry manifest for {agent!r} has mismatched identity: "
                + ", ".join(mismatched)
                + "."
            )
    expected_by_name = {
        item["scenario"]: item
        for item in expected_scenarios
        if isinstance(item.get("scenario"), str)
    }
    valid_registered_names = [
        row["scenario_name"]
        for row in scenario_rows
        if isinstance(row["scenario_name"], str) and row["scenario_name"].strip()
    ]
    if len(valid_registered_names) != len(scenario_rows):
        blockers.append("Run registry contains a scenario with an invalid name.")
    registered_by_name = {
        row["scenario_name"]: row
        for row in scenario_rows
        if isinstance(row["scenario_name"], str) and row["scenario_name"].strip()
    }
    if len(registered_by_name) != len(valid_registered_names):
        blockers.append("Run registry contains duplicate scenario records.")
    missing_scenarios = sorted(set(expected_by_name) - set(registered_by_name))
    if missing_scenarios:
        missing.append(
            "Run registry is missing scenario records: "
            + ", ".join(missing_scenarios)
        )
    unexpected_scenarios = sorted(set(registered_by_name) - set(expected_by_name))
    if unexpected_scenarios:
        blockers.append(
            "Run registry contains unconfigured scenarios: "
            + ", ".join(unexpected_scenarios)
        )
    for name in set(expected_by_name) & set(registered_by_name):
        expected = expected_by_name[name]
        registered = registered_by_name[name]
        if (
            registered["demand_multiplier"] != expected.get("demand_multiplier")
            or registered["duration_seconds"] != expected.get("duration_seconds")
            or registered["status"] != expected.get("status")
        ):
            blockers.append(
                f"Run registry scenario {name!r} does not match the comparison artifact."
            )
    for row in scenario_rows:
        if row["status"] in {"FAIL", "BLOCKED"}:
            blockers.append(
                f"Run registry contains a scenario with status {row['status']}."
            )
    return blockers, missing


def evaluate_full_pipeline_readiness(
    config: Any,
    *,
    project_root: str | Path,
    target: ReadinessTarget = "smoke",
    run_id: str | None = None,
    execution_id: str | None = None,
) -> dict[str, Any]:
    """Evaluate the next pipeline target using only validated run evidence."""
    root = Path(project_root).expanduser().resolve()
    if target not in TARGET_GATE_INDEX:
        raise ValueError(f"Unsupported readiness target: {target!r}")
    if execution_id is not None and run_id is None:
        raise ValueError("execution_id requires a selected run_id.")

    project = config.get("project", {}) if isinstance(config, dict) else {}
    corridor_id = project.get("id") if isinstance(project, dict) else None
    setup_report = assess_corridor_readiness(
        config,
        project_root=root,
        required_path_inputs=PROJECT_SETUP_REQUIRED_PATH_INPUTS,
        required_agent_scripts=AGENT_SCRIPT_KEYS,
    )
    gate0 = _gate(0)
    gate0["evidence"].append(
        {"name": "corridor_configuration", "path": "in-memory configuration"}
    )
    gate0["blockers"].extend(_finding_message(setup_report))
    if setup_report["status"] == "READY":
        sumo = _sumo_executable(config, root) if isinstance(config, dict) else None
        if sumo is None or not sumo.is_file():
            gate0["blockers"].append(
                "SUMO executable is not configured or cannot be resolved to a file."
            )
        if isinstance(config, dict):
            gate0["blockers"].extend(_output_root_findings(config, root))
    gate0["conditions"].extend(
        warning["message"] for warning in setup_report.get("warnings", [])
    )
    gate0["status"] = "BLOCKED" if gate0["blockers"] else "PASS"

    gates = [gate0] + [_gate(index) for index in range(1, len(GATE_STAGES))]
    manifest: NormalizedArtifactManifest | None = None
    artifacts: dict[str, NormalizedArtifact] = {}
    artifact_data: dict[str, dict[str, Any]] = {}
    run_error = None
    if run_id is not None:
        try:
            if not isinstance(config, dict):
                raise ValueError("Corridor configuration must be a mapping.")
            manifest, artifacts, run_error = _read_manifest(
                project_root=root,
                config=config,
                run_id=run_id,
                execution_id=execution_id,
            )
        except ValueError as exc:
            run_error = str(exc)
    if run_error and (
        run_error.startswith("Run artifact manifest is missing:")
        or "select execution_id" in run_error
        or "is not registered for run" in run_error
    ):
        gates[0]["missing_evidence"].append(run_error)
        gates[0]["status"] = "NOT_RUN" if gates[0]["status"] == "PASS" else gates[0]["status"]
        for gate in gates[1:]:
            gate["missing_evidence"].append(
                "A valid run artifact manifest is required."
            )
    elif run_error:
        gates[0]["blockers"].append(run_error)
        gates[0]["status"] = "BLOCKED"
    elif run_id is not None and manifest is None:
        gates[0]["missing_evidence"].append(
            "A valid v2 run artifact manifest is required for run evidence."
        )
        gates[0]["status"] = "NOT_RUN" if gates[0]["status"] == "PASS" else gates[0]["status"]
        for gate in gates[1:]:
            gate["missing_evidence"].append(
                "A valid run artifact manifest is required."
            )
    elif run_id is None:
        for gate in gates[1:]:
            gate["missing_evidence"].append(
                "Select a run with registered schema-v2 artifacts."
            )
    elif manifest is not None and manifest.source_schema_version != 2:
        gates[0]["missing_evidence"].append(
            "Legacy artifact manifests do not prove workflow_id, execution_id, "
            "corridor_id, artifact IDs, and checksums."
        )
        gates[0]["status"] = "NOT_RUN" if gates[0]["status"] == "PASS" else gates[0]["status"]
        for gate in gates[1:]:
            gate["missing_evidence"].append(
                "A schema-v2 manifest is required to establish execution and artifact identity."
            )
    elif manifest is not None:
        if manifest.workflow_id != WORKFLOW_ID:
            gates[0]["blockers"].append(
                f"Run workflow_id must be {WORKFLOW_ID!r}."
            )
        if manifest.corridor_id != corridor_id:
            gates[0]["blockers"].append(
                "Run corridor_id does not match the selected configuration."
            )
        if gates[0]["blockers"]:
            gates[0]["status"] = "BLOCKED"
        for name, artifact in artifacts.items():
            if name in JSON_ARTIFACTS:
                try:
                    artifact_data[name] = _read_json_artifact(artifact)
                except (OSError, json.JSONDecodeError, ValueError) as exc:
                    run_error = f"Artifact {name!r} cannot be read: {exc}"
                    break
        if run_error:
            gates[0]["blockers"].append(run_error)
            gates[0]["status"] = "BLOCKED"

    if manifest is not None and manifest.source_schema_version == 2 and not run_error:
        acceptance_decisions = []
        for acceptance_name in (
            "baseline_acceptance",
            "ramp_mapping_acceptance",
            "workflow_baseline_acceptance_g5",
            "workflow_baseline_acceptance_g6",
            "workflow_baseline_acceptance_g8",
            "workflow_acceptance_g10",
        ):
            acceptance_artifact = artifact_data.get(acceptance_name)
            if (
                isinstance(acceptance_artifact, dict)
                and acceptance_artifact.get(
                    "corridor_id",
                    acceptance_artifact.get("project_id"),
                )
                == corridor_id
                and isinstance(acceptance_artifact.get("decisions"), list)
            ):
                acceptance_decisions.extend(
                    acceptance_artifact["decisions"]
                )
        acceptance = {
            "corridor_id": corridor_id,
            "decisions": acceptance_decisions,
        }
        directions = enabled_directions(config) if isinstance(config, dict) else []
        accepted = (
            config.get("accepted_shortfalls", {})
            if isinstance(config, dict)
            else {}
        )
        if not isinstance(accepted, dict):
            accepted = {}

        for index in range(1, len(GATE_STAGES)):
            gate = gates[index]
            required_names = list(REQUIRED_ARTIFACTS[gate["id"]])
            if gate["id"] == "G5":
                required_names.extend(
                    f"od_pairs_{direction.lower()}"
                    for direction in directions
                )
            elif gate["id"] == "G6":
                required_names.extend(
                    f"od_pairs_{direction.lower()}"
                    for direction in directions
                )
            missing = [
                name
                for name in required_names
                if name not in artifacts
            ]
            if missing:
                gate["missing_evidence"].extend(
                    f"Registered artifact {name!r} is missing." for name in missing
                )
                if gate["id"] == "G4":
                    ramp_report = artifact_data.get("ramp_mapping_report")
                    if isinstance(ramp_report, dict):
                        report_blockers = ramp_report.get("blockers")
                        if ramp_report.get("status") == "FAIL" or (
                            isinstance(report_blockers, list)
                            and report_blockers
                        ):
                            gate["status"] = "BLOCKED"
                            gate["blockers"].extend(
                                item
                                for item in (
                                    report_blockers
                                    if isinstance(report_blockers, list)
                                    else []
                                )
                                if isinstance(item, str)
                            )
                            if not gate["blockers"]:
                                gate["blockers"].append(
                                    "Ramp mapping audit reported a hard failure."
                                )
                        elif ramp_report.get("manual_review_status") == "INVALID":
                            gate["status"] = "BLOCKED"
                            errors = ramp_report.get("manual_review_errors", [])
                            gate["blockers"].extend(
                                item
                                for item in (
                                    errors if isinstance(errors, list) else []
                                )
                                if isinstance(item, str)
                            )
                            if not gate["blockers"]:
                                gate["blockers"].append(
                                    "Manual ramp mapping review is invalid."
                                )
                continue
            lineage_missing, lineage_blockers = _lineage_findings(
                gate["id"],
                artifacts,
            )
            gate["missing_evidence"].extend(lineage_missing)
            gate["blockers"].extend(lineage_blockers)
            if lineage_blockers:
                gate["status"] = "BLOCKED"
                continue
            if lineage_missing:
                continue
            report_name = {
                "G1": "corridor_definition_report",
                "G2": "data_summary",
                "G3": "network_summary",
                "G4": "ramp_mapping_report",
                "G5": "od_summary",
                "G6": "route_summary",
                "G7": "smoke_simulation_report",
                "G8": "validation_report",
                "G9": "production_simulation_report",
                "G10": "traffic_analysis_summary",
                "G11": "report_status",
            }.get(gate["id"])
            report = artifact_data.get(report_name, {}) if report_name else {}
            related_artifacts = [
                artifacts[name] for name in required_names
            ]
            status_scope = {
                "G1": "workflow_baseline",
                "G2": "workflow_baseline",
                "G3": "network_baseline",
                "G4": "workflow_baseline",
                "G5": "workflow_baseline",
                "G6": "workflow_baseline",
                "G7": "simulation_baseline",
                "G8": "workflow_baseline",
                "G9": "simulation_baseline",
                "G10": "scenario_result",
                "G11": "workflow_baseline",
            }[gate["id"]]

            if gate["id"] in {"G1", "G2", "G4"}:
                status = report.get("status")
                if gate["id"] == "G1" and (
                    report.get("corridor_id") != corridor_id
                    or report.get("enabled_directions") != directions
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Corridor report identity or enabled directions do not match the configuration."
                    )
                    continue
                if gate["id"] == "G2":
                    reported_directions = report.get("directions")
                    if not isinstance(reported_directions, dict) or any(
                        direction not in reported_directions
                        for direction in directions
                    ):
                        gate["status"] = "BLOCKED"
                        gate["blockers"].append(
                            "Data summary does not cover every enabled direction."
                        )
                        continue
                    if any(
                        not isinstance(reported_directions[direction], dict)
                        or reported_directions[direction].get("status")
                        not in {"PASS", "CONDITIONAL_PASS"}
                        for direction in directions
                    ):
                        gate["status"] = "BLOCKED"
                        gate["blockers"].append(
                            "Data summary has a non-passing enabled direction."
                        )
                        continue
                    direction_statuses = {
                        item.get("status")
                        for item in reported_directions.values()
                        if isinstance(item, dict)
                    }
                    if "FAIL" in direction_statuses or "BLOCKED" in direction_statuses:
                        gate["status"] = "BLOCKED"
                        gate["blockers"].append(
                            "Data summary contains a failed or blocked direction."
                        )
                        continue
                    if "CONDITIONAL_PASS" in direction_statuses:
                        status = "CONDITIONAL_PASS"
                if gate["id"] == "G4":
                    report_artifact = artifacts["ramp_mapping_report"]
                    reconciliation = artifact_data.get(
                        "ramp_mapping_reconciliation"
                    )
                    review = artifact_data.get("ramp_mapping_review")
                    review_acceptance = artifact_data.get(
                        "ramp_mapping_acceptance"
                    )
                    input_hashes = report.get("input_sha256")
                    expected_input_hashes = {
                        "network": artifacts["network"].sha256,
                        "ramp_mapping": artifacts["ramp_mapping_input"].sha256,
                        "ramp_inventory": artifacts["ramp_inventory_input"].sha256,
                    }
                    mapping_source = artifacts.get("ramp_mapping_source")
                    if mapping_source is not None:
                        expected_input_hashes["ramp_mapping_source"] = (
                            mapping_source.sha256
                        )
                    expected_findings = {
                        key: report.get(key)
                        for key in (
                            "missing_sumo_edges",
                            "unmapped_movements",
                            "inventory_movements_missing_mapping",
                            "mapping_movements_not_in_inventory",
                            "invalid_inventory_rows",
                            "invalid_mapping_rows",
                            "duplicate_inventory_movements",
                            "duplicate_mapping_movements",
                        )
                    }
                    finding_signature = hashlib.sha256(
                        json.dumps(
                            expected_findings,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest()
                    g4_blockers = []
                    if (
                        report.get("corridor_id") != corridor_id
                        or report.get("network_artifact_id")
                        != artifacts["network"].artifact_id
                    ):
                        g4_blockers.append(
                            "Ramp mapping report identity does not match this corridor and network."
                        )
                    if input_hashes != expected_input_hashes:
                        g4_blockers.append(
                            "Ramp mapping report input checksums do not match registered evidence."
                        )
                    if (
                        not isinstance(report.get("missing_sumo_edges"), list)
                        or report.get("missing_sumo_edges")
                    ):
                        g4_blockers.append(
                            "Ramp mapping references missing SUMO edges."
                        )
                    if (
                        type(report.get("unmapped_movements")) is not int
                        or report["unmapped_movements"] < 0
                    ):
                        g4_blockers.append(
                            "Ramp mapping report has an invalid unmapped movement count."
                        )
                    if report.get("finding_signature") != finding_signature:
                        g4_blockers.append(
                            "Ramp mapping finding signature does not match its findings."
                        )
                    if report.get("blockers") != []:
                        g4_blockers.append(
                            "Ramp mapping report contains hard blockers."
                        )
                    conditions = report.get("conditions")
                    if not isinstance(conditions, list) or not all(
                        isinstance(condition, str) and condition
                        for condition in conditions
                    ):
                        g4_blockers.append(
                            "Ramp mapping report conditions are invalid."
                        )
                    if not isinstance(status, str) or status not in {
                        "PASS",
                        "CONDITIONAL_PASS",
                    }:
                        g4_blockers.append(
                            f"Ramp mapping audit reported {status!r}."
                        )
                    if status == "PASS" and conditions:
                        g4_blockers.append(
                            "A passing ramp mapping report cannot contain unresolved conditions."
                        )
                    if status == "CONDITIONAL_PASS" and not conditions:
                        g4_blockers.append(
                            "Conditional ramp mapping status requires documented conditions."
                        )
                    if report.get("manual_review_status") not in {
                        "VALID",
                        "MISSING",
                    } or report.get("manual_review_errors") != []:
                        g4_blockers.append(
                            "Ramp mapping report records an invalid manual review state."
                        )
                    if (
                        not isinstance(reconciliation, dict)
                        or type(reconciliation.get("schema_version")) is not int
                        or reconciliation.get("schema_version") != 1
                        or reconciliation.get("corridor_id") != corridor_id
                        or reconciliation.get("status")
                        != (
                            "RECONCILED_WITH_CONDITIONS"
                            if conditions
                            else "NO_UNRESOLVED_FINDINGS"
                        )
                        or reconciliation.get("report_artifact_id")
                        != report_artifact.artifact_id
                        or reconciliation.get("report_sha256")
                        != report_artifact.sha256
                        or reconciliation.get("finding_signature")
                        != finding_signature
                        or reconciliation.get("input_sha256") != input_hashes
                        or reconciliation.get("findings") != expected_findings
                        or reconciliation.get("conditions") != conditions
                        or reconciliation.get("hard_blockers") != []
                    ):
                        g4_blockers.append(
                            "Ramp mapping reconciliation does not match the report and registered inputs."
                        )
                    expected_review_decisions = (
                        {"accept_conditional_pass", "reject"}
                        if status == "CONDITIONAL_PASS"
                        else {"accept", "reject"}
                    )
                    review_decision = (
                        review.get("decision")
                        if isinstance(review, dict)
                        else None
                    )
                    if (
                        not isinstance(review, dict)
                        or type(review.get("schema_version")) is not int
                        or review.get("schema_version") != 1
                        or review.get("corridor_id") != corridor_id
                        or review.get("review_scope") != "G4_ramp_mapping"
                        or review.get("reviewed_input_sha256") != input_hashes
                        or review.get("finding_signature") != finding_signature
                        or review.get("conditions") != conditions
                        or not isinstance(review_decision, str)
                        or review_decision not in expected_review_decisions
                        or not isinstance(review.get("reviewer"), str)
                        or not review["reviewer"].strip()
                        or not isinstance(review.get("reviewed_at"), str)
                        or not review["reviewed_at"].strip()
                        or not isinstance(review.get("review_notes"), str)
                        or not review["review_notes"].strip()
                    ):
                        g4_blockers.append(
                            "Manual ramp mapping review is missing, stale, or invalid."
                        )
                    acceptance_decision = _acceptance_decision(
                        acceptance,
                        corridor_id=corridor_id,
                        scope="workflow_baseline",
                        subjects=[report_artifact],
                    )
                    review_attestation = (
                        review if isinstance(review, dict) else {}
                    )
                    matching_acceptance = (
                        isinstance(review_acceptance, dict)
                        and review_acceptance.get("corridor_id") == corridor_id
                        and isinstance(review_acceptance.get("decisions"), list)
                        and any(
                            isinstance(decision, dict)
                            and decision.get("scope") == "workflow_baseline"
                            and isinstance(decision.get("status"), str)
                            and decision["status"] in {"accepted", "rejected"}
                            and isinstance(decision.get("subject"), dict)
                            and decision["subject"].get("artifact_id")
                            == report_artifact.artifact_id
                            and decision["subject"].get("sha256")
                            == report_artifact.sha256
                            and decision.get("review_artifact_id")
                            == artifacts["ramp_mapping_review"].artifact_id
                            and decision.get("finding_signature")
                            == finding_signature
                            and decision.get("conditions") == conditions
                            and decision.get("accepted_by")
                            == review_attestation.get("reviewer")
                            and decision.get("accepted_at")
                            == review_attestation.get("reviewed_at")
                            and decision.get("review_notes")
                            == review_attestation.get("review_notes")
                            for decision in review_acceptance["decisions"]
                        )
                    )
                    if not matching_acceptance:
                        gate["missing_evidence"].append(
                            "Recorded G4 acceptance must reference this report, its exact hash, and the manual review."
                        )
                    if g4_blockers:
                        gate["status"] = "BLOCKED"
                        gate["blockers"].extend(g4_blockers)
                        continue
                    if acceptance_decision == "rejected":
                        gate["status"] = "BLOCKED"
                        gate["blockers"].append(
                            "The workflow-baseline G4 acceptance decision is rejected."
                        )
                        continue
                    if acceptance_decision != "accepted":
                        gate["missing_evidence"].append(
                            "An accepted workflow-baseline decision referencing G4 evidence is required."
                        )
                        continue
                    if status == "CONDITIONAL_PASS":
                        _status_gate(
                            gate,
                            status,
                            artifacts=related_artifacts,
                            acceptance=acceptance,
                            corridor_id=corridor_id,
                            scope=status_scope,
                            conditions=conditions,
                        )
                    else:
                        gate["status"] = "PASS"
                        gate["evidence"].extend(
                            _artifact_evidence(item)
                            for item in related_artifacts
                        )
                    continue
                if status == "PASS":
                    gate["status"] = "PASS"
                    gate["evidence"].extend(
                        _artifact_evidence(item) for item in related_artifacts
                    )
                else:
                    _status_gate(
                        gate,
                        status,
                        artifacts=related_artifacts,
                        acceptance=acceptance,
                        corridor_id=corridor_id,
                        scope=status_scope,
                    )
            elif gate["id"] == "G3":
                network_id = artifacts["network"].artifact_id
                if (
                    report.get("status") != "PASS"
                    or report.get("network_artifact_id") != network_id
                ):
                    gate["blockers"].append(
                        "Network report must pass and identify the registered network artifact."
                    )
                    gate["status"] = "BLOCKED"
                else:
                    decision = _acceptance_decision(
                        acceptance,
                        corridor_id=corridor_id,
                        scope="network_baseline",
                        subjects=[artifacts["network"]],
                    )
                    gate["evidence"].extend(
                        _artifact_evidence(item) for item in related_artifacts
                    )
                    if decision == "accepted":
                        gate["status"] = "PASS"
                    elif decision == "rejected":
                        gate["status"] = "BLOCKED"
                        gate["blockers"].append(
                            "Network baseline acceptance is rejected."
                        )
                    else:
                        gate["status"] = "CONDITIONAL_PASS"
                        gate["conditions"].append(
                            "Network evidence is valid but has no matching accepted network_baseline decision."
                        )
                        gate["missing_evidence"].append(
                            "A network_baseline acceptance decision referencing the network artifact is required."
                        )
            elif gate["id"] == "G5":
                _direction_report(
                    gate,
                    summaries=report,
                    directions=directions,
                    measure="unallocated_origin_demand_veh_h",
                    limits=accepted,
                    limit_keys=OD_LIMIT_KEYS,
                    additional_measures=(
                        (
                            "unserved_destination_demand_veh_h",
                            OD_DESTINATION_LIMIT_KEYS,
                        ),
                    ),
                    artifact=artifacts["od_summary"],
                    acceptance=acceptance,
                    corridor_id=corridor_id,
                    scope="workflow_baseline",
                )
                gate["evidence"].extend(
                    _artifact_evidence(item)
                    for item in related_artifacts
                    if item.name != "od_summary"
                )
            elif gate["id"] == "G6":
                route_direction_constraints = artifact_data.get(
                    "route_direction_constraints"
                )
                route_direction_constraint_errors = []
                if (
                    not isinstance(route_direction_constraints, dict)
                    or type(route_direction_constraints.get("schema_version"))
                    is not int
                    or route_direction_constraints.get("schema_version") != 1
                    or route_direction_constraints.get("artifact_id")
                    != artifacts["route_direction_constraints"].artifact_id
                    or route_direction_constraints.get("corridor_id")
                    != corridor_id
                    or route_direction_constraints.get("network_artifact_id")
                    != artifacts["network"].artifact_id
                    or route_direction_constraints.get("ramp_mapping_artifact_id")
                    != artifacts["ramp_mapping_input"].artifact_id
                    or route_direction_constraints.get(
                        "corridor_sequence_artifact_id"
                    )
                    != artifacts["route_corridor_sequence_input"].artifact_id
                    or route_direction_constraints.get("enabled_directions")
                    != directions
                ):
                    route_direction_constraint_errors.append(
                        "Directional route constraints do not match this execution's "
                        "corridor, network, mapping, or enabled directions."
                    )
                constraint_directions = (
                    route_direction_constraints.get("directions")
                    if isinstance(route_direction_constraints, dict)
                    else None
                )
                if not isinstance(constraint_directions, dict) or set(
                    constraint_directions
                ) != set(directions):
                    route_direction_constraint_errors.append(
                        "Directional route constraints must cover every enabled direction."
                    )
                else:
                    mainline_sets = {}
                    for direction in directions:
                        direction_constraints = constraint_directions[direction]
                        if not isinstance(direction_constraints, dict):
                            route_direction_constraint_errors.append(
                                f"{direction} directional route constraints must be an object."
                            )
                            continue
                        allowed_edges = direction_constraints.get("allowed_edges")
                        mainline_edges = direction_constraints.get("mainline_edges")
                        for label, edge_ids in (
                            ("allowed_edges", allowed_edges),
                            ("mainline_edges", mainline_edges),
                        ):
                            if (
                                not isinstance(edge_ids, list)
                                or not edge_ids
                                or any(
                                    not isinstance(edge_id, str)
                                    or not edge_id.strip()
                                    for edge_id in edge_ids
                                )
                                or len(edge_ids) != len(set(edge_ids))
                            ):
                                route_direction_constraint_errors.append(
                                    f"{direction} {label} must contain unique non-empty edge IDs."
                                )
                        if (
                            isinstance(allowed_edges, list)
                            and isinstance(mainline_edges, list)
                            and all(
                                isinstance(edge_id, str)
                                for edge_id in allowed_edges + mainline_edges
                            )
                        ):
                            if not set(mainline_edges).issubset(allowed_edges):
                                route_direction_constraint_errors.append(
                                    f"{direction} mainline edges must be in allowed_edges."
                                )
                            mainline_sets[direction] = set(mainline_edges)
                    for index, direction in enumerate(directions):
                        for other_direction in directions[index + 1 :]:
                            if (
                                direction in mainline_sets
                                and other_direction in mainline_sets
                                and mainline_sets[direction]
                                & mainline_sets[other_direction]
                            ):
                                route_direction_constraint_errors.append(
                                    "Directional route constraints share mainline "
                                    f"edges between {direction} and {other_direction}."
                                )
                if route_direction_constraint_errors:
                    gate["status"] = "BLOCKED"
                    gate["blockers"].extend(
                        route_direction_constraint_errors
                    )
                    continue

                route_validation = artifact_data.get("route_validation_report", {})
                constraints = route_validation.get("constraints_verified")
                if not isinstance(constraints, dict):
                    gate["missing_evidence"].append(
                        "Route validation must provide constraints_verified."
                    )
                    continue
                required_constraints = {
                    "local_road_routes",
                    "opposite_direction_contamination",
                    "invalid_routes",
                    "interchange_bypass_routes",
                }
                if not required_constraints.issubset(constraints):
                    gate["missing_evidence"].append(
                        "Route validation is missing one or more required route-constraint counts."
                    )
                    continue
                unsafe_constraints = {
                    key: constraints[key]
                    for key in required_constraints
                    if not isinstance(constraints[key], (int, float))
                    or isinstance(constraints[key], bool)
                    or constraints[key] != 0
                }
                if route_validation.get("status") not in {
                    "PASS",
                    "CONDITIONAL_PASS",
                }:
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Route validation did not pass."
                    )
                    continue
                route_validation_conditional = (
                    route_validation.get("status") == "CONDITIONAL_PASS"
                )
                if (
                    route_validation.get("network_artifact_id")
                    != artifacts["network"].artifact_id
                    or route_validation.get("od_artifact_id")
                    != artifacts["od_summary"].artifact_id
                    or route_validation.get(
                        "route_direction_constraints_artifact_id"
                    )
                    != artifacts["route_direction_constraints"].artifact_id
                    or route_validation.get("route_artifact_id")
                    != artifacts["combined_route_file"].artifact_id
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Route validation does not reference this run's network, OD, and route artifacts."
                    )
                    continue
                route_summaries = artifact_data.get("route_summary")
                if not isinstance(route_summaries, dict) or any(
                    not isinstance(route_summaries.get(direction), dict)
                    or route_summaries[direction].get(
                        "directional_route_constraints_artifact_id"
                    )
                    != artifacts["route_direction_constraints"].artifact_id
                    for direction in directions
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Route summaries do not reference the directional "
                        "constraints used for generation."
                    )
                    continue
                if unsafe_constraints or route_validation.get("status") == "FAIL":
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        f"Route constraints failed: {unsafe_constraints or 'validation status FAIL'}."
                    )
                    continue
                if route_validation_conditional:
                    _status_gate(
                        gate,
                        "CONDITIONAL_PASS",
                        artifacts=[artifacts["route_validation_report"]],
                        acceptance=acceptance,
                        corridor_id=corridor_id,
                        scope="workflow_baseline",
                        conditions=["Route validation reports a conditional result."],
                    )
                    if gate["missing_evidence"] or gate["blockers"]:
                        continue
                _direction_report(
                    gate,
                    summaries=report,
                    directions=directions,
                    measure="demand_difference_veh_h",
                    limits=accepted,
                    limit_keys=ROUTE_LIMIT_KEYS,
                    artifact=artifacts["route_summary"],
                    acceptance=acceptance,
                    corridor_id=corridor_id,
                    scope="workflow_baseline",
                )
                if (
                    route_validation_conditional
                    and gate["status"] != "BLOCKED"
                    and not gate["missing_evidence"]
                ):
                    gate["status"] = "CONDITIONAL_PASS"
                    gate["evidence"].append(
                        _artifact_evidence(artifacts["route_validation_report"])
                    )
            elif gate["id"] == "G7":
                smoke = report
                metrics = smoke.get("metrics")
                required_metrics = {
                    "loaded",
                    "inserted",
                    "completed_trips",
                    "collisions",
                    "teleports",
                }
                if (
                    smoke.get("status") != "PASS"
                    or smoke.get("duration_s")
                    != (config.get("simulation", {}).get("smoke_duration") if isinstance(config.get("simulation"), dict) else None)
                    or _invalid_metrics(metrics, required_metrics)
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Smoke report status, duration, or required metrics do not satisfy the configured run."
                    )
                elif (
                    smoke.get("network_artifact_id") != artifacts["network"].artifact_id
                    or smoke.get("route_artifact_id")
                    != artifacts["combined_route_file"].artifact_id
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Smoke report does not reference the registered network and route artifacts."
                    )
                else:
                    safety = [
                        key
                        for key in ("collisions", "teleports")
                        if not isinstance(metrics.get(key), (int, float))
                        or isinstance(metrics.get(key), bool)
                        or metrics[key] != 0
                    ]
                    if safety:
                        _status_gate(
                            gate,
                            "CONDITIONAL_PASS",
                            artifacts=[artifacts["smoke_simulation_report"]],
                            acceptance=acceptance,
                            corridor_id=corridor_id,
                            scope="simulation_baseline",
                            conditions=[
                                f"Smoke metrics require explicit acceptance: {', '.join(safety)}."
                            ],
                        )
                    else:
                        gate["status"] = "PASS"
                        gate["evidence"].append(
                            _artifact_evidence(artifacts["smoke_simulation_report"])
                        )
            elif gate["id"] == "G8":
                validation = report
                if (
                    validation.get("status")
                    not in {"PASS", "CONDITIONAL_PASS"}
                    or validation.get("network_artifact_id")
                    != artifacts["network"].artifact_id
                    or validation.get("od_artifact_id")
                    != artifacts["od_summary"].artifact_id
                    or validation.get("route_artifact_id")
                    != artifacts["combined_route_file"].artifact_id
                    or validation.get("smoke_artifact_id")
                    != artifacts["smoke_simulation_report"].artifact_id
                    or validation.get("network_loaded") is not True
                    or not isinstance(validation.get("smoke_validation"), dict)
                    or validation["smoke_validation"].get("status")
                    not in {"PASS", "CONDITIONAL_PASS"}
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Validation must confirm the network loaded and smoke checks passed."
                    )
                else:
                    validation_status = validation.get("status")
                    if (
                        validation["smoke_validation"].get("status")
                        == "CONDITIONAL_PASS"
                    ):
                        validation_status = "CONDITIONAL_PASS"
                    _status_gate(
                        gate,
                        validation_status,
                        artifacts=[artifacts["validation_report"]],
                        acceptance=acceptance,
                        corridor_id=corridor_id,
                        scope="workflow_baseline",
                        conditions=["Validation reports accepted shortfalls."]
                        if validation_status == "CONDITIONAL_PASS"
                        else None,
                    )
            elif gate["id"] == "G9":
                production = report
                metrics = production.get("metrics")
                duration = (
                    config.get("simulation", {}).get("production_duration")
                    if isinstance(config.get("simulation"), dict)
                    else None
                )
                if (
                    production.get("status") != "PASS"
                    or production.get("duration_s") != duration
                    or _invalid_metrics(
                        metrics,
                        {"loaded", "inserted", "completed_trips", "collisions", "teleports"},
                    )
                    or production.get("network_artifact_id")
                    != artifacts["network"].artifact_id
                    or production.get("route_artifact_id")
                    != artifacts["combined_route_file"].artifact_id
                    or production.get("validation_artifact_id")
                    != artifacts["validation_report"].artifact_id
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Production report does not match the configured duration and validated run artifacts."
                    )
                else:
                    safety = [
                        key
                        for key in ("collisions", "teleports")
                        if not isinstance(metrics.get(key), (int, float))
                        or isinstance(metrics.get(key), bool)
                        or metrics[key] != 0
                    ]
                    if safety:
                        _status_gate(
                            gate,
                            "CONDITIONAL_PASS",
                            artifacts=[artifacts["production_simulation_report"]],
                            acceptance=acceptance,
                            corridor_id=corridor_id,
                            scope="simulation_baseline",
                            conditions=[
                                f"Production metrics require explicit acceptance: {', '.join(safety)}."
                            ],
                        )
                    else:
                        gate["status"] = "PASS"
                        gate["evidence"].append(
                            _artifact_evidence(artifacts["production_simulation_report"])
                        )
            elif gate["id"] == "G10":
                traffic = report
                production_duration = (
                    config.get("simulation", {}).get("production_duration")
                    if isinstance(config.get("simulation"), dict)
                    else None
                )
                if (
                    traffic.get("status") not in {"PASS", "PASS_WITH_REPORTED_LIMITATIONS"}
                    or traffic.get("simulation_end_s") != production_duration
                    or traffic.get("production_artifact_id")
                    != artifacts["production_simulation_report"].artifact_id
                    or traffic.get("validation_artifact_id")
                    != artifacts["validation_report"].artifact_id
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Traffic analysis status or duration does not match production."
                    )
                    continue
                limitations = traffic.get("limitations", [])
                if not isinstance(limitations, list) or any(
                    not isinstance(item, str) for item in limitations
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Traffic-analysis limitations must be a list of strings."
                    )
                    continue
                _status_gate(
                    gate,
                    traffic.get("status"),
                    artifacts=[artifacts["traffic_analysis_summary"]],
                    acceptance=acceptance,
                    corridor_id=corridor_id,
                    scope="workflow_baseline",
                    conditions=limitations,
                )
                comparison = artifact_data.get("scenario_comparison")
                scenarios = comparison.get("scenarios") if isinstance(comparison, dict) else None
                multipliers = config.get("scenario", {}).get("multipliers", [])
                expected = [
                    value
                    for value in multipliers
                    if isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and value > 1
                ] if isinstance(multipliers, list) else []
                if (
                    not isinstance(scenarios, list)
                    or len(scenarios) != len(expected)
                    or (expected and comparison.get("status") != "PASS")
                    or comparison.get("production_artifact_id")
                    != artifacts["production_simulation_report"].artifact_id
                    or comparison.get("validation_artifact_id")
                    != artifacts["validation_report"].artifact_id
                    or comparison.get("route_direction_constraints_artifact_id")
                    != artifacts["route_direction_constraints"].artifact_id
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Scenario comparison does not contain every configured non-baseline multiplier."
                    )
                    continue
                if not expected and comparison.get("status") != "SKIPPED":
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Unconfigured scenarios must be explicitly reported as skipped."
                    )
                    continue
                if not expected:
                    gate["evidence"].append(
                        _artifact_evidence(artifacts["scenario_comparison"])
                    )
                if expected:
                    scenario_names = [
                        item.get("scenario") if isinstance(item, dict) else None
                        for item in scenarios
                    ]
                    if any(
                        not isinstance(name, str) or not name.strip()
                        for name in scenario_names
                    ) or len(set(scenario_names)) != len(scenario_names):
                        gate["status"] = "BLOCKED"
                        gate["blockers"].append(
                            "Scenario comparison must contain unique non-empty scenario names."
                        )
                        continue
                    conditional_scenarios = [
                        item
                        for item, expected_multiplier in zip(scenarios, expected)
                        if not isinstance(item, dict)
                        or item.get("status") not in {"PASS", "CONDITIONAL_PASS"}
                        or item.get("duration_seconds") != production_duration
                        or item.get("demand_multiplier") != expected_multiplier
                    ]
                    if conditional_scenarios:
                        gate["status"] = "BLOCKED"
                        gate["blockers"].append(
                            "One or more configured scenarios failed or used the wrong duration."
                        )
                        continue
                    if any(item.get("status") == "CONDITIONAL_PASS" for item in scenarios):
                        _status_gate(
                            gate,
                            "CONDITIONAL_PASS",
                            artifacts=[artifacts["scenario_comparison"]],
                            acceptance=acceptance,
                            corridor_id=corridor_id,
                            scope="scenario_result",
                            conditions=["One or more scenario results are conditional."],
                        )
                    else:
                        gate["evidence"].append(
                            _artifact_evidence(artifacts["scenario_comparison"])
                        )
            elif gate["id"] == "G11":
                report_status = report
                report_artifact_ids = report_status.get("artifact_ids")
                required_artifact_ids = {
                    artifact.artifact_id
                    for artifact in artifacts.values()
                    if artifact.name
                    in {
                        name
                        for required_names in REQUIRED_ARTIFACTS.values()
                        for name in required_names
                    }
                }
                if _scenario_required(config):
                    required_artifact_ids.add(
                        artifacts["scenario_comparison"].artifact_id
                    )
                if (
                    report_status.get("status") != "PASS"
                    or report_status.get("project_id") != corridor_id
                    or not isinstance(report_artifact_ids, list)
                    or any(
                        not isinstance(artifact_id, str)
                        for artifact_id in report_artifact_ids
                    )
                    or not required_artifact_ids.issubset(set(report_artifact_ids))
                ):
                    gate["status"] = "BLOCKED"
                    gate["blockers"].append(
                        "Report status must pass and identify the configured corridor."
                    )
                    continue
                outputs = config.get("outputs", {})
                runs_root = (
                    root / outputs["runs"]
                    if isinstance(outputs, dict)
                    and isinstance(outputs.get("runs"), str)
                    else root / "runs"
                ).resolve()
                scenario_comparison = artifact_data["scenario_comparison"]
                expected_scenarios = (
                    scenario_comparison.get("scenarios", [])
                    if _scenario_required(config)
                    and isinstance(scenario_comparison.get("scenarios"), list)
                    else []
                )
                required_agent_groups = (
                    {"Corridor Definition Agent"},
                    {"Data Agent"},
                    {"Accepted Network Baseline", "Network Agent"},
                    {"Ramp Mapping Validator", "Ramp Mapping Agent"},
                    {"OD Agent"},
                    {"Route Agent"},
                    {"Simulation Agent"},
                    {"Production Simulation Agent", "Simulation Agent"},
                    {"Validation Agent"},
                    {
                        "Traffic and Scenario Analysis Agent G10",
                        "Traffic Analysis Agent",
                    },
                    {"Report Agent"},
                )
                if expected_scenarios:
                    required_agent_groups += ({"Scenario Analysis Agent"},)
                registry_blockers, registry_missing = _registry_findings(
                    root,
                    runs_root,
                    manifest.run_root,
                    manifest.run_id,
                    corridor_id,
                    manifest.workflow_id or "",
                    manifest.execution_id or "",
                    expected_scenarios,
                    required_agent_groups,
                )
                if registry_blockers or registry_missing:
                    gate["blockers"].extend(registry_blockers)
                    gate["missing_evidence"].extend(registry_missing)
                    if registry_blockers:
                        gate["status"] = "BLOCKED"
                else:
                    gate["status"] = "PASS"
                    gate["evidence"].append(_artifact_evidence(artifacts["report_status"]))

    target_index = TARGET_GATE_INDEX[target]
    required_gates = gates[: target_index + 1]
    has_blocker = any(
        gate["status"] == "BLOCKED" or gate["blockers"]
        for gate in required_gates
    )
    incomplete = any(
        gate["status"] == "NOT_RUN"
        or gate["missing_evidence"]
        or (gate["status"] == "CONDITIONAL_PASS" and gate["missing_evidence"])
        for gate in required_gates
    )
    if has_blocker:
        status = "BLOCKED"
    elif incomplete:
        status = "INCOMPLETE"
    elif target == "workflow_complete":
        status = "COMPLETE"
    else:
        status = "READY"

    next_action_by_target = {
        "smoke": "Run the configured smoke simulation after gates G0-G6 pass.",
        "production": "Run the configured production simulation after gates G0-G8 pass.",
        "workflow_complete": "Complete the configured post-production stages and register their evidence.",
    }
    if status == "BLOCKED":
        next_action = "Resolve the blockers listed on the failed gate(s), then re-evaluate."
    elif status == "INCOMPLETE":
        next_action = "Produce the missing run-scoped evidence and re-evaluate."
    elif status == "COMPLETE":
        next_action = "The configured workflow is complete; review its report and acceptance records."
    else:
        next_action = next_action_by_target[target]

    return {
        "schema_version": 2,
        "profile": "freeway-corridor-full-pipeline",
        "target": target,
        "status": status,
        "ready_for": target if status == "READY" else None,
        "workflow_id": manifest.workflow_id if manifest else WORKFLOW_ID,
        "execution_id": manifest.execution_id if manifest else execution_id,
        "run_id": run_id,
        "corridor_id": corridor_id,
        "gates": [
            {
                **gate,
                "required_for_target": index <= target_index,
            }
            for index, gate in enumerate(gates)
        ],
        "next_action": next_action,
    }
