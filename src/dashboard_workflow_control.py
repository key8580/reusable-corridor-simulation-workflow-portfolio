"""Local dashboard routes for launching and resuming gated workflow stages."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

import yaml
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from corridor_config import (
    assess_corridor_readiness,
    load_corridor_config,
    resolve_sumo_executable,
)
from project_setup_agent import (
    PROJECT_SETUP_REQUIRED_AGENT_SCRIPTS,
    PROJECT_SETUP_REQUIRED_PATH_INPUTS,
)
from simulation_readiness import evaluate_full_pipeline_readiness


_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_STAGE_ARGUMENTS = {
    "G7": "--run-g7-smoke",
    "G8": "--run-g8-validation",
    "G9": "--run-g9-production",
    "G10": "--run-g10-analysis",
    "G11": "--run-g11-report",
}
_ACCEPTANCE_GATES = {"G4", "G5", "G6", "G8", "G10"}
_LOG_TAIL_BYTES = 24 * 1024


class WorkflowStartRequest(BaseModel):
    filename: str
    run_id: str


class G0PreparationRequest(BaseModel):
    filename: str
    run_id: str


class G0AcceptanceRequest(BaseModel):
    reviewer: str
    review_notes: str
    reviewed_output_sha256: dict[str, str]
    review_confirmed: bool = False


class WorkflowStageRequest(BaseModel):
    stage: Literal["G7", "G8", "G9", "G10", "G11"]
    auto_open_sumo_gui: bool = False


class WorkflowAcceptanceRequest(BaseModel):
    gate_id: Literal["G4", "G5", "G6", "G8", "G10"]
    accepted_artifact_id: str | None = None
    accepted_sha256: str | None = None
    accepted_traffic_artifact_id: str | None = None
    accepted_traffic_sha256: str | None = None
    accepted_scenario_artifact_id: str | None = None
    accepted_scenario_sha256: str | None = None
    accepted_by: str
    acceptance_notes: str


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _production_simulation_config(
    project_root: Path,
    config: dict[str, Any],
    run_id: str,
    execution_id: str,
) -> tuple[Path, Path]:
    outputs = config.get("outputs")
    runs_value = outputs.get("runs") if isinstance(outputs, dict) else None
    if not isinstance(runs_value, str) or not runs_value.strip():
        raise ValueError("The execution configuration has no outputs.runs path.")
    runs_relative = Path(runs_value).expanduser()
    if runs_relative.is_absolute() or ".." in runs_relative.parts:
        raise ValueError("outputs.runs must remain inside the project root.")
    runs_root = (project_root / runs_relative).resolve(strict=True)
    runs_root.relative_to(project_root)
    run_root = (runs_root / f"{run_id}--{execution_id}").resolve(strict=True)
    run_root.relative_to(runs_root)

    manifest_path = run_root / "artifacts.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or manifest.get("run_id") != run_id
        or manifest.get("execution_id") != execution_id
        or not isinstance(manifest.get("artifacts"), dict)
    ):
        raise ValueError("The execution artifact manifest is invalid.")
    artifact = manifest["artifacts"].get("production_simulation_config")
    if not isinstance(artifact, dict):
        raise ValueError("The G9 production SUMO configuration is not registered.")
    relative_path = artifact.get("path")
    if not isinstance(relative_path, str) or not relative_path.strip():
        raise ValueError("The registered G9 SUMO configuration has no path.")
    config_relative = Path(relative_path)
    if config_relative.is_absolute() or ".." in config_relative.parts:
        raise ValueError("The registered G9 SUMO configuration path is invalid.")
    sumocfg_path = (run_root / config_relative).resolve(strict=True)
    sumocfg_path.relative_to(run_root)
    expected_sha256 = artifact.get("sha256")
    if not isinstance(expected_sha256, str) or (
        _file_sha256(sumocfg_path) != expected_sha256
    ):
        raise ValueError("The registered G9 SUMO configuration failed checksum verification.")
    return run_root, sumocfg_path


def _sumo_gui_executable(config: dict[str, Any], project_root: Path) -> Path:
    simulation = config.get("simulation")
    sumo_value = (
        simulation.get("sumo_executable")
        if isinstance(simulation, dict)
        else None
    )
    if not isinstance(sumo_value, str) or not sumo_value.strip():
        raise ValueError("simulation.sumo_executable is missing.")
    sumo_path = resolve_sumo_executable(sumo_value, project_root)
    if sumo_path.stem.casefold() == "sumo":
        sibling = sumo_path.with_name(f"sumo-gui{sumo_path.suffix}")
        if sibling.is_file():
            return sibling.resolve(strict=True)
    located = shutil.which("sumo-gui") or shutil.which("sumo-gui.exe")
    if located:
        return Path(located).resolve(strict=True)
    raise FileNotFoundError(
        "SUMO-GUI was not found beside the configured SUMO executable or on PATH."
    )


def _create_sumo_gui_config(
    production_sumocfg: Path,
    run_root: Path,
) -> Path:
    stage_root = (run_root / "stages" / "g9").resolve(strict=True)
    production_sumocfg = production_sumocfg.resolve(strict=True)
    production_sumocfg.relative_to(stage_root)
    gui_root = stage_root / "sumo-gui-preview"
    gui_root.mkdir()
    output_root = gui_root / "outputs"
    output_root.mkdir()

    tree = ET.parse(production_sumocfg)
    configuration = tree.getroot()
    input_section = configuration.find("input")
    if input_section is not None:
        for element in input_section:
            value = element.get("value")
            if not value:
                continue
            absolute_paths = []
            for path_value in value.split(","):
                input_path = Path(path_value.strip()).expanduser()
                if not input_path.is_absolute():
                    input_path = production_sumocfg.parent / input_path
                absolute_paths.append(str(input_path.resolve(strict=True)))
            element.set("value", ",".join(absolute_paths))

    output_section = configuration.find("output")
    if output_section is not None:
        for element in output_section:
            value = element.get("value")
            if not value:
                continue
            original_suffix = Path(value).suffix or ".xml"
            safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", element.tag)
            element.set("value", str(output_root / f"{safe_name}{original_suffix}"))

    gui_sumocfg = gui_root / "production.gui.sumocfg"
    tree.write(gui_sumocfg, encoding="UTF-8", xml_declaration=True)
    return gui_sumocfg


def create_workflow_control_router(
    project_root: str | Path,
    resolve_config_path: Callable[[str], Path],
) -> APIRouter:
    """Create local-only endpoints backed by the existing CLI gate enforcement."""
    root = Path(project_root).expanduser().resolve(strict=True)
    state_root = root / "runs" / ".dashboard"
    jobs_directory = state_root / "jobs"
    logs_directory = state_root / "logs"
    snapshots_directory = state_root / "config_snapshots"
    router = APIRouter(prefix="/api")
    jobs: dict[str, dict[str, Any]] = {}
    processes: dict[str, subprocess.Popen[bytes]] = {}
    lock = threading.RLock()

    def persist_job(record: dict[str, Any]) -> None:
        jobs_directory.mkdir(parents=True, exist_ok=True)
        destination = jobs_directory / f"{record['execution_id']}.json"
        temporary = destination.with_name(
            f".{destination.name}.{uuid.uuid4().hex}.tmp"
        )
        temporary.write_text(
            json.dumps(record, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, destination)

    def load_saved_jobs() -> None:
        if not jobs_directory.is_dir():
            return
        for path in jobs_directory.glob("*.json"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(
                    f"Persisted workflow job cannot be read: {path}"
                ) from exc
            if not isinstance(record, dict):
                raise RuntimeError(f"Persisted workflow job is invalid: {path}")
            execution_id = record.get("execution_id")
            if not isinstance(execution_id, str) or not _IDENTIFIER.fullmatch(
                execution_id
            ):
                raise RuntimeError(
                    f"Persisted workflow job has an invalid execution ID: {path}"
                )
            if record.get("status") == "RUNNING":
                record["status"] = "STATUS_UNKNOWN"
                record["message"] = (
                    "Dashboard restarted while this process was active. "
                    "Inspect the run before starting another stage."
                )
                persist_job(record)
            jobs[execution_id] = record

    def tail_log(record: dict[str, Any]) -> str:
        relative = record.get("log_path")
        if not isinstance(relative, str):
            return ""
        path = (root / relative).resolve()
        try:
            path.relative_to(logs_directory.resolve())
        except ValueError:
            raise HTTPException(
                status_code=500,
                detail="Stored workflow log path is invalid",
            )
        try:
            with path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                stream.seek(max(0, size - _LOG_TAIL_BYTES))
                return stream.read().decode("utf-8", errors="replace")
        except FileNotFoundError:
            return ""
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail="Workflow log is unavailable",
            ) from exc

    def refresh_job(execution_id: str) -> dict[str, Any]:
        record = jobs.get(execution_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Workflow job not found")
        process = processes.get(execution_id)
        if process is not None and record.get("status") == "RUNNING":
            return_code = process.poll()
            if return_code is not None:
                record["status"] = (
                    "STAGE_FINISHED" if return_code == 0 else "STAGE_EXITED_NONZERO"
                )
                record["return_code"] = return_code
                record["completed_at"] = datetime.now(timezone.utc).isoformat()
                processes.pop(execution_id, None)
                persist_job(record)
                if (
                    record.get("operation") == "G9"
                    and record.get("auto_open_sumo_gui") is True
                ):
                    if return_code == 0:
                        auto_open_sumo_gui(record)
                    else:
                        record["sumo_gui_launch_attempted"] = True
                        record["sumo_gui_status"] = "SKIPPED"
                        record["sumo_gui_message"] = (
                            "SUMO-GUI was not opened because G9 did not finish "
                            f"successfully (process exit {return_code})."
                        )
                        persist_job(record)
        response = dict(record)
        response["log_tail"] = tail_log(record)
        return response

    def check_snapshot(record: dict[str, Any]) -> Path:
        relative = record.get("config_snapshot")
        expected_digest = record.get("config_sha256")
        if not isinstance(relative, str) or not isinstance(expected_digest, str):
            raise HTTPException(
                status_code=500,
                detail="Workflow configuration snapshot metadata is unavailable",
            )
        snapshot = (root / relative).resolve(strict=True)
        try:
            snapshot.relative_to(root)
        except ValueError as exc:
            raise HTTPException(
                status_code=500,
                detail="Workflow configuration snapshot path is invalid",
            ) from exc
        actual_digest = _file_sha256(snapshot)
        if actual_digest != expected_digest:
            raise HTTPException(
                status_code=409,
                detail="Workflow configuration snapshot checksum does not match",
            )
        return snapshot

    def auto_open_sumo_gui(record: dict[str, Any]) -> None:
        with lock:
            if record.get("sumo_gui_launch_attempted"):
                return
            record["sumo_gui_launch_attempted"] = True
            record["sumo_gui_status"] = "OPENING"
            record["sumo_gui_message"] = (
                "Starting SUMO-GUI with an isolated copy of the G9 production config."
            )
            persist_job(record)

        try:
            snapshot = check_snapshot(record)
            config = load_corridor_config(snapshot)
            run_root, production_sumocfg = _production_simulation_config(
                root,
                config,
                record["run_id"],
                record["execution_id"],
            )
            gui_executable = _sumo_gui_executable(config, root)
            gui_sumocfg = _create_sumo_gui_config(production_sumocfg, run_root)
            gui_process = subprocess.Popen(
                [str(gui_executable), "-c", str(gui_sumocfg)],
                cwd=root,
                shell=False,
            )
        except HTTPException as exc:
            record["sumo_gui_status"] = "FAILED"
            record["sumo_gui_message"] = (
                f"SUMO-GUI could not be opened: {exc.detail}"
            )
        except (OSError, ValueError, ET.ParseError, yaml.YAMLError) as exc:
            record["sumo_gui_status"] = "FAILED"
            record["sumo_gui_message"] = f"SUMO-GUI could not be opened: {exc}"
        else:
            record["sumo_gui_status"] = "LAUNCHED"
            record["sumo_gui_pid"] = gui_process.pid
            record["sumo_gui_config_path"] = gui_sumocfg.relative_to(root).as_posix()
            record["sumo_gui_message"] = (
                "SUMO-GUI was launched for a separate production rerun. Its outputs are "
                f"isolated under {gui_sumocfg.parent / 'outputs'}."
            )
        with lock:
            persist_job(record)

    def save_snapshot(source_config: Path, execution_id: str) -> tuple[Path, bytes]:
        snapshots_directory.mkdir(parents=True, exist_ok=True)
        snapshot = snapshots_directory / f"{execution_id}.yaml"
        try:
            snapshot_bytes = source_config.read_bytes()
            with snapshot.open("xb") as stream:
                stream.write(snapshot_bytes)
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Workflow configuration snapshot could not be saved: {exc}",
            ) from exc
        return snapshot, snapshot_bytes

    def selected_job(run_id: str, execution_id: str) -> dict[str, Any]:
        if not _IDENTIFIER.fullmatch(run_id) or not _IDENTIFIER.fullmatch(
            execution_id
        ):
            raise HTTPException(status_code=422, detail="Invalid run or execution ID")
        record = jobs.get(execution_id)
        if record is None or record.get("run_id") != run_id:
            raise HTTPException(status_code=404, detail="Workflow execution not found")
        refresh_job(execution_id)
        if record.get("status") == "STATUS_UNKNOWN":
            raise HTTPException(
                status_code=409,
                detail=(
                    "Workflow process state is unknown after a dashboard restart. "
                    "Inspect the execution lineage before continuing."
                ),
            )
        if record.get("status") == "RUNNING":
            raise HTTPException(
                status_code=409,
                detail="A workflow stage is still running for this execution.",
            )
        check_snapshot(record)
        return record

    def launch_process(
        record: dict[str, Any],
        operation: str,
        command: list[str],
    ) -> dict[str, Any]:
        with lock:
            for existing_id in list(jobs):
                existing = jobs[existing_id]
                if existing.get("status") == "RUNNING":
                    refresh_job(existing_id)
                if existing.get("status") in {"RUNNING", "STATUS_UNKNOWN"}:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Another workflow process is running or has an "
                            "unknown state. Inspect it before continuing."
                        ),
                    )

            check_snapshot(record)
            log_relative = (
                Path("runs")
                / ".dashboard"
                / "logs"
                / f"{record['execution_id']}.log"
            )
            log_path = root / log_relative
            logs_directory.mkdir(parents=True, exist_ok=True)
            record.update(
                {
                    "operation": operation,
                    "status": "RUNNING",
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "completed_at": None,
                    "return_code": None,
                    "message": None,
                    "log_path": log_relative.as_posix(),
                    "command": command,
                }
            )
            persist_job(record)
            try:
                with log_path.open("ab") as log_stream:
                    process = subprocess.Popen(
                        command,
                        cwd=root,
                        stdout=log_stream,
                        stderr=subprocess.STDOUT,
                        shell=False,
                    )
            except OSError as exc:
                record["status"] = "LAUNCH_FAILED"
                record["message"] = str(exc)
                record["completed_at"] = datetime.now(timezone.utc).isoformat()
                persist_job(record)
                raise HTTPException(
                    status_code=503,
                    detail=f"Workflow stage could not be started: {exc}",
                ) from exc
            processes[record["execution_id"]] = process
            jobs[record["execution_id"]] = record
            persist_job(record)
            return refresh_job(record["execution_id"])

    def launch_job(
        record: dict[str, Any],
        operation: str,
        extra_arguments: list[str],
    ) -> dict[str, Any]:
        snapshot = check_snapshot(record)
        runner_script = root / "src" / "workflow_runner.py"
        if not runner_script.is_file():
            raise HTTPException(
                status_code=503,
                detail="Workflow runner script is unavailable",
            )
        command = [
            sys.executable,
            str(runner_script),
            "--project-root",
            str(root),
            "--config",
            snapshot.relative_to(root).as_posix(),
            "--run-id",
            record["run_id"],
            "--execution-id",
            record["execution_id"],
            *extra_arguments,
        ]
        return launch_process(record, operation, command)

    def get_g0_job(execution_id: str) -> dict[str, Any]:
        if not _IDENTIFIER.fullmatch(execution_id):
            raise HTTPException(status_code=422, detail="Invalid G0 execution ID")
        record = jobs.get(execution_id)
        if record is None or record.get("operation") not in {
            "G0_PREPARATION",
            "G0_ACCEPTANCE",
        }:
            raise HTTPException(status_code=404, detail="G0 preparation job not found")
        return refresh_job(execution_id)

    def read_g0_candidates(record: dict[str, Any]) -> dict[str, Any]:
        if (
            record.get("operation") != "G0_PREPARATION"
            or record.get("status") != "STAGE_FINISHED"
            or record.get("return_code") != 0
        ):
            raise HTTPException(
                status_code=409,
                detail="G0 candidates are available only after successful generation.",
            )
        manifest_value = record.get("manifest_path")
        if not isinstance(manifest_value, str):
            raise HTTPException(status_code=500, detail="G0 manifest path is unavailable")
        manifest_path = Path(manifest_value)
        if not manifest_path.is_absolute():
            manifest_path = root / manifest_path
        try:
            if manifest_path.is_symlink():
                raise ValueError("G0 manifest cannot be a symbolic link.")
            manifest_path = manifest_path.resolve(strict=True)
            manifest_path.relative_to(root)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(
                status_code=409,
                detail=f"G0 preparation manifest is unavailable or invalid: {exc}",
            ) from exc
        if (
            not isinstance(manifest, dict)
            or manifest.get("run_id") != record.get("run_id")
            or manifest.get("corridor_id") != record.get("corridor_id")
            or not isinstance(manifest.get("generated_outputs"), dict)
            or not manifest["generated_outputs"]
        ):
            raise HTTPException(
                status_code=409,
                detail="G0 preparation manifest does not match the selected job.",
            )

        candidates = []
        for key, output in manifest["generated_outputs"].items():
            if not isinstance(output, dict) or not isinstance(output.get("path"), str):
                raise HTTPException(
                    status_code=409,
                    detail=f"G0 generated output {key!r} has an invalid path.",
                )
            path = Path(output["path"]).expanduser()
            if not path.is_absolute():
                path = root / path
            try:
                if path.is_symlink():
                    raise ValueError("Candidate files cannot be symbolic links.")
                path = path.resolve(strict=True)
                relative_path = path.relative_to(root).as_posix()
            except (OSError, ValueError) as exc:
                raise HTTPException(
                    status_code=409,
                    detail=f"G0 generated output {key!r} is missing or outside the project root.",
                ) from exc
            if not path.is_file():
                raise HTTPException(
                    status_code=409,
                    detail=f"G0 generated output {key!r} is not a file.",
                )
            digest = _file_sha256(path)
            candidates.append(
                {
                    "key": key,
                    "path": str(path),
                    "relative_path": relative_path,
                    "manifest_sha256": output.get("sha256"),
                    "current_sha256": digest,
                    "size_bytes": path.stat().st_size,
                }
            )
        return {
            "manifest_path": manifest_path.relative_to(root).as_posix(),
            "review_required": manifest.get("review_required", []),
            "candidates": candidates,
        }

    load_saved_jobs()

    @router.post("/g0/preparations", status_code=202)
    def start_g0_preparation(request: G0PreparationRequest) -> dict[str, Any]:
        if not _IDENTIFIER.fullmatch(request.run_id):
            raise HTTPException(
                status_code=422,
                detail="run_id must contain only letters, numbers, underscores, and hyphens.",
            )
        try:
            source_config = resolve_config_path(request.filename)
            config = load_corridor_config(source_config)
        except (OSError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Corridor configuration could not be loaded: {exc}",
            ) from exc
        preparation = config.get("preparation")
        if isinstance(preparation, dict) and preparation.get("required") is True:
            raise HTTPException(
                status_code=409,
                detail="Select the raw-source configuration, not a G0 prepared configuration.",
            )
        outputs = config.get("outputs")
        runs_value = outputs.get("runs", "runs") if isinstance(outputs, dict) else None
        if not isinstance(runs_value, str) or not runs_value.strip():
            raise HTTPException(status_code=422, detail="outputs.runs must be configured.")
        runs_relative = Path(runs_value).expanduser()
        if runs_relative.is_absolute() or ".." in runs_relative.parts:
            raise HTTPException(
                status_code=422,
                detail="outputs.runs must remain inside the project root.",
            )
        runs_root = (root / runs_relative).resolve()
        try:
            runs_root.relative_to(root)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail="outputs.runs must remain inside the project root.",
            ) from exc

        stage_root = runs_root / request.run_id / "G0"
        prepared_config = root / "configs" / f"g0_prepared_{request.run_id}.yaml"
        accepted_config = root / "configs" / f"g0_accepted_{request.run_id}.yaml"
        if stage_root.exists():
            raise HTTPException(
                status_code=409,
                detail="This G0 run ID already has candidate outputs; choose a new run ID.",
            )
        if prepared_config.exists() or accepted_config.exists():
            raise HTTPException(
                status_code=409,
                detail="A G0 configuration already exists for this run ID; choose a new run ID.",
            )
        script = root / "src" / "corridor_input_preparation.py"
        if not script.is_file():
            raise HTTPException(status_code=503, detail="G0 preparation script is unavailable")

        execution_id = (
            "g0-"
            + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            + "-"
            + uuid.uuid4().hex[:8]
        )
        snapshot, snapshot_bytes = save_snapshot(source_config, execution_id)
        record = {
            "run_id": request.run_id,
            "execution_id": execution_id,
            "corridor_id": config["project"]["id"],
            "config_filename": request.filename,
            "config_snapshot": snapshot.relative_to(root).as_posix(),
            "config_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
            "prepared_config_filename": prepared_config.name,
            "prepared_config_path": prepared_config.relative_to(root).as_posix(),
            "accepted_config_filename": accepted_config.name,
            "manifest_path": (stage_root / "preparation_manifest.json")
            .relative_to(root)
            .as_posix(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        command = [
            sys.executable,
            str(script),
            "--project-root",
            str(root),
            "--config",
            snapshot.relative_to(root).as_posix(),
            "--run-id",
            request.run_id,
            "--prepared-config",
            prepared_config.relative_to(root).as_posix(),
        ]
        jobs[execution_id] = record
        return launch_process(record, "G0_PREPARATION", command)

    @router.get("/g0/preparations/jobs")
    def list_g0_preparation_jobs() -> list[dict[str, Any]]:
        return [
            refresh_job(execution_id)
            for execution_id in sorted(
                (
                    job_id
                    for job_id, job in jobs.items()
                    if job.get("operation") in {"G0_PREPARATION", "G0_ACCEPTANCE"}
                ),
                key=lambda job_id: jobs[job_id].get("created_at", ""),
                reverse=True,
            )
        ]

    @router.get("/g0/preparations/jobs/{execution_id}")
    def get_g0_preparation_job(execution_id: str) -> dict[str, Any]:
        return get_g0_job(execution_id)

    @router.get("/g0/preparations/jobs/{execution_id}/candidates")
    def get_g0_candidates(execution_id: str) -> dict[str, Any]:
        record = jobs.get(execution_id)
        if record is None:
            raise HTTPException(status_code=404, detail="G0 preparation job not found")
        refresh_job(execution_id)
        return read_g0_candidates(record)

    @router.post(
        "/g0/preparations/jobs/{execution_id}/acceptance",
        status_code=202,
    )
    def accept_g0_preparation(
        execution_id: str,
        request: G0AcceptanceRequest,
    ) -> dict[str, Any]:
        record = jobs.get(execution_id)
        if record is None or record.get("operation") != "G0_PREPARATION":
            raise HTTPException(status_code=404, detail="G0 preparation job not found")
        refresh_job(execution_id)
        candidate_report = read_g0_candidates(record)
        current_hashes = {
            candidate["key"]: candidate["current_sha256"]
            for candidate in candidate_report["candidates"]
        }
        if request.reviewed_output_sha256 != current_hashes:
            raise HTTPException(
                status_code=409,
                detail="G0 candidates changed since review; refresh their checksums and review them again.",
            )
        if not request.review_confirmed:
            raise HTTPException(
                status_code=422,
                detail="Confirm that the generated inputs and network were reviewed before accepting.",
            )
        if not request.reviewer.strip() or not request.review_notes.strip():
            raise HTTPException(
                status_code=422,
                detail="Reviewer and review notes are required.",
            )
        prepared_config = root / record["prepared_config_path"]
        accepted_config = root / "configs" / record["accepted_config_filename"]
        if accepted_config.exists():
            raise HTTPException(
                status_code=409,
                detail="This G0 run has already produced an accepted configuration.",
            )
        try:
            if prepared_config.is_symlink():
                raise ValueError("The prepared G0 configuration cannot be a symbolic link.")
            prepared_config = prepared_config.resolve(strict=True)
            prepared_config.relative_to(root)
        except (OSError, ValueError) as exc:
            raise HTTPException(
                status_code=409,
                detail="The prepared G0 configuration is missing or outside the project root.",
            ) from exc
        if not prepared_config.is_file():
            raise HTTPException(
                status_code=409,
                detail="The prepared G0 configuration is not a regular file.",
            )
        accept_execution_id = (
            "g0-accept-"
            + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            + "-"
            + uuid.uuid4().hex[:8]
        )
        snapshot, snapshot_bytes = save_snapshot(prepared_config, accept_execution_id)
        accept_record = {
            **record,
            "execution_id": accept_execution_id,
            "operation": "G0_ACCEPTANCE",
            "source_execution_id": execution_id,
            "config_filename": record["prepared_config_filename"],
            "config_snapshot": snapshot.relative_to(root).as_posix(),
            "config_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        command = [
            sys.executable,
            str(root / "src" / "corridor_input_preparation.py"),
            "--project-root",
            str(root),
            "--config",
            snapshot.relative_to(root).as_posix(),
            "--run-id",
            record["run_id"],
            "--accept-network",
            "--reviewer",
            request.reviewer.strip(),
            "--review-notes",
            request.review_notes.strip(),
            "--expected-output-sha256-json",
            json.dumps(request.reviewed_output_sha256, sort_keys=True),
            "--accepted-config",
            accepted_config.relative_to(root).as_posix(),
        ]
        jobs[accept_execution_id] = accept_record
        return launch_process(accept_record, "G0_ACCEPTANCE", command)

    @router.post("/workflows", status_code=202)
    def start_workflow(request: WorkflowStartRequest) -> dict[str, Any]:
        if not _IDENTIFIER.fullmatch(request.run_id):
            raise HTTPException(
                status_code=422,
                detail=(
                    "run_id must contain only letters, numbers, underscores, "
                    "and hyphens."
                ),
            )
        try:
            source_config = resolve_config_path(request.filename)
            config = load_corridor_config(source_config)
        except (OSError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Corridor configuration could not be loaded: {exc}",
            ) from exc
        readiness = assess_corridor_readiness(
            config,
            project_root=root,
            required_path_inputs=PROJECT_SETUP_REQUIRED_PATH_INPUTS,
            required_agent_scripts=PROJECT_SETUP_REQUIRED_AGENT_SCRIPTS,
        )
        if readiness.get("status") != "READY":
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Project Setup readiness must be READY to start.",
                    "report": readiness,
                },
            )
        preparation = config.get("preparation")
        if isinstance(preparation, dict) and preparation.get("required") is True:
            baseline_acceptance = config.get("baseline_acceptance")
            inputs = config.get("inputs")
            if (
                not isinstance(baseline_acceptance, dict)
                or str(baseline_acceptance.get("status", "")).upper()
                not in {"ACCEPTED", "ACCEPTED_BY_USER"}
                or not isinstance(inputs, dict)
            ):
                raise HTTPException(
                    status_code=409,
                    detail="G0 network and input review must be accepted before starting G1-G6.",
                )
            required_paths = {
                "inputs.preparation_manifest": inputs.get("preparation_manifest"),
                "inputs.preparation_acceptance": inputs.get("preparation_acceptance"),
                "baseline_acceptance.acceptance_record": baseline_acceptance.get(
                    "acceptance_record"
                ),
            }
            for label, value in required_paths.items():
                if not isinstance(value, str) or not value.strip():
                    raise HTTPException(
                        status_code=409,
                        detail=f"G0 input {label!r} is required before starting G1-G6.",
                    )
                candidate = Path(value).expanduser()
                if not candidate.is_absolute():
                    candidate = root / candidate
                try:
                    candidate = candidate.resolve(strict=True)
                    candidate.relative_to(root)
                except (OSError, ValueError):
                    raise HTTPException(
                        status_code=409,
                        detail=f"G0 input {label!r} is missing or outside the project root.",
                    )
                if not candidate.is_file():
                    raise HTTPException(
                        status_code=409,
                        detail=f"G0 input {label!r} is not a file.",
                    )

        execution_id = (
            "exec-"
            + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            + "-"
            + uuid.uuid4().hex[:8]
        )
        snapshot, snapshot_bytes = save_snapshot(source_config, execution_id)

        record = {
            "run_id": request.run_id,
            "execution_id": execution_id,
            "corridor_id": config["project"]["id"],
            "config_filename": request.filename,
            "config_snapshot": snapshot.relative_to(root).as_posix(),
            "config_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        jobs[execution_id] = record
        return launch_job(record, "G1-G6", [])

    @router.get("/workflows/jobs")
    def list_workflow_jobs() -> list[dict[str, Any]]:
        return [
            refresh_job(execution_id)
            for execution_id in sorted(
                (
                    job_id
                    for job_id, job in jobs.items()
                    if job.get("operation") not in {"G0_PREPARATION", "G0_ACCEPTANCE"}
                ),
                key=lambda key: jobs[key].get("created_at", ""),
                reverse=True,
            )
        ]

    @router.get("/workflows/jobs/{execution_id}")
    def get_workflow_job(execution_id: str) -> dict[str, Any]:
        return refresh_job(execution_id)

    @router.get("/workflows/{run_id}/{execution_id}/readiness")
    def get_workflow_readiness(
        run_id: str,
        execution_id: str,
    ) -> dict[str, Any]:
        record = selected_job(run_id, execution_id)
        snapshot = check_snapshot(record)
        try:
            config = load_corridor_config(snapshot)
            report = evaluate_full_pipeline_readiness(
                config,
                project_root=root,
                target="workflow_complete",
                run_id=run_id,
                execution_id=execution_id,
            )
        except (OSError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Workflow readiness could not be evaluated: {exc}",
            ) from exc
        return {"report": report}

    @router.post("/workflows/{run_id}/{execution_id}/stages", status_code=202)
    def run_workflow_stage(
        run_id: str,
        execution_id: str,
        request: WorkflowStageRequest,
    ) -> dict[str, Any]:
        if request.auto_open_sumo_gui and request.stage != "G9":
            raise HTTPException(
                status_code=422,
                detail="SUMO-GUI auto-open is available only for G9 production runs.",
            )
        record = selected_job(run_id, execution_id)
        if request.stage == "G9":
            record["auto_open_sumo_gui"] = request.auto_open_sumo_gui
            record["sumo_gui_launch_attempted"] = False
            record["sumo_gui_status"] = (
                "PENDING" if request.auto_open_sumo_gui else "DISABLED"
            )
            record.pop("sumo_gui_message", None)
            record.pop("sumo_gui_config_path", None)
            record.pop("sumo_gui_pid", None)
        return launch_job(
            record,
            request.stage,
            [_STAGE_ARGUMENTS[request.stage]],
        )

    @router.post(
        "/workflows/{run_id}/{execution_id}/acceptances",
        status_code=202,
    )
    def accept_workflow_gate(
        run_id: str,
        execution_id: str,
        request: WorkflowAcceptanceRequest,
    ) -> dict[str, Any]:
        record = selected_job(run_id, execution_id)
        arguments = [f"--resume-{request.gate_id.casefold()}-acceptance"]
        if request.gate_id == "G10":
            if request.accepted_artifact_id or request.accepted_sha256:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "G10 uses separate traffic and scenario artifact "
                        "references, not the generic artifact fields."
                    ),
                )
            pairs = (
                (
                    request.accepted_traffic_artifact_id,
                    request.accepted_traffic_sha256,
                    "--accepted-traffic-artifact-id",
                    "--accepted-traffic-sha256",
                ),
                (
                    request.accepted_scenario_artifact_id,
                    request.accepted_scenario_sha256,
                    "--accepted-scenario-artifact-id",
                    "--accepted-scenario-sha256",
                ),
            )
            for artifact_id, digest, id_argument, hash_argument in pairs:
                if (artifact_id is None) != (digest is None):
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            "Each G10 acceptance requires both an artifact ID "
                            "and its SHA-256."
                        ),
                    )
                if artifact_id is not None and digest is not None:
                    arguments.extend(
                        [id_argument, artifact_id, hash_argument, digest]
                    )
            if not any(
                artifact_id is not None
                for artifact_id, _, _, _ in pairs
            ):
                raise HTTPException(
                    status_code=422,
                    detail="G10 acceptance requires at least one exact artifact.",
                )
        else:
            if (
                not request.accepted_artifact_id
                or not request.accepted_sha256
                or request.accepted_traffic_artifact_id
                or request.accepted_traffic_sha256
                or request.accepted_scenario_artifact_id
                or request.accepted_scenario_sha256
            ):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "This gate requires one exact artifact ID and SHA-256 "
                        "and does not accept G10 artifact fields."
                    ),
                )
            arguments.extend(
                [
                    "--accepted-artifact-id",
                    request.accepted_artifact_id,
                    "--accepted-sha256",
                    request.accepted_sha256,
                ]
            )
        if not request.accepted_by.strip() or not request.acceptance_notes.strip():
            raise HTTPException(
                status_code=422,
                detail="Reviewer and acceptance notes are required.",
            )
        arguments.extend(
            [
                "--accepted-by",
                request.accepted_by,
                "--acceptance-notes",
                request.acceptance_notes,
            ]
        )
        return launch_job(record, f"{request.gate_id}_ACCEPTANCE", arguments)

    return router
