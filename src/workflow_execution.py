"""Create isolated workflow executions and run stages behind readiness gates."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from run_registry import open_registry, register_manifest
from simulation_readiness import WORKFLOW_ID, evaluate_full_pipeline_readiness


_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


@dataclass(frozen=True)
class ArtifactOutput:
    path: str | Path
    producer: str
    media_type: str
    inputs: tuple[str, ...] = ()
    agent_output: bool = True
    artifact_id: str | None = None


@dataclass(frozen=True)
class WorkflowExecution:
    project_root: Path
    runs_root: Path
    run_root: Path
    run_id: str
    execution_id: str
    corridor_id: str
    config: Mapping[str, Any]


class WorkflowStageBlockedError(RuntimeError):
    """A stage was not started because a prerequisite gate did not pass."""


class WorkflowGateFailedError(RuntimeError):
    """A stage ran but its resulting evidence did not pass its readiness gate."""

    def __init__(self, gate_id: str, report: dict[str, Any]):
        super().__init__(f"{gate_id} did not pass; downstream stages are blocked.")
        self.gate_id = gate_id
        self.report = report


def _validate_identifier(value: str, label: str) -> None:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(
            f"{label} must contain only letters, numbers, underscores, and hyphens."
        )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            json.dump(payload, stream, indent=2)
            stream.write("\n")
        os.replace(temporary_path, path)
    except OSError:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


def _resolve_runs_root(project_root: Path, config: Mapping[str, Any]) -> Path:
    outputs = config.get("outputs")
    runs_value = outputs.get("runs") if isinstance(outputs, Mapping) else None
    if not isinstance(runs_value, str) or not runs_value.strip():
        raise ValueError("outputs.runs must be a non-empty project-relative path.")
    configured = Path(runs_value).expanduser()
    if configured.is_absolute() or not configured.parts or ".." in configured.parts:
        raise ValueError("outputs.runs must remain inside the project root.")
    runs_root = (project_root / configured).resolve()
    try:
        runs_root.relative_to(project_root)
    except ValueError as exc:
        raise ValueError("outputs.runs resolves outside the project root.") from exc
    return runs_root


def _register_agent_manifest(
    execution: WorkflowExecution,
    manifest: dict[str, Any],
    path: Path,
) -> None:
    _atomic_write_json(path, manifest)
    connection = open_registry(execution.runs_root / "runs.db")
    try:
        register_manifest(connection, manifest, path.resolve())
    finally:
        connection.close()


def _finalize_controller(
    execution: WorkflowExecution,
    status: str,
    error: str | None = None,
) -> None:
    if status not in {"PASS", "FAIL", "BLOCKED"}:
        raise ValueError(f"Unsupported terminal execution status: {status!r}")
    path = execution.run_root / "agents" / "workflow_controller.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("status") != "RUNNING":
        raise ValueError("Workflow execution is already in a terminal state.")
    completed = datetime.now(timezone.utc)
    started = datetime.fromisoformat(manifest["started_at"])
    manifest["status"] = status
    manifest["completed_at"] = completed.isoformat()
    manifest["runtime_seconds"] = max(
        0.0, (completed - started).total_seconds()
    )
    if error:
        manifest.setdefault("errors", []).append(error)
    _register_agent_manifest(execution, manifest, path)


def create_execution(
    project_root: str | Path,
    config: Mapping[str, Any],
    run_id: str,
    *,
    execution_id: str | None = None,
) -> WorkflowExecution:
    """Allocate a new physical run root without reusing prior execution files."""
    if not isinstance(config, Mapping):
        raise ValueError("Corridor configuration must be a mapping.")
    _validate_identifier(run_id, "run_id")
    selected_execution_id = (
        execution_id
        if execution_id is not None
        else "exec-"
        + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    _validate_identifier(selected_execution_id, "execution_id")

    root = Path(project_root).expanduser().resolve()
    project = config.get("project")
    corridor_id = project.get("id") if isinstance(project, Mapping) else None
    if not isinstance(corridor_id, str) or not corridor_id.strip():
        raise ValueError("project.id must be a non-empty corridor identifier.")
    runs_root = _resolve_runs_root(root, config)
    physical_root = (runs_root / f"{run_id}--{selected_execution_id}").resolve()
    try:
        physical_root.relative_to(runs_root)
    except ValueError as exc:
        raise ValueError("The execution directory resolves outside outputs.runs.") from exc

    runs_root.mkdir(parents=True, exist_ok=True)
    database = runs_root / "runs.db"
    connection = open_registry(database)
    try:
        existing = connection.execute(
            "SELECT 1 FROM runs WHERE execution_id=? LIMIT 1",
            (selected_execution_id,),
        ).fetchone()
        if existing:
            raise ValueError(
                f"execution_id is already registered: {selected_execution_id}"
            )
    finally:
        connection.close()

    physical_root.mkdir(parents=False, exist_ok=False)
    execution = WorkflowExecution(
        project_root=root,
        runs_root=runs_root,
        run_root=physical_root,
        run_id=run_id,
        execution_id=selected_execution_id,
        corridor_id=corridor_id,
        config=config,
    )
    artifact_manifest = {
        "schema_version": 2,
        "workflow_id": WORKFLOW_ID,
        "execution_id": selected_execution_id,
        "run_id": run_id,
        "corridor_id": corridor_id,
        "run_root": physical_root.relative_to(root).as_posix(),
        "artifacts": {},
    }
    _atomic_write_json(physical_root / "artifacts.json", artifact_manifest)

    now = datetime.now(timezone.utc).isoformat()
    controller_manifest = {
        "schema_version": 1,
        "workflow_id": WORKFLOW_ID,
        "execution_id": selected_execution_id,
        "run_id": run_id,
        "corridor_id": corridor_id,
        "run_root": artifact_manifest["run_root"],
        "agent": "Workflow Controller",
        "status": "RUNNING",
        "started_at": now,
        "completed_at": None,
        "runtime_seconds": None,
        "input_files": [],
        "output_files": [],
        "inputs": [],
        "outputs": [],
        "warnings": [],
        "accepted_shortfalls": {},
        "errors": [],
    }
    _register_agent_manifest(
        execution,
        controller_manifest,
        physical_root / "agents" / "workflow_controller.json",
    )
    return execution


def _load_artifact_manifest(execution: WorkflowExecution) -> dict[str, Any]:
    path = execution.run_root / "artifacts.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != 2
        or manifest.get("run_id") != execution.run_id
        or manifest.get("execution_id") != execution.execution_id
        or not isinstance(manifest.get("artifacts"), dict)
    ):
        raise ValueError(f"Invalid v2 artifact manifest: {path}")
    return manifest


def load_execution(
    project_root: str | Path,
    config: Mapping[str, Any],
    run_id: str,
    execution_id: str,
) -> WorkflowExecution:
    """Load and verify an existing workflow execution for an approved resume."""
    if not isinstance(config, Mapping):
        raise ValueError("Corridor configuration must be a mapping.")
    _validate_identifier(run_id, "run_id")
    _validate_identifier(execution_id, "execution_id")
    root = Path(project_root).expanduser().resolve(strict=True)
    project = config.get("project")
    corridor_id = project.get("id") if isinstance(project, Mapping) else None
    if not isinstance(corridor_id, str) or not corridor_id.strip():
        raise ValueError("project.id must be a non-empty corridor identifier.")
    runs_root = _resolve_runs_root(root, config)
    run_root = (runs_root / f"{run_id}--{execution_id}").resolve(strict=True)
    try:
        run_root.relative_to(runs_root)
    except ValueError as exc:
        raise ValueError("The execution directory resolves outside outputs.runs.") from exc
    execution = WorkflowExecution(
        project_root=root,
        runs_root=runs_root,
        run_root=run_root,
        run_id=run_id,
        execution_id=execution_id,
        corridor_id=corridor_id,
        config=config,
    )
    artifact_manifest = _load_artifact_manifest(execution)
    controller_path = run_root / "agents" / "workflow_controller.json"
    controller_manifest = json.loads(controller_path.read_text(encoding="utf-8"))
    if not isinstance(controller_manifest, dict):
        raise ValueError("The workflow controller manifest must be a JSON object.")
    expected_identity = {
        "run_id": run_id,
        "execution_id": execution_id,
        "corridor_id": corridor_id,
        "workflow_id": WORKFLOW_ID,
    }
    if any(
        artifact_manifest.get(key) != value
        or controller_manifest.get(key) != value
        for key, value in expected_identity.items()
    ):
        raise ValueError("The selected execution manifests have mismatched identity.")
    return execution


def record_g4_ramp_mapping_acceptance(
    execution: WorkflowExecution,
    *,
    accepted_artifact_id: str,
    accepted_sha256: str,
    accepted_by: str,
    review_notes: str,
) -> dict[str, Any]:
    """Record review of the exact clean G4 report and reopen the workflow."""
    if not isinstance(accepted_artifact_id, str) or not accepted_artifact_id.strip():
        raise ValueError("accepted_artifact_id must be a non-empty string.")
    if (
        not isinstance(accepted_sha256, str)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", accepted_sha256)
    ):
        raise ValueError("accepted_sha256 must be a 64-character SHA-256 digest.")
    if not isinstance(accepted_by, str) or not accepted_by.strip():
        raise ValueError("accepted_by must be a non-empty string.")
    if not isinstance(review_notes, str) or not review_notes.strip():
        raise ValueError("review_notes must be a non-empty string.")

    controller_path = execution.run_root / "agents" / "workflow_controller.json"
    controller_manifest = json.loads(controller_path.read_text(encoding="utf-8"))
    if (
        not isinstance(controller_manifest, dict)
        or controller_manifest.get("status") != "BLOCKED"
        or "G4 did not pass readiness after the stage ran."
        not in controller_manifest.get("errors", [])
    ):
        raise ValueError("Only an execution paused at G4 can resume through this path.")

    artifact_manifest = _load_artifact_manifest(execution)
    artifacts = artifact_manifest["artifacts"]

    def verified_artifact(name: str) -> tuple[dict[str, Any], Path]:
        record = artifacts.get(name)
        if not isinstance(record, dict):
            raise ValueError(f"The execution does not contain G4 artifact {name!r}.")
        relative_path = record.get("path")
        if not isinstance(relative_path, str) or not relative_path.strip():
            raise ValueError(f"G4 artifact {name!r} has no registered path.")
        artifact_path = (execution.run_root / relative_path).resolve(strict=True)
        try:
            artifact_path.relative_to(execution.run_root)
        except ValueError as exc:
            raise ValueError(f"G4 artifact {name!r} resolves outside this run.") from exc
        registered_sha256 = record.get("sha256")
        if (
            not isinstance(registered_sha256, str)
            or _sha256_file(artifact_path) != registered_sha256
        ):
            raise ValueError(f"G4 artifact {name!r} failed checksum verification.")
        return record, artifact_path

    report_record, report_path = verified_artifact("ramp_mapping_report")
    reconciliation_record, reconciliation_path = verified_artifact(
        "ramp_mapping_reconciliation"
    )
    if report_record.get("artifact_id") != accepted_artifact_id:
        raise ValueError("The accepted artifact ID does not match the G4 report.")
    report_sha256 = report_record["sha256"]
    if report_sha256.lower() != accepted_sha256.lower():
        raise ValueError("The accepted SHA-256 does not match the G4 report.")

    report = json.loads(report_path.read_text(encoding="utf-8"))
    reconciliation = json.loads(reconciliation_path.read_text(encoding="utf-8"))
    if (
        not isinstance(report, dict)
        or report.get("corridor_id") != execution.corridor_id
        or report.get("status") != "PASS"
        or report.get("manual_review_status") != "MISSING"
        or report.get("conditions") != []
        or report.get("blockers") != []
        or not isinstance(report.get("input_sha256"), dict)
        or not isinstance(report.get("finding_signature"), str)
        or not report["finding_signature"].strip()
    ):
        raise ValueError("Only a clean, unreviewed G4 report can use this acceptance path.")
    if (
        not isinstance(reconciliation, dict)
        or reconciliation.get("corridor_id") != execution.corridor_id
        or reconciliation.get("report_artifact_id") != accepted_artifact_id
        or reconciliation.get("report_sha256") != report_sha256
        or reconciliation.get("finding_signature") != report["finding_signature"]
        or reconciliation.get("input_sha256") != report["input_sha256"]
        or reconciliation.get("conditions") != report["conditions"]
    ):
        raise ValueError("G4 reconciliation does not match the accepted report.")

    acceptance_manifest_path = (
        execution.run_root / "agents" / "g4_acceptance_recorder.json"
    )
    if acceptance_manifest_path.exists():
        raise ValueError("A G4 acceptance manifest already exists for this execution.")
    has_review = "ramp_mapping_review" in artifacts
    has_acceptance = "ramp_mapping_acceptance" in artifacts
    if has_review != has_acceptance:
        raise ValueError("The execution has an incomplete set of G4 acceptance artifacts.")
    stage_root = execution.run_root / "stages" / "g4"
    review_path = stage_root / "ramp_mapping_review.json"
    acceptance_path = stage_root / "ramp_mapping_acceptance.json"
    if has_review:
        review_record, review_path = verified_artifact("ramp_mapping_review")
        acceptance_record, acceptance_path = verified_artifact(
            "ramp_mapping_acceptance"
        )
        review = json.loads(review_path.read_text(encoding="utf-8"))
        acceptance = json.loads(acceptance_path.read_text(encoding="utf-8"))
        decisions = acceptance.get("decisions") if isinstance(acceptance, dict) else None
        decision = (
            decisions[0]
            if isinstance(decisions, list) and len(decisions) == 1
            else None
        )
        if (
            not isinstance(review, dict)
            or review.get("reviewer") != accepted_by.strip()
            or review.get("review_notes") != review_notes.strip()
            or review.get("reviewed_input_sha256") != report["input_sha256"]
            or review.get("finding_signature") != report["finding_signature"]
            or review.get("decision") != "accept"
            or review.get("conditions") != report["conditions"]
            or not isinstance(decision, dict)
            or decision.get("status") != "accepted"
            or decision.get("subject")
            != {"artifact_id": accepted_artifact_id, "sha256": report_sha256}
            or decision.get("review_artifact_id") != review_record.get("artifact_id")
            or decision.get("finding_signature") != report["finding_signature"]
            or decision.get("conditions") != report["conditions"]
            or decision.get("accepted_by") != review.get("reviewer")
            or decision.get("accepted_at") != review.get("reviewed_at")
            or decision.get("review_notes") != review.get("review_notes")
        ):
            raise ValueError("Existing G4 acceptance artifacts do not match this approval.")
    else:
        reviewed_at = datetime.now(timezone.utc).isoformat()
        review = {
            "schema_version": 1,
            "corridor_id": execution.corridor_id,
            "review_scope": "G4_ramp_mapping",
            "reviewer": accepted_by.strip(),
            "reviewed_at": reviewed_at,
            "review_notes": review_notes.strip(),
            "reviewed_input_sha256": report["input_sha256"],
            "finding_signature": report["finding_signature"],
            "decision": "accept",
            "conditions": report["conditions"],
        }
        _atomic_write_json(review_path, review)
        acceptance = {
            "schema_version": 1,
            "corridor_id": execution.corridor_id,
            "decisions": [
                {
                    "scope": "workflow_baseline",
                    "status": "accepted",
                    "subject": {
                        "artifact_id": accepted_artifact_id,
                        "sha256": report_sha256,
                    },
                    "review_artifact_id": None,
                    "finding_signature": report["finding_signature"],
                    "conditions": report["conditions"],
                    "accepted_by": accepted_by.strip(),
                    "accepted_at": reviewed_at,
                    "review_notes": review_notes.strip(),
                }
            ],
        }
        review_evidence = _register_artifacts(
            execution,
            stage_root,
            {
                "ramp_mapping_review": ArtifactOutput(
                    review_path,
                    "Manual Ramp Mapping Review",
                    "application/json",
                    inputs=(
                        "ramp_mapping_report",
                        "ramp_mapping_reconciliation",
                    ),
                )
            },
        )
        acceptance["decisions"][0]["review_artifact_id"] = review_evidence[0][
            "artifact_id"
        ]
        _atomic_write_json(acceptance_path, acceptance)
        _register_artifacts(
            execution,
            stage_root,
            {
                "ramp_mapping_acceptance": ArtifactOutput(
                    acceptance_path,
                    "Ramp Mapping Acceptance",
                    "application/json",
                    inputs=("ramp_mapping_report", "ramp_mapping_review"),
                )
            },
        )

    artifacts = _load_artifact_manifest(execution)["artifacts"]
    artifacts_by_id = {
        record.get("artifact_id"): name
        for name, record in artifacts.items()
        if isinstance(record, dict)
    }
    evidence = []
    for name in ("ramp_mapping_review", "ramp_mapping_acceptance"):
        record = artifacts[name]
        evidence.append(
            {
                "name": name,
                "artifact_id": record["artifact_id"],
                "inputs": [
                    {
                        "kind": "artifact",
                        "artifact_id": input_id,
                        "name": artifacts_by_id[input_id],
                        "required": True,
                    }
                    for input_id in record.get("inputs", [])
                ],
            }
        )

    accepted_report = evaluate_full_pipeline_readiness(
        execution.config,
        project_root=execution.project_root,
        target="workflow_complete",
        run_id=execution.run_id,
        execution_id=execution.execution_id,
    )
    accepted_g4 = next(
        (
            gate
            for gate in accepted_report.get("gates", [])
            if isinstance(gate, dict) and gate.get("id") == "G4"
        ),
        None,
    )
    if accepted_g4 is None or not _gate_passes(accepted_g4):
        raise ValueError("Recorded G4 acceptance did not satisfy readiness.")

    accepted_at = datetime.now(timezone.utc).isoformat()
    acceptance_stage_manifest = _stage_manifest(
        execution,
        "G4_ACCEPTANCE",
        "Workflow Acceptance Recorder G4",
        "PASS",
        accepted_at,
        [],
        [
            review_path.relative_to(execution.run_root).as_posix(),
            acceptance_path.relative_to(execution.run_root).as_posix(),
        ],
        [
            input_ref
            for item in evidence
            for input_ref in item["inputs"]
        ],
        [
            {"artifact_id": item["artifact_id"], "name": item["name"]}
            for item in evidence
        ],
    )
    acceptance_stage_manifest["artifact_ids"] = [
        item["artifact_id"] for item in evidence
    ]
    _register_agent_manifest(
        execution,
        acceptance_stage_manifest,
        acceptance_manifest_path,
    )

    resumptions = controller_manifest.setdefault("resumptions", [])
    if not isinstance(resumptions, list):
        raise ValueError("Workflow controller resumptions must be a list.")
    resumptions.append(
        {
            "from_status": "BLOCKED",
            "after_gate": "G4",
            "resumed_at": accepted_at,
            "acceptance_artifact_id": evidence[-1]["artifact_id"],
            "previous_errors": list(controller_manifest.get("errors", [])),
        }
    )
    controller_manifest["status"] = "RUNNING"
    controller_manifest["completed_at"] = None
    controller_manifest["runtime_seconds"] = None
    controller_manifest["errors"] = []
    _register_agent_manifest(execution, controller_manifest, controller_path)
    return {
        "acceptance_artifact_id": evidence[-1]["artifact_id"],
        "report": accepted_report,
    }


def record_g5_od_acceptance(
    execution: WorkflowExecution,
    *,
    accepted_artifact_id: str,
    accepted_sha256: str,
    accepted_by: str,
    review_notes: str,
) -> dict[str, Any]:
    """Record exact G5 OD approval and reopen the controller for G6."""
    if not isinstance(accepted_artifact_id, str) or not accepted_artifact_id.strip():
        raise ValueError("accepted_artifact_id must be a non-empty string.")
    if (
        not isinstance(accepted_sha256, str)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", accepted_sha256)
    ):
        raise ValueError("accepted_sha256 must be a 64-character SHA-256 digest.")
    if not isinstance(accepted_by, str) or not accepted_by.strip():
        raise ValueError("accepted_by must be a non-empty string.")
    if not isinstance(review_notes, str) or not review_notes.strip():
        raise ValueError("review_notes must be a non-empty string.")

    controller_path = execution.run_root / "agents" / "workflow_controller.json"
    controller_manifest = json.loads(controller_path.read_text(encoding="utf-8"))
    if (
        not isinstance(controller_manifest, dict)
        or controller_manifest.get("status") != "BLOCKED"
        or "G5 did not pass readiness after the stage ran."
        not in controller_manifest.get("errors", [])
    ):
        raise ValueError("Only an execution paused at G5 can resume through this path.")

    artifact_manifest = _load_artifact_manifest(execution)
    artifacts = artifact_manifest["artifacts"]
    od_artifact = artifacts.get("od_summary")
    if not isinstance(od_artifact, dict):
        raise ValueError("The execution does not contain a registered G5 od_summary.")
    if od_artifact.get("artifact_id") != accepted_artifact_id:
        raise ValueError("The accepted artifact ID does not match this execution's G5 output.")
    od_path = (execution.run_root / od_artifact["path"]).resolve(strict=True)
    try:
        od_path.relative_to(execution.run_root)
    except ValueError as exc:
        raise ValueError("The G5 OD summary resolves outside the selected execution.") from exc
    registered_sha256 = od_artifact.get("sha256")
    actual_sha256 = _sha256_file(od_path)
    if (
        not isinstance(registered_sha256, str)
        or registered_sha256.lower() != accepted_sha256.lower()
        or actual_sha256 != registered_sha256
    ):
        raise ValueError("The accepted SHA-256 does not match the verified G5 OD summary.")

    before_report = evaluate_full_pipeline_readiness(
        execution.config,
        project_root=execution.project_root,
        target="workflow_complete",
        run_id=execution.run_id,
        execution_id=execution.execution_id,
    )
    g5_gate = next(
        (
            gate
            for gate in before_report.get("gates", [])
            if isinstance(gate, dict) and gate.get("id") == "G5"
        ),
        None,
    )
    missing = g5_gate.get("missing_evidence", []) if g5_gate else []
    if (
        g5_gate is None
        or g5_gate.get("status") != "CONDITIONAL_PASS"
        or g5_gate.get("blockers")
        or not isinstance(g5_gate.get("conditions"), list)
        or not g5_gate["conditions"]
        or not missing
        or any(
            not isinstance(item, str)
            or not item.startswith("An accepted workflow_baseline decision")
            for item in missing
        )
    ):
        raise ValueError(
            "G5 is not awaiting only an explicit workflow-baseline OD acceptance."
        )

    acceptance_name = "workflow_baseline_acceptance_g5"
    if acceptance_name in artifacts:
        raise ValueError("A G5 acceptance artifact is already registered for this execution.")
    acceptance_manifest_path = (
        execution.run_root / "agents" / "workflow_baseline_acceptance_g5.json"
    )
    if acceptance_manifest_path.exists():
        raise ValueError("A G5 acceptance manifest already exists for this execution.")
    accepted_at = datetime.now(timezone.utc).isoformat()
    acceptance_path = (
        execution.run_root
        / "stages"
        / "acceptance_g5"
        / "workflow_baseline_acceptance.json"
    )
    acceptance_path.parent.mkdir(parents=False, exist_ok=False)
    _atomic_write_json(
        acceptance_path,
        {
            "schema_version": 1,
            "corridor_id": execution.corridor_id,
            "decisions": [
                {
                    "scope": "workflow_baseline",
                    "status": "accepted",
                    "gate_id": "G5",
                    "subject": {
                        "artifact_id": accepted_artifact_id,
                        "sha256": registered_sha256,
                    },
                    "accepted_by": accepted_by.strip(),
                    "accepted_at": accepted_at,
                    "review_notes": review_notes.strip(),
                    "conditions": list(g5_gate["conditions"]),
                }
            ],
        },
    )
    stage_root = acceptance_path.parent
    evidence = _register_artifacts(
        execution,
        stage_root,
        {
            acceptance_name: ArtifactOutput(
                acceptance_path,
                "Workflow Acceptance Recorder",
                "application/json",
                inputs=("od_summary",),
            )
        },
    )
    acceptance_agent = "Workflow Acceptance Recorder G5"
    acceptance_output = evidence[0]
    acceptance_stage_manifest = _stage_manifest(
        execution,
        "G5_ACCEPTANCE",
        acceptance_agent,
        "PASS",
        accepted_at,
        [],
        [
            acceptance_path.resolve()
            .relative_to(execution.run_root)
            .as_posix()
        ],
        acceptance_output["inputs"],
        [
            {
                "artifact_id": acceptance_output["artifact_id"],
                "name": acceptance_name,
            }
        ],
    )
    acceptance_stage_manifest["artifact_ids"] = [
        acceptance_output["artifact_id"]
    ]
    _register_agent_manifest(
        execution, acceptance_stage_manifest, acceptance_manifest_path
    )

    accepted_report = evaluate_full_pipeline_readiness(
        execution.config,
        project_root=execution.project_root,
        target="workflow_complete",
        run_id=execution.run_id,
        execution_id=execution.execution_id,
    )
    accepted_g5 = next(
        (
            gate
            for gate in accepted_report.get("gates", [])
            if isinstance(gate, dict) and gate.get("id") == "G5"
        ),
        None,
    )
    if accepted_g5 is None or not _gate_passes(accepted_g5):
        raise ValueError("Recorded G5 acceptance did not satisfy readiness.")

    resumed_at = datetime.now(timezone.utc).isoformat()
    resumptions = controller_manifest.setdefault("resumptions", [])
    if not isinstance(resumptions, list):
        raise ValueError("Workflow controller resumptions must be a list.")
    resumptions.append(
        {
            "from_status": "BLOCKED",
            "after_gate": "G5",
            "resumed_at": resumed_at,
            "acceptance_artifact_id": acceptance_output["artifact_id"],
            "previous_errors": list(controller_manifest.get("errors", [])),
        }
    )
    controller_manifest["status"] = "RUNNING"
    controller_manifest["completed_at"] = None
    controller_manifest["runtime_seconds"] = None
    controller_manifest["errors"] = []
    _register_agent_manifest(execution, controller_manifest, controller_path)
    return {
        "acceptance_artifact_id": acceptance_output["artifact_id"],
        "report": accepted_report,
    }


def record_g6_route_acceptance(
    execution: WorkflowExecution,
    *,
    accepted_artifact_id: str,
    accepted_sha256: str,
    accepted_by: str,
    review_notes: str,
) -> dict[str, Any]:
    """Record exact G6 route approval and reopen the controller after G6."""
    if not isinstance(accepted_artifact_id, str) or not accepted_artifact_id.strip():
        raise ValueError("accepted_artifact_id must be a non-empty string.")
    if (
        not isinstance(accepted_sha256, str)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", accepted_sha256)
    ):
        raise ValueError("accepted_sha256 must be a 64-character SHA-256 digest.")
    if not isinstance(accepted_by, str) or not accepted_by.strip():
        raise ValueError("accepted_by must be a non-empty string.")
    if not isinstance(review_notes, str) or not review_notes.strip():
        raise ValueError("review_notes must be a non-empty string.")

    controller_path = execution.run_root / "agents" / "workflow_controller.json"
    controller_manifest = json.loads(controller_path.read_text(encoding="utf-8"))
    if (
        not isinstance(controller_manifest, dict)
        or controller_manifest.get("status") != "BLOCKED"
        or "G6 did not pass readiness after the stage ran."
        not in controller_manifest.get("errors", [])
    ):
        raise ValueError("Only an execution paused at G6 can resume through this path.")

    artifact_manifest = _load_artifact_manifest(execution)
    artifacts = artifact_manifest["artifacts"]
    route_artifact = artifacts.get("route_summary")
    if not isinstance(route_artifact, dict):
        raise ValueError("The execution does not contain a registered G6 route_summary.")
    if route_artifact.get("artifact_id") != accepted_artifact_id:
        raise ValueError(
            "The accepted artifact ID does not match this execution's G6 route output."
        )
    route_path = (execution.run_root / route_artifact["path"]).resolve(strict=True)
    try:
        route_path.relative_to(execution.run_root)
    except ValueError as exc:
        raise ValueError(
            "The G6 route summary resolves outside the selected execution."
        ) from exc
    registered_sha256 = route_artifact.get("sha256")
    actual_sha256 = _sha256_file(route_path)
    if (
        not isinstance(registered_sha256, str)
        or registered_sha256.lower() != accepted_sha256.lower()
        or actual_sha256 != registered_sha256
    ):
        raise ValueError(
            "The accepted SHA-256 does not match the verified G6 route summary."
        )

    before_report = evaluate_full_pipeline_readiness(
        execution.config,
        project_root=execution.project_root,
        target="workflow_complete",
        run_id=execution.run_id,
        execution_id=execution.execution_id,
    )
    g6_gate = next(
        (
            gate
            for gate in before_report.get("gates", [])
            if isinstance(gate, dict) and gate.get("id") == "G6"
        ),
        None,
    )
    missing = g6_gate.get("missing_evidence", []) if g6_gate else []
    if (
        g6_gate is None
        or g6_gate.get("status") != "CONDITIONAL_PASS"
        or g6_gate.get("blockers")
        or not isinstance(g6_gate.get("conditions"), list)
        or not g6_gate["conditions"]
        or not missing
        or any(
            not isinstance(item, str)
            or not item.startswith("An accepted workflow_baseline decision")
            for item in missing
        )
    ):
        raise ValueError(
            "G6 is not awaiting only an explicit workflow-baseline route acceptance."
        )

    acceptance_name = "workflow_baseline_acceptance_g6"
    if acceptance_name in artifacts:
        raise ValueError("A G6 acceptance artifact is already registered for this execution.")
    acceptance_manifest_path = (
        execution.run_root / "agents" / "workflow_baseline_acceptance_g6.json"
    )
    if acceptance_manifest_path.exists():
        raise ValueError("A G6 acceptance manifest already exists for this execution.")
    accepted_at = datetime.now(timezone.utc).isoformat()
    acceptance_path = (
        execution.run_root
        / "stages"
        / "acceptance_g6"
        / "workflow_baseline_acceptance.json"
    )
    acceptance_path.parent.mkdir(parents=False, exist_ok=False)
    _atomic_write_json(
        acceptance_path,
        {
            "schema_version": 1,
            "corridor_id": execution.corridor_id,
            "decisions": [
                {
                    "scope": "workflow_baseline",
                    "status": "accepted",
                    "gate_id": "G6",
                    "subject": {
                        "artifact_id": accepted_artifact_id,
                        "sha256": registered_sha256,
                    },
                    "accepted_by": accepted_by.strip(),
                    "accepted_at": accepted_at,
                    "review_notes": review_notes.strip(),
                    "conditions": list(g6_gate["conditions"]),
                }
            ],
        },
    )
    evidence = _register_artifacts(
        execution,
        acceptance_path.parent,
        {
            acceptance_name: ArtifactOutput(
                acceptance_path,
                "Workflow Acceptance Recorder",
                "application/json",
                inputs=("route_summary",),
            )
        },
    )
    acceptance_output = evidence[0]
    acceptance_stage_manifest = _stage_manifest(
        execution,
        "G6_ACCEPTANCE",
        "Workflow Acceptance Recorder G6",
        "PASS",
        accepted_at,
        [],
        [
            acceptance_path.resolve()
            .relative_to(execution.run_root)
            .as_posix()
        ],
        acceptance_output["inputs"],
        [
            {
                "artifact_id": acceptance_output["artifact_id"],
                "name": acceptance_name,
            }
        ],
    )
    acceptance_stage_manifest["artifact_ids"] = [
        acceptance_output["artifact_id"]
    ]
    _register_agent_manifest(
        execution, acceptance_stage_manifest, acceptance_manifest_path
    )

    accepted_report = evaluate_full_pipeline_readiness(
        execution.config,
        project_root=execution.project_root,
        target="workflow_complete",
        run_id=execution.run_id,
        execution_id=execution.execution_id,
    )
    accepted_g6 = next(
        (
            gate
            for gate in accepted_report.get("gates", [])
            if isinstance(gate, dict) and gate.get("id") == "G6"
        ),
        None,
    )
    if accepted_g6 is None or not _gate_passes(accepted_g6):
        raise ValueError("Recorded G6 acceptance did not satisfy readiness.")

    resumed_at = datetime.now(timezone.utc).isoformat()
    resumptions = controller_manifest.setdefault("resumptions", [])
    if not isinstance(resumptions, list):
        raise ValueError("Workflow controller resumptions must be a list.")
    resumptions.append(
        {
            "from_status": "BLOCKED",
            "after_gate": "G6",
            "resumed_at": resumed_at,
            "acceptance_artifact_id": acceptance_output["artifact_id"],
            "previous_errors": list(controller_manifest.get("errors", [])),
        }
    )
    controller_manifest["status"] = "RUNNING"
    controller_manifest["completed_at"] = None
    controller_manifest["runtime_seconds"] = None
    controller_manifest["errors"] = []
    _register_agent_manifest(execution, controller_manifest, controller_path)
    return {
        "acceptance_artifact_id": acceptance_output["artifact_id"],
        "report": accepted_report,
    }


def record_g8_validation_acceptance(
    execution: WorkflowExecution,
    *,
    accepted_artifact_id: str,
    accepted_sha256: str,
    accepted_by: str,
    review_notes: str,
) -> dict[str, Any]:
    """Record exact G8 validation approval and reopen the controller."""
    if not isinstance(accepted_artifact_id, str) or not accepted_artifact_id.strip():
        raise ValueError("accepted_artifact_id must be a non-empty string.")
    if (
        not isinstance(accepted_sha256, str)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", accepted_sha256)
    ):
        raise ValueError("accepted_sha256 must be a 64-character SHA-256 digest.")
    if not isinstance(accepted_by, str) or not accepted_by.strip():
        raise ValueError("accepted_by must be a non-empty string.")
    if not isinstance(review_notes, str) or not review_notes.strip():
        raise ValueError("review_notes must be a non-empty string.")

    controller_path = execution.run_root / "agents" / "workflow_controller.json"
    controller_manifest = json.loads(controller_path.read_text(encoding="utf-8"))
    if (
        not isinstance(controller_manifest, dict)
        or controller_manifest.get("status") != "BLOCKED"
        or "G8 did not pass readiness after the stage ran."
        not in controller_manifest.get("errors", [])
    ):
        raise ValueError("Only an execution paused at G8 can resume through this path.")

    artifact_manifest = _load_artifact_manifest(execution)
    artifacts = artifact_manifest["artifacts"]
    validation_artifact = artifacts.get("validation_report")
    if not isinstance(validation_artifact, dict):
        raise ValueError(
            "The execution does not contain a registered G8 validation_report."
        )
    if validation_artifact.get("artifact_id") != accepted_artifact_id:
        raise ValueError(
            "The accepted artifact ID does not match this execution's G8 report."
        )
    validation_path = (
        execution.run_root / validation_artifact["path"]
    ).resolve(strict=True)
    try:
        validation_path.relative_to(execution.run_root)
    except ValueError as exc:
        raise ValueError(
            "The G8 validation report resolves outside the selected execution."
        ) from exc
    registered_sha256 = validation_artifact.get("sha256")
    actual_sha256 = _sha256_file(validation_path)
    if (
        not isinstance(registered_sha256, str)
        or registered_sha256.lower() != accepted_sha256.lower()
        or actual_sha256 != registered_sha256
    ):
        raise ValueError(
            "The accepted SHA-256 does not match the verified G8 validation report."
        )

    before_report = evaluate_full_pipeline_readiness(
        execution.config,
        project_root=execution.project_root,
        target="workflow_complete",
        run_id=execution.run_id,
        execution_id=execution.execution_id,
    )
    g8_gate = next(
        (
            gate
            for gate in before_report.get("gates", [])
            if isinstance(gate, dict) and gate.get("id") == "G8"
        ),
        None,
    )
    missing = g8_gate.get("missing_evidence", []) if g8_gate else []
    if (
        g8_gate is None
        or g8_gate.get("status") != "CONDITIONAL_PASS"
        or g8_gate.get("blockers")
        or not isinstance(g8_gate.get("conditions"), list)
        or not g8_gate["conditions"]
        or not missing
        or any(
            not isinstance(item, str)
            or not item.startswith("An accepted workflow_baseline decision")
            for item in missing
        )
    ):
        raise ValueError(
            "G8 is not awaiting only an explicit workflow-baseline validation acceptance."
        )

    acceptance_name = "workflow_baseline_acceptance_g8"
    if acceptance_name in artifacts:
        raise ValueError("A G8 acceptance artifact is already registered for this execution.")
    acceptance_manifest_path = (
        execution.run_root / "agents" / "workflow_baseline_acceptance_g8.json"
    )
    if acceptance_manifest_path.exists():
        raise ValueError("A G8 acceptance manifest already exists for this execution.")
    accepted_at = datetime.now(timezone.utc).isoformat()
    acceptance_path = (
        execution.run_root
        / "stages"
        / "acceptance_g8"
        / "workflow_baseline_acceptance.json"
    )
    acceptance_path.parent.mkdir(parents=False, exist_ok=False)
    _atomic_write_json(
        acceptance_path,
        {
            "schema_version": 1,
            "corridor_id": execution.corridor_id,
            "decisions": [
                {
                    "scope": "workflow_baseline",
                    "status": "accepted",
                    "gate_id": "G8",
                    "subject": {
                        "artifact_id": accepted_artifact_id,
                        "sha256": registered_sha256,
                    },
                    "accepted_by": accepted_by.strip(),
                    "accepted_at": accepted_at,
                    "review_notes": review_notes.strip(),
                    "conditions": list(g8_gate["conditions"]),
                }
            ],
        },
    )
    evidence = _register_artifacts(
        execution,
        acceptance_path.parent,
        {
            acceptance_name: ArtifactOutput(
                acceptance_path,
                "Workflow Acceptance Recorder",
                "application/json",
                inputs=("validation_report",),
            )
        },
    )
    acceptance_output = evidence[0]
    acceptance_stage_manifest = _stage_manifest(
        execution,
        "G8_ACCEPTANCE",
        "Workflow Acceptance Recorder G8",
        "PASS",
        accepted_at,
        [],
        [
            acceptance_path.resolve()
            .relative_to(execution.run_root)
            .as_posix()
        ],
        acceptance_output["inputs"],
        [
            {
                "artifact_id": acceptance_output["artifact_id"],
                "name": acceptance_name,
            }
        ],
    )
    acceptance_stage_manifest["artifact_ids"] = [
        acceptance_output["artifact_id"]
    ]
    _register_agent_manifest(
        execution, acceptance_stage_manifest, acceptance_manifest_path
    )

    accepted_report = evaluate_full_pipeline_readiness(
        execution.config,
        project_root=execution.project_root,
        target="workflow_complete",
        run_id=execution.run_id,
        execution_id=execution.execution_id,
    )
    accepted_g8 = next(
        (
            gate
            for gate in accepted_report.get("gates", [])
            if isinstance(gate, dict) and gate.get("id") == "G8"
        ),
        None,
    )
    if accepted_g8 is None or not _gate_passes(accepted_g8):
        raise ValueError("Recorded G8 acceptance did not satisfy readiness.")

    resumed_at = datetime.now(timezone.utc).isoformat()
    resumptions = controller_manifest.setdefault("resumptions", [])
    if not isinstance(resumptions, list):
        raise ValueError("Workflow controller resumptions must be a list.")
    resumptions.append(
        {
            "from_status": "BLOCKED",
            "after_gate": "G8",
            "resumed_at": resumed_at,
            "acceptance_artifact_id": acceptance_output["artifact_id"],
            "previous_errors": list(controller_manifest.get("errors", [])),
        }
    )
    controller_manifest["status"] = "RUNNING"
    controller_manifest["completed_at"] = None
    controller_manifest["runtime_seconds"] = None
    controller_manifest["errors"] = []
    _register_agent_manifest(execution, controller_manifest, controller_path)
    return {
        "acceptance_artifact_id": acceptance_output["artifact_id"],
        "report": accepted_report,
    }


def record_g10_analysis_acceptance(
    execution: WorkflowExecution,
    *,
    accepted_traffic_artifact_id: str | None = None,
    accepted_traffic_sha256: str | None = None,
    accepted_scenario_artifact_id: str | None = None,
    accepted_scenario_sha256: str | None = None,
    accepted_by: str,
    review_notes: str,
) -> dict[str, Any]:
    """Record exact G10 traffic and/or scenario approvals and reopen the controller."""
    if not isinstance(accepted_by, str) or not accepted_by.strip():
        raise ValueError("accepted_by must be a non-empty string.")
    if not isinstance(review_notes, str) or not review_notes.strip():
        raise ValueError("review_notes must be a non-empty string.")

    controller_path = execution.run_root / "agents" / "workflow_controller.json"
    controller_manifest = json.loads(controller_path.read_text(encoding="utf-8"))
    if (
        not isinstance(controller_manifest, dict)
        or controller_manifest.get("status") != "BLOCKED"
        or "G10 did not pass readiness after the stage ran."
        not in controller_manifest.get("errors", [])
    ):
        raise ValueError("Only an execution paused at G10 can resume through this path.")

    before_report = evaluate_full_pipeline_readiness(
        execution.config,
        project_root=execution.project_root,
        target="workflow_complete",
        run_id=execution.run_id,
        execution_id=execution.execution_id,
    )
    g10_gate = next(
        (
            gate
            for gate in before_report.get("gates", [])
            if isinstance(gate, dict) and gate.get("id") == "G10"
        ),
        None,
    )
    missing = g10_gate.get("missing_evidence", []) if g10_gate else []
    scope_prefixes = {
        "workflow_baseline": "An accepted workflow_baseline decision",
        "scenario_result": "An accepted scenario_result decision",
    }
    required_scopes: set[str] = set()
    if isinstance(missing, list):
        for item in missing:
            scope = next(
                (
                    name
                    for name, prefix in scope_prefixes.items()
                    if isinstance(item, str) and item.startswith(prefix)
                ),
                None,
            )
            if scope is None:
                raise ValueError(
                    "G10 is blocked by evidence other than an explicit acceptance."
                )
            required_scopes.add(scope)
    if (
        g10_gate is None
        or g10_gate.get("status") != "CONDITIONAL_PASS"
        or g10_gate.get("blockers")
        or not isinstance(g10_gate.get("conditions"), list)
        or not g10_gate["conditions"]
        or not required_scopes
    ):
        raise ValueError("G10 is not awaiting explicit conditional-result acceptance.")

    supplied = {
        "workflow_baseline": (
            accepted_traffic_artifact_id,
            accepted_traffic_sha256,
            "traffic_analysis_summary",
        ),
        "scenario_result": (
            accepted_scenario_artifact_id,
            accepted_scenario_sha256,
            "scenario_comparison",
        ),
    }
    for scope, (artifact_id, digest, _) in supplied.items():
        if (artifact_id is None) != (digest is None):
            raise ValueError(
                f"G10 {scope} acceptance requires both an artifact ID and SHA-256."
            )
        if scope in required_scopes and artifact_id is None:
            raise ValueError(
                f"G10 requires the exact {scope} artifact ID and SHA-256."
            )
        if scope not in required_scopes and artifact_id is not None:
            raise ValueError(
                f"G10 is not awaiting a {scope} acceptance decision."
            )
        if digest is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError("Accepted SHA-256 values must be 64-character digests.")

    artifact_manifest = _load_artifact_manifest(execution)
    artifacts = artifact_manifest["artifacts"]
    decisions = []
    accepted_names = []
    for scope in ("workflow_baseline", "scenario_result"):
        if scope not in required_scopes:
            continue
        artifact_id, accepted_digest, artifact_name = supplied[scope]
        artifact = artifacts.get(artifact_name)
        if not isinstance(artifact, dict):
            raise ValueError(
                f"The execution does not contain a registered {artifact_name}."
            )
        if artifact.get("artifact_id") != artifact_id:
            raise ValueError(
                f"The accepted artifact ID does not match this execution's {artifact_name}."
            )
        relative = artifact.get("path")
        if not isinstance(relative, str) or not relative.strip():
            raise ValueError(f"G10 artifact {artifact_name!r} has no path.")
        artifact_path = (execution.run_root / relative).resolve(strict=True)
        try:
            artifact_path.relative_to(execution.run_root)
        except ValueError as exc:
            raise ValueError(
                f"G10 artifact {artifact_name!r} resolves outside this execution."
            ) from exc
        registered_digest = artifact.get("sha256")
        if (
            not isinstance(registered_digest, str)
            or registered_digest.lower() != accepted_digest.lower()
            or _sha256_file(artifact_path) != registered_digest
        ):
            raise ValueError(
                f"The accepted SHA-256 does not match the verified G10 {artifact_name}."
            )

        if scope == "workflow_baseline":
            report = json.loads(artifact_path.read_text(encoding="utf-8"))
            conditions = report.get("limitations") if isinstance(report, dict) else None
            if not isinstance(conditions, list) or not conditions:
                conditions = ["G10 traffic analysis reported limitations."]
        else:
            conditions = ["One or more scenario results are conditional."]
        decisions.append(
            {
                "scope": scope,
                "status": "accepted",
                "gate_id": "G10",
                "subject": {
                    "artifact_id": artifact_id,
                    "sha256": registered_digest,
                },
                "accepted_by": accepted_by.strip(),
                "accepted_at": datetime.now(timezone.utc).isoformat(),
                "review_notes": review_notes.strip(),
                "conditions": conditions,
            }
        )
        accepted_names.append(artifact_name)

    acceptance_name = "workflow_acceptance_g10"
    if acceptance_name in artifacts:
        raise ValueError("A G10 acceptance artifact is already registered for this execution.")
    acceptance_manifest_path = (
        execution.run_root / "agents" / "workflow_acceptance_g10.json"
    )
    if acceptance_manifest_path.exists():
        raise ValueError("A G10 acceptance manifest already exists for this execution.")
    accepted_at = datetime.now(timezone.utc).isoformat()
    acceptance_path = (
        execution.run_root
        / "stages"
        / "acceptance_g10"
        / "workflow_acceptance.json"
    )
    acceptance_path.parent.mkdir(parents=False, exist_ok=False)
    _atomic_write_json(
        acceptance_path,
        {
            "schema_version": 1,
            "corridor_id": execution.corridor_id,
            "decisions": decisions,
        },
    )
    evidence = _register_artifacts(
        execution,
        acceptance_path.parent,
        {
            acceptance_name: ArtifactOutput(
                acceptance_path,
                "Workflow Acceptance Recorder",
                "application/json",
                inputs=tuple(accepted_names),
            )
        },
    )
    acceptance_output = evidence[0]
    acceptance_stage_manifest = _stage_manifest(
        execution,
        "G10_ACCEPTANCE",
        "Workflow Acceptance Recorder G10",
        "PASS",
        accepted_at,
        [],
        [acceptance_path.resolve().relative_to(execution.run_root).as_posix()],
        acceptance_output["inputs"],
        [
            {
                "artifact_id": acceptance_output["artifact_id"],
                "name": acceptance_name,
            }
        ],
    )
    acceptance_stage_manifest["artifact_ids"] = [
        acceptance_output["artifact_id"]
    ]
    _register_agent_manifest(
        execution, acceptance_stage_manifest, acceptance_manifest_path
    )

    accepted_report = evaluate_full_pipeline_readiness(
        execution.config,
        project_root=execution.project_root,
        target="workflow_complete",
        run_id=execution.run_id,
        execution_id=execution.execution_id,
    )
    accepted_g10 = next(
        (
            gate
            for gate in accepted_report.get("gates", [])
            if isinstance(gate, dict) and gate.get("id") == "G10"
        ),
        None,
    )
    if accepted_g10 is None or not _gate_passes(accepted_g10):
        raise ValueError("Recorded G10 acceptance did not satisfy readiness.")

    resumed_at = datetime.now(timezone.utc).isoformat()
    resumptions = controller_manifest.setdefault("resumptions", [])
    if not isinstance(resumptions, list):
        raise ValueError("Workflow controller resumptions must be a list.")
    resumptions.append(
        {
            "from_status": "BLOCKED",
            "after_gate": "G10",
            "resumed_at": resumed_at,
            "acceptance_artifact_id": acceptance_output["artifact_id"],
            "previous_errors": list(controller_manifest.get("errors", [])),
        }
    )
    controller_manifest["status"] = "RUNNING"
    controller_manifest["completed_at"] = None
    controller_manifest["runtime_seconds"] = None
    controller_manifest["errors"] = []
    _register_agent_manifest(execution, controller_manifest, controller_path)
    return {
        "acceptance_artifact_id": acceptance_output["artifact_id"],
        "report": accepted_report,
    }


def _register_artifacts(
    execution: WorkflowExecution,
    stage_root: Path,
    outputs: Mapping[str, ArtifactOutput],
) -> list[dict[str, Any]]:
    if not outputs:
        raise ValueError("A successful stage must register at least one artifact.")
    manifest = _load_artifact_manifest(execution)
    artifacts = manifest["artifacts"]
    registered_ids = {
        item.get("artifact_id")
        for item in artifacts.values()
        if isinstance(item, dict)
    }
    registered_files = {
        item.get("path") for item in artifacts.values() if isinstance(item, dict)
    }
    evidence: list[dict[str, Any]] = []
    for name, output in outputs.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Artifact names must be non-empty strings.")
        if not isinstance(output, ArtifactOutput):
            raise TypeError(f"Artifact {name!r} must use ArtifactOutput.")
        if name in artifacts:
            raise ValueError(f"Artifact names are immutable within an execution: {name}")
        if (
            not isinstance(output.producer, str)
            or not output.producer.strip()
            or not isinstance(output.media_type, str)
            or not output.media_type.strip()
        ):
            raise ValueError(f"Artifact {name!r} requires producer and media_type.")
        if not isinstance(output.inputs, tuple) or any(
            not isinstance(input_name, str) or not input_name.strip()
            for input_name in output.inputs
        ):
            raise ValueError(f"Artifact {name!r} has invalid input artifact names.")
        if not isinstance(output.agent_output, bool):
            raise ValueError(f"Artifact {name!r} has invalid agent_output flag.")
        path = Path(output.path).expanduser()
        if not path.is_absolute():
            path = stage_root / path
        path = path.resolve(strict=True)
        if not path.is_file():
            raise ValueError(f"Artifact is not a file: {path}")
        try:
            path.relative_to(stage_root)
        except ValueError as exc:
            raise ValueError(
                f"Artifact {name!r} must be inside this stage output root."
            ) from exc
        relative_path = path.relative_to(execution.run_root).as_posix()
        if relative_path in registered_files:
            raise ValueError(
                f"Artifact file paths are immutable within an execution: {relative_path}"
            )
        input_ids = []
        for input_name in output.inputs:
            input_record = artifacts.get(input_name)
            if not isinstance(input_record, dict):
                raise ValueError(
                    f"Artifact {name!r} references unknown input artifact {input_name!r}."
                )
            input_ids.append(input_record["artifact_id"])
        artifact_id = (
            output.artifact_id
            if output.artifact_id is not None
            else str(uuid.uuid4())
        )
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise ValueError(f"Artifact {name!r} has an invalid artifact_id.")
        if artifact_id in registered_ids:
            raise ValueError(f"Artifact ID is already registered: {artifact_id}")
        record: dict[str, Any] = {
            "artifact_id": artifact_id,
            "path": relative_path,
            "producer": output.producer,
            "media_type": output.media_type,
            "sha256": _sha256_file(path),
            "scope": "run",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        if input_ids:
            record["inputs"] = input_ids
        artifacts[name] = record
        registered_ids.add(artifact_id)
        registered_files.add(relative_path)
        evidence.append(
            {
                "name": name,
                "artifact_id": artifact_id,
                "agent_output": output.agent_output,
                "inputs": [
                    {
                        "kind": "artifact",
                        "artifact_id": input_id,
                        "name": input_name,
                        "required": True,
                    }
                    for input_name, input_id in zip(output.inputs, input_ids)
                ],
            }
        )
    _atomic_write_json(execution.run_root / "artifacts.json", manifest)
    return evidence


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _stage_manifest(
    execution: WorkflowExecution,
    gate_id: str,
    agent: str,
    status: str,
    started_at: str,
    errors: list[str],
    output_files: list[str] | None = None,
    input_refs: list[dict[str, Any]] | None = None,
    output_refs: list[dict[str, str]] | None = None,
    input_files: list[str] | None = None,
) -> dict[str, Any]:
    completed = datetime.now(timezone.utc)
    try:
        started = datetime.fromisoformat(started_at)
        runtime = max(0.0, (completed - started).total_seconds())
    except ValueError:
        runtime = None
    files = output_files or []
    return {
        "schema_version": 1,
        "workflow_id": WORKFLOW_ID,
        "execution_id": execution.execution_id,
        "run_id": execution.run_id,
        "corridor_id": execution.corridor_id,
        "run_root": execution.run_root.relative_to(execution.project_root).as_posix(),
        "stage": gate_id,
        "agent": agent,
        "status": status,
        "started_at": started_at,
        "completed_at": completed.isoformat(),
        "runtime_seconds": runtime,
        "input_files": input_files or [],
        "output_files": files,
        "inputs": input_refs or [],
        "outputs": output_refs or [],
        "warnings": [],
        "accepted_shortfalls": {},
        "errors": errors,
    }


def _validate_input_references(
    execution: WorkflowExecution,
    references: tuple[dict[str, Any], ...],
) -> None:
    if not isinstance(references, tuple):
        raise ValueError("Stage input_references must be a tuple.")
    artifacts = _load_artifact_manifest(execution)["artifacts"]
    artifacts_by_id = {
        item.get("artifact_id"): name
        for name, item in artifacts.items()
        if isinstance(item, dict)
    }
    for reference in references:
        if not isinstance(reference, dict) or not isinstance(
            reference.get("required"), bool
        ):
            raise ValueError("Stage input_references must follow the Agent I/O contract.")
        kind = reference.get("kind")
        required_fields = {
            "artifact": ("artifact_id", "name"),
            "baseline_artifact": (
                "artifact_id",
                "source_run_id",
            ),
            "project_input": ("path",),
        }
        fields = required_fields.get(kind, ())
        if kind == "external_input":
            path_or_uri = reference.get("path") or reference.get("uri")
            if not isinstance(path_or_uri, str) or not path_or_uri.strip():
                raise ValueError("External inputs require a path or URI.")
            if not (reference.get("provenance") or reference.get("sha256")):
                raise ValueError(
                    "External inputs require provenance or a SHA-256 checksum."
                )
            external_path = reference.get("path")
            if external_path and not reference.get("uri"):
                resolved_path = Path(external_path).expanduser().resolve(strict=True)
                if not resolved_path.is_file():
                    raise ValueError(f"External input is not a file: {resolved_path}")
        elif not fields:
            raise ValueError(f"Unsupported Agent I/O input kind: {kind!r}")
        for field in fields:
            value = reference.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"Agent I/O input {kind!r} requires a non-empty {field!r}."
                )
        if kind == "baseline_artifact" and not reference.get("acceptance_ref"):
            raise ValueError("Baseline inputs require an acceptance_ref.")
        if kind == "artifact" and artifacts_by_id.get(
            reference["artifact_id"]
        ) != reference["name"]:
            raise ValueError(
                "Artifact input references must resolve by ID and name "
                "within this execution."
            )
        if kind == "project_input":
            path = Path(reference["path"])
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("Project input paths must remain project-relative.")
            resolved_path = (execution.project_root / path).resolve(strict=True)
            try:
                resolved_path.relative_to(execution.project_root)
            except ValueError as exc:
                raise ValueError(
                    "Project input paths must resolve inside the project root."
                ) from exc
            if not resolved_path.is_file():
                raise ValueError(f"Project input is not a file: {resolved_path}")
            expected_hash = reference.get("sha256")
            if expected_hash and _sha256_file(resolved_path) != expected_hash:
                raise ValueError(f"Project input checksum mismatch: {reference['path']}")


def _gate_passes(gate: Mapping[str, Any]) -> bool:
    return (
        gate.get("status") in {"PASS", "CONDITIONAL_PASS"}
        and not gate.get("blockers")
        and not gate.get("missing_evidence")
    )


def run_gated_stage(
    execution: WorkflowExecution,
    gate_id: str,
    agent: str,
    operation: Callable[[Path], Mapping[str, ArtifactOutput]],
    *,
    input_references: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """Run one stage only after every preceding readiness gate passes."""
    match = re.fullmatch(r"G([1-9]|1[01])", gate_id)
    if not match:
        raise ValueError(f"Unsupported stage gate: {gate_id!r}")
    gate_index = int(match.group(1))
    if not isinstance(agent, str) or not agent.strip():
        raise ValueError("agent must be a non-empty name.")
    controller_path = execution.run_root / "agents" / "workflow_controller.json"
    controller_manifest = json.loads(controller_path.read_text(encoding="utf-8"))
    if controller_manifest.get("status") != "RUNNING":
        raise ValueError("Workflow execution is already in a terminal state.")
    slug = re.sub(r"[^a-z0-9]+", "_", agent.lower()).strip("_") or "agent"
    manifest_path = execution.run_root / "agents" / f"{gate_id.lower()}_{slug}.json"
    if manifest_path.exists():
        raise ValueError(
            f"Agent manifest path already exists for {agent!r}: {manifest_path}"
        )
    connection = open_registry(execution.runs_root / "runs.db")
    try:
        existing_agent = connection.execute(
            """
            SELECT 1 FROM runs
            WHERE run_id=? AND execution_id=? AND agent=?
            LIMIT 1
            """,
            (execution.run_id, execution.execution_id, agent),
        ).fetchone()
    finally:
        connection.close()
    if existing_agent:
        raise ValueError(
            f"Agent {agent!r} already has a record in this execution; "
            "create a new execution for a retry."
        )
    try:
        initial_report = evaluate_full_pipeline_readiness(
            execution.config,
            project_root=execution.project_root,
            target="workflow_complete",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
    except Exception as exc:
        _finalize_controller(execution, "FAIL", str(exc))
        raise
    gates = initial_report.get("gates", [])
    gates_by_id = {
        gate.get("id"): gate for gate in gates if isinstance(gate, dict)
    }
    failed_prerequisites = []
    for required_index in range(gate_index):
        required_id = f"G{required_index}"
        required_gate = gates_by_id.get(required_id)
        if required_gate is None:
            failed_prerequisites.append(
                {
                    "id": required_id,
                    "status": "NOT_REPORTED",
                    "blockers": [],
                    "missing_evidence": ["The readiness evaluator omitted this gate."],
                    "conditions": [],
                }
            )
        elif not _gate_passes(required_gate):
            failed_prerequisites.append(required_gate)
    started_at = datetime.now(timezone.utc).isoformat()
    if failed_prerequisites:
        reasons = [
            f"{gate.get('id')} is {gate.get('status')}: "
            + "; ".join(
                gate.get("blockers", [])
                + gate.get("missing_evidence", [])
                + gate.get("conditions", [])
            )
            for gate in failed_prerequisites
        ]
        blocked_manifest = _stage_manifest(
            execution, gate_id, agent, "BLOCKED", started_at, reasons
        )
        _register_agent_manifest(execution, blocked_manifest, manifest_path)
        _finalize_controller(execution, "BLOCKED", " | ".join(reasons))
        raise WorkflowStageBlockedError(
            f"{gate_id} was not run because prerequisite gates did not pass: "
            + " | ".join(reasons)
        )

    try:
        _validate_input_references(execution, input_references)
    except (OSError, ValueError) as exc:
        blocked_manifest = _stage_manifest(
            execution, gate_id, agent, "BLOCKED", started_at, [str(exc)]
        )
        _register_agent_manifest(execution, blocked_manifest, manifest_path)
        _finalize_controller(execution, "BLOCKED", str(exc))
        raise WorkflowStageBlockedError(
            f"{gate_id} was not run because an input was invalid: {exc}"
        ) from exc

    stage_root = execution.run_root / "stages" / gate_id.lower()
    stage_root.mkdir(parents=True, exist_ok=False)
    try:
        outputs = operation(stage_root)
        evidence = _register_artifacts(execution, stage_root, outputs)
        relative_files = []
        input_refs = []
        output_refs = []
        for item in evidence:
            if item["agent_output"]:
                output_refs.append(
                    {"artifact_id": item["artifact_id"], "name": item["name"]}
                )
            input_refs.extend(item["inputs"])
        for output in outputs.values():
            if not output.agent_output:
                continue
            output_path = Path(output.path).expanduser()
            if not output_path.is_absolute():
                output_path = stage_root / output_path
            relative_files.append(
                output_path.resolve().relative_to(execution.run_root).as_posix()
            )
        declared_input_files = [
            str(reference.get("path") or reference.get("uri"))
            for reference in input_references
            if reference.get("kind") in {"project_input", "external_input"}
            and (reference.get("path") or reference.get("uri"))
        ]
        manifest = _stage_manifest(
            execution,
            gate_id,
            agent,
            "PASS",
            started_at,
            [],
            relative_files,
            list(input_references) + input_refs,
            output_refs,
            declared_input_files,
        )
        manifest["artifact_ids"] = [
            item["artifact_id"] for item in evidence if item["agent_output"]
        ]
        _register_agent_manifest(execution, manifest, manifest_path)
    except Exception as exc:
        failed_manifest = _stage_manifest(
            execution, gate_id, agent, "FAIL", started_at, [str(exc)]
        )
        _register_agent_manifest(execution, failed_manifest, manifest_path)
        _finalize_controller(execution, "FAIL", str(exc))
        raise

    try:
        report = evaluate_full_pipeline_readiness(
            execution.config,
            project_root=execution.project_root,
            target="workflow_complete",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
    except Exception as exc:
        _finalize_controller(execution, "FAIL", str(exc))
        raise
    resulting_gate = next(
        (gate for gate in report.get("gates", []) if gate.get("id") == gate_id),
        None,
    )
    if resulting_gate is None or not _gate_passes(resulting_gate):
        _finalize_controller(
            execution,
            "BLOCKED",
            f"{gate_id} did not pass readiness after the stage ran.",
        )
        raise WorkflowGateFailedError(gate_id, report)
    if gate_id == "G11":
        _finalize_controller(execution, "PASS")
    return report
