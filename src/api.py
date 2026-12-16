"""Read-only FastAPI service for the local SQLite run registry."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Iterator

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel

from contract_normalization import (
    ArtifactChecksumError,
    ArtifactPathError,
    ContractNormalizationError,
    normalize_artifact_manifest,
    verify_normalized_artifact,
)
from run_registry import open_registry_readonly


DEFAULT_DATABASE = Path(__file__).resolve().parents[1] / "runs" / "runs.db"
ARTIFACTS_FILENAME = "artifacts.json"
PLATFORM_NAME = "I4-AI-Simulation-Assistant"


class ServiceStatus(BaseModel):
    platform: str
    status: str
    database: str


class RunSummary(BaseModel):
    run_id: str
    execution_id: str | None = None
    corridor_id: str | None
    scenario: str | None
    agent_count: int
    passed_agents: int
    failed_agents: int
    conditional_agents: int
    blocked_agents: int
    total_runtime_seconds: float
    started_at: str | None
    completed_at: str | None


class ScenarioSummary(BaseModel):
    scenario: str
    demand_multiplier: float
    duration_seconds: int
    status: str


def create_app(
    database: str | Path | None = None,
    project_root: str | Path | None = None,
) -> FastAPI:
    configured_database = database or os.environ.get(
        "I4_RUNS_DATABASE",
        str(DEFAULT_DATABASE),
    )
    database_path = Path(configured_database).expanduser().resolve()
    root_path = Path(
        project_root or Path(__file__).resolve().parents[1]
    ).expanduser().resolve()
    runs_path = root_path / "runs"
    app = FastAPI(title="I-4 Run Read Service", version="4.3.0")

    def get_indexed_manifest_paths(
        run_id: str,
        connection: sqlite3.Connection,
        execution_id: str | None,
    ) -> tuple[bool, str, list[str], set[str], list[str | None]]:
        rows = connection.execute(
            """
            SELECT execution_id, manifest_path, corridor_id, manifest_json
            FROM runs WHERE run_id=?
            """,
            (run_id,),
        ).fetchall()
        if not rows:
            return False, "", [], set(), []
        available_executions = {row["execution_id"] or "" for row in rows}
        if execution_id is None:
            if len(available_executions) > 1:
                raise HTTPException(
                    status_code=409,
                    detail="Run ID maps to multiple executions; specify execution_id",
                )
            selected_execution_id = next(iter(available_executions))
        else:
            selected_execution_id = execution_id
            if selected_execution_id not in available_executions:
                return False, selected_execution_id, [], set(), []
        selected_rows = [
            row
            for row in rows
            if (row["execution_id"] or "") == selected_execution_id
        ]
        manifest_paths = [
            row["manifest_path"]
            for row in selected_rows
            if isinstance(row["manifest_path"], str) and row["manifest_path"]
        ]
        corridor_ids = {
            row["corridor_id"]
            for row in selected_rows
            if isinstance(row["corridor_id"], str) and row["corridor_id"].strip()
        }
        manifests = [
            row["manifest_json"] if isinstance(row["manifest_json"], str) else None
            for row in selected_rows
        ]
        return (
            bool(selected_rows),
            selected_execution_id,
            manifest_paths,
            corridor_ids,
            manifests,
        )

    def select_execution_id(
        run_id: str,
        execution_id: str | None,
        connection: sqlite3.Connection,
    ) -> str:
        rows = connection.execute(
            "SELECT DISTINCT execution_id FROM runs WHERE run_id=?",
            (run_id,),
        ).fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="Run not found")
        available = {row["execution_id"] or "" for row in rows}
        if execution_id is None:
            if len(available) > 1:
                raise HTTPException(
                    status_code=409,
                    detail="Run ID maps to multiple executions; specify execution_id",
                )
            return next(iter(available))
        if execution_id not in available:
            raise HTTPException(status_code=404, detail="Execution not found")
        return execution_id

    def validate_v2_agent_lineage(
        manifests: list[str | None],
        *,
        run_id: str,
        corridor_id: str,
        workflow_id: str,
        execution_id: str,
        allow_incomplete_identity: bool = False,
    ) -> bool:
        if not manifests:
            if allow_incomplete_identity:
                return False
            raise HTTPException(
                status_code=500,
                detail="Indexed agent manifest identity is unavailable",
            )
        identity_verified = True
        for manifest_json in manifests:
            if manifest_json is None:
                if allow_incomplete_identity:
                    identity_verified = False
                    continue
                raise HTTPException(
                    status_code=500,
                    detail="Indexed agent manifest identity is unavailable",
                )
            try:
                indexed_manifest = json.loads(manifest_json)
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored agent manifest is invalid",
                ) from exc
            if (
                not isinstance(indexed_manifest, dict)
                or type(indexed_manifest.get("schema_version")) is not int
                or indexed_manifest.get("schema_version") != 1
                or not all(
                    isinstance(indexed_manifest.get(field), str)
                    and indexed_manifest[field].strip()
                    for field in (
                        "run_id",
                        "corridor_id",
                        "workflow_id",
                        "execution_id",
                    )
                )
            ):
                if allow_incomplete_identity:
                    identity_verified = False
                    continue
                raise HTTPException(
                    status_code=500,
                    detail="Indexed agent manifest identity is unavailable",
                )
            if (
                indexed_manifest["run_id"] != run_id
                or indexed_manifest["corridor_id"] != corridor_id
                or indexed_manifest["workflow_id"] != workflow_id
                or indexed_manifest["execution_id"] != execution_id
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Run artifact manifest identity does not match "
                        "indexed agent manifests"
                    ),
                )
        return identity_verified

    def resolve_run_directory(
        run_id: str,
        manifest_paths: list[str],
    ) -> Path:
        resolved_runs_path = runs_path.resolve()
        indexed_directories = set()
        try:
            direct_run_directory = (resolved_runs_path / run_id).resolve(
                strict=True
            )
            direct_run_directory.relative_to(resolved_runs_path)
        except FileNotFoundError:
            direct_run_directory = None
        except ValueError as exc:
            raise HTTPException(
                status_code=500,
                detail="Run artifact directory is invalid",
            ) from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(
                status_code=500,
                detail="Run artifact directory is unavailable",
            ) from exc

        for manifest_value in manifest_paths:
            manifest_path = Path(manifest_value)
            if not manifest_path.is_absolute():
                manifest_path = root_path / manifest_path
            try:
                resolved_manifest_path = manifest_path.resolve(strict=True)
                relative_manifest_path = resolved_manifest_path.relative_to(
                    resolved_runs_path
                )
            except FileNotFoundError:
                continue
            except ValueError as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored agent manifest path is invalid",
                ) from exc
            except (OSError, RuntimeError) as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored agent manifest path is unavailable",
                ) from exc

            if relative_manifest_path.parts:
                indexed_directory = (
                    resolved_runs_path / relative_manifest_path.parts[0]
                ).resolve()
                try:
                    indexed_directory.relative_to(resolved_runs_path)
                except ValueError as exc:
                    raise HTTPException(
                        status_code=500,
                        detail="Stored agent manifest path is invalid",
                    ) from exc
                if indexed_directory.is_dir():
                    indexed_directories.add(indexed_directory)

        if len(indexed_directories) > 1:
            raise HTTPException(
                status_code=409,
                detail="Run ID maps to multiple artifact directories",
            )
        if indexed_directories:
            return next(iter(indexed_directories))
        if direct_run_directory is None or not direct_run_directory.is_dir():
            raise HTTPException(
                status_code=404,
                detail="Run artifacts not found",
            )
        return direct_run_directory

    def resolve_artifact_manifest(
        run_directory: Path,
        manifest_paths: list[str],
    ) -> Path:
        resolved_run_directory = run_directory.resolve(strict=True)
        root_manifest_path = resolved_run_directory / ARTIFACTS_FILENAME
        if root_manifest_path.is_file():
            try:
                resolved_root_manifest = root_manifest_path.resolve(strict=True)
                resolved_root_manifest.relative_to(resolved_run_directory)
            except FileNotFoundError as exc:
                raise HTTPException(
                    status_code=404,
                    detail="Run artifact manifest not found",
                ) from exc
            except ValueError as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Run artifact manifest is invalid",
                ) from exc
            except (OSError, RuntimeError) as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Run artifact manifest is unavailable",
                ) from exc
            return resolved_root_manifest

        nested_manifests = set()
        for manifest_value in manifest_paths:
            manifest_path = Path(manifest_value)
            if not manifest_path.is_absolute():
                manifest_path = root_path / manifest_path
            try:
                resolved_manifest_path = manifest_path.resolve(strict=True)
                resolved_manifest_path.relative_to(resolved_run_directory)
            except FileNotFoundError:
                continue
            except ValueError as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored agent manifest path is invalid",
                ) from exc
            except (OSError, RuntimeError) as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored agent manifest path is unavailable",
                ) from exc

            directory = resolved_manifest_path.parent
            while True:
                try:
                    directory.relative_to(resolved_run_directory)
                except ValueError:
                    break
                candidate = directory / ARTIFACTS_FILENAME
                if candidate.is_file():
                    try:
                        resolved_candidate = candidate.resolve(strict=True)
                        resolved_candidate.relative_to(resolved_run_directory)
                    except FileNotFoundError:
                        resolved_candidate = None
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=500,
                            detail="Run artifact manifest is invalid",
                        ) from exc
                    except (OSError, RuntimeError) as exc:
                        raise HTTPException(
                            status_code=500,
                            detail="Run artifact manifest is unavailable",
                        ) from exc
                    if resolved_candidate is not None:
                        nested_manifests.add(resolved_candidate)
                if directory == resolved_run_directory:
                    break
                directory = directory.parent

        if not nested_manifests:
            raise HTTPException(
                status_code=404,
                detail="Run artifact manifest not found",
            )
        if len(nested_manifests) > 1:
            raise HTTPException(
                status_code=409,
                detail="Run ID maps to multiple artifact manifests",
            )
        return next(iter(nested_manifests))

    def get_connection() -> Iterator[sqlite3.Connection]:
        try:
            connection = open_registry_readonly(database_path)
            connection.execute("SELECT 1 FROM runs LIMIT 0")
            connection.execute("SELECT execution_id FROM runs LIMIT 0")
            connection.execute("SELECT 1 FROM run_summary LIMIT 0")
            connection.execute("SELECT execution_id FROM run_summary LIMIT 0")
            connection.execute("SELECT 1 FROM scenarios LIMIT 0")
            connection.execute("SELECT execution_id FROM scenarios LIMIT 0")
        except (OSError, sqlite3.Error) as exc:
            if "connection" in locals():
                connection.close()
            raise HTTPException(
                status_code=503,
                detail="Run registry database is unavailable",
            ) from exc
        try:
            yield connection
        finally:
            connection.close()

    @app.get("/status", response_model=ServiceStatus)
    def get_status(
        connection: sqlite3.Connection = Depends(get_connection),
    ) -> ServiceStatus:
        connection.execute("SELECT 1").fetchone()
        return ServiceStatus(
            platform=PLATFORM_NAME,
            status="running",
            database="connected",
        )

    @app.get("/runs", response_model=list[RunSummary])
    def get_runs(
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        connection: sqlite3.Connection = Depends(get_connection),
    ) -> list[RunSummary]:
        rows = connection.execute(
            """
            SELECT run_id, NULLIF(execution_id, '') AS execution_id,
                   corridor_id, scenario, agent_count, passed_agents,
                   failed_agents, conditional_agents, blocked_agents,
                   total_runtime_seconds, started_at, completed_at
            FROM run_summary
            ORDER BY started_at DESC, run_id
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
        return [RunSummary(**dict(row)) for row in rows]

    @app.get("/runs/{run_id}", response_model=RunSummary)
    def get_run(
        run_id: str,
        execution_id: str | None = Query(default=None),
        connection: sqlite3.Connection = Depends(get_connection),
    ) -> RunSummary:
        selected_execution_id = select_execution_id(
            run_id, execution_id, connection
        )
        rows = connection.execute(
            """
            SELECT run_id, NULLIF(execution_id, '') AS execution_id,
                   corridor_id, scenario, agent_count, passed_agents,
                   failed_agents, conditional_agents, blocked_agents,
                   total_runtime_seconds, started_at, completed_at
            FROM run_summary
            WHERE run_id=? AND execution_id=?
            """,
            (run_id, selected_execution_id),
        ).fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="Run not found")
        if len(rows) > 1:
            raise HTTPException(
                status_code=409,
                detail="Run ID maps to multiple summary groups",
            )
        return RunSummary(**dict(rows[0]))

    @app.get("/runs/{run_id}/agents", response_model=list[dict])
    def get_run_agents(
        run_id: str,
        execution_id: str | None = Query(default=None),
        connection: sqlite3.Connection = Depends(get_connection),
    ) -> list[dict]:
        selected_execution_id = select_execution_id(
            run_id, execution_id, connection
        )
        rows = connection.execute(
            """
            SELECT manifest_json
            FROM runs
            WHERE run_id=? AND execution_id=?
            ORDER BY agent
            """,
            (run_id, selected_execution_id),
        ).fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="Run not found")
        manifests = []
        for row in rows:
            try:
                manifest = json.loads(row["manifest_json"])
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored agent manifest is invalid",
                ) from exc
            if not isinstance(manifest, dict):
                raise HTTPException(
                    status_code=500,
                    detail="Stored agent manifest is invalid",
                )
            manifests.append(manifest)
        return manifests

    @app.get("/runs/{run_id}/lineage")
    def get_run_lineage(
        run_id: str,
        execution_id: str | None = Query(default=None),
        connection: sqlite3.Connection = Depends(get_connection),
    ) -> dict:
        (
            run_exists,
            selected_execution_id,
            manifest_paths,
            corridor_ids,
            indexed_manifests,
        ) = get_indexed_manifest_paths(run_id, connection, execution_id)
        if not run_exists:
            raise HTTPException(status_code=404, detail="Run not found")
        if len(corridor_ids) > 1:
            raise HTTPException(
                status_code=409,
                detail="Run ID maps to multiple corridors",
            )
        if (
            run_id in {"", ".", ".."}
            or Path(run_id).is_absolute()
            or Path(run_id).name != run_id
        ):
            raise HTTPException(status_code=400, detail="Invalid run ID")

        run_directory = resolve_run_directory(run_id, manifest_paths)
        manifest_path = resolve_artifact_manifest(run_directory, manifest_paths)
        try:
            manifest_json = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact manifest is invalid",
            ) from exc

        try:
            normalized = normalize_artifact_manifest(
                manifest_json,
                expected_run_id=run_id,
                project_root=root_path,
                runs_root=runs_path,
                indexed_run_root=(
                    manifest_path.parent
                    if isinstance(manifest_json, dict)
                    and manifest_json.get("schema_version") == 2
                    else run_directory
                ),
                indexed_corridor_id=(
                    next(iter(corridor_ids)) if corridor_ids else None
                ),
            )
        except ArtifactPathError as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact path is invalid",
            ) from exc
        except ContractNormalizationError as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact manifest is invalid",
            ) from exc

        identity_verified = False
        if normalized.source_schema_version == 2:
            if normalized.corridor_id is None:
                identity_verified = False
            else:
                identity_verified = validate_v2_agent_lineage(
                    indexed_manifests,
                    run_id=normalized.run_id,
                    corridor_id=normalized.corridor_id,
                    workflow_id=normalized.workflow_id or "",
                    execution_id=normalized.execution_id or "",
                    allow_incomplete_identity=True,
                )
            if normalized.execution_id != selected_execution_id:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Run artifact manifest does not match the selected execution"
                    ),
                )

        names_by_id = {
            artifact.artifact_id: name
            for name, artifact in normalized.artifacts.items()
            if artifact.artifact_id is not None
        }
        artifact_records = []
        acceptance_records = []
        has_unverified_artifact = False
        for name, artifact in normalized.artifacts.items():
            try:
                artifact_path = artifact.path.resolve(strict=True)
                artifact_path.relative_to(normalized.run_root)
                if not artifact_path.is_file():
                    raise FileNotFoundError(artifact_path)
                if artifact.sha256 is not None:
                    verified_path = verify_normalized_artifact(normalized, artifact)
                    checksum_status = "VERIFIED"
                else:
                    verified_path = artifact_path
                    checksum_status = "NOT_RECORDED_LEGACY"
            except FileNotFoundError as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored run artifact is unavailable",
                ) from exc
            except (OSError, RuntimeError) as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored run artifact is unavailable",
                ) from exc
            except ArtifactPathError as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored run artifact path is invalid",
                ) from exc
            except ArtifactChecksumError as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored run artifact checksum does not match manifest",
                ) from exc
            except ValueError as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored run artifact path is invalid",
                ) from exc

            if checksum_status != "VERIFIED":
                has_unverified_artifact = True
            relative_path = verified_path.relative_to(root_path).as_posix()
            input_records = [
                {
                    "artifact_id": input_id,
                    "name": (
                        names_by_id.get(input_id)
                        if isinstance(input_id, str)
                        else None
                    ),
                    "resolved": (
                        isinstance(input_id, str) and input_id in names_by_id
                    ),
                }
                for input_id in artifact.inputs
            ]
            record = {
                "name": name,
                "artifact_id": artifact.artifact_id,
                "path": relative_path,
                "producer": artifact.producer,
                "media_type": artifact.media_type,
                "sha256": artifact.sha256,
                "checksum_status": checksum_status,
                "scope_inferred": artifact.scope_inferred,
                "inputs": input_records,
                "acceptance_decisions": [],
            }

            if "acceptance" in name.casefold() and verified_path.suffix.casefold() == ".json":
                try:
                    decision_payload = json.loads(
                        verified_path.read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError) as exc:
                    raise HTTPException(
                        status_code=500,
                        detail="Stored acceptance artifact is invalid",
                    ) from exc
                if isinstance(decision_payload, dict):
                    decisions = decision_payload.get("decisions")
                    if isinstance(decisions, list):
                        record["acceptance_decisions"] = [
                            decision
                            for decision in decisions
                            if isinstance(decision, dict)
                        ]
                    acceptance_records.append(
                        {
                            "artifact_name": name,
                            "artifact_id": artifact.artifact_id,
                            "sha256": artifact.sha256,
                            "path": relative_path,
                            "decisions": record["acceptance_decisions"],
                            "legacy_payload": (
                                decision_payload
                                if not isinstance(decisions, list)
                                else None
                            ),
                        }
                    )
            artifact_records.append(record)

        agents = []
        for manifest_value in indexed_manifests:
            if manifest_value is None:
                agents.append(
                    {
                        "agent": "Indexed agent manifest unavailable",
                        "stage": None,
                        "status": "UNVERIFIED",
                        "started_at": None,
                        "completed_at": None,
                        "inputs": [],
                        "outputs": [],
                        "warnings": [],
                        "errors": ["Indexed manifest body is unavailable."],
                    }
                )
                continue
            try:
                agent_manifest = json.loads(manifest_value)
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Stored agent manifest is invalid",
                ) from exc
            if not isinstance(agent_manifest, dict):
                raise HTTPException(
                    status_code=500,
                    detail="Stored agent manifest is invalid",
                )
            agents.append(
                {
                    "agent": agent_manifest.get("agent"),
                    "stage": agent_manifest.get("stage"),
                    "status": agent_manifest.get("status"),
                    "started_at": agent_manifest.get("started_at"),
                    "completed_at": agent_manifest.get("completed_at"),
                    "inputs": agent_manifest.get("inputs", []),
                    "outputs": agent_manifest.get("outputs", []),
                    "warnings": agent_manifest.get("warnings", []),
                    "errors": agent_manifest.get("errors", []),
                }
            )

        return {
            "identity": {
                "workflow_id": normalized.workflow_id,
                "execution_id": (
                    normalized.execution_id or selected_execution_id or None
                ),
                "run_id": normalized.run_id,
                "corridor_id": normalized.corridor_id,
                "run_root": normalized.run_root.relative_to(root_path).as_posix(),
                "schema_version": normalized.source_schema_version,
            },
            "lineage_status": (
                "LEGACY_UNVERIFIED"
                if normalized.source_schema_version == 1
                else (
                    "PARTIALLY_VERIFIED"
                    if has_unverified_artifact or not identity_verified
                    else "VERIFIED"
                )
            ),
            "identity_verification_status": (
                "VERIFIED"
                if identity_verified
                else (
                    "UNAVAILABLE"
                    if normalized.source_schema_version == 2
                    else "LEGACY_UNAVAILABLE"
                )
            ),
            "agents": agents,
            "artifacts": artifact_records,
            "acceptances": acceptance_records,
        }

    @app.get("/runs/{run_id}/artifacts/{artifact_name}")
    def get_run_artifact(
        run_id: str,
        artifact_name: str,
        execution_id: str | None = Query(default=None),
        connection: sqlite3.Connection = Depends(get_connection),
    ):
        (
            run_exists,
            selected_execution_id,
            manifest_paths,
            corridor_ids,
            indexed_manifests,
        ) = get_indexed_manifest_paths(run_id, connection, execution_id)
        if not run_exists:
            raise HTTPException(status_code=404, detail="Run not found")
        if len(corridor_ids) > 1:
            raise HTTPException(
                status_code=409,
                detail="Run ID maps to multiple corridors",
            )
        if (
            run_id in {"", ".", ".."}
            or Path(run_id).is_absolute()
            or Path(run_id).name != run_id
        ):
            raise HTTPException(status_code=400, detail="Invalid run ID")

        run_directory = resolve_run_directory(run_id, manifest_paths)
        manifest_path = resolve_artifact_manifest(run_directory, manifest_paths)

        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact manifest is invalid",
            ) from exc

        try:
            normalized = normalize_artifact_manifest(
                manifest,
                expected_run_id=run_id,
                project_root=root_path,
                runs_root=runs_path,
                indexed_run_root=(
                    manifest_path.parent
                    if isinstance(manifest, dict)
                    and manifest.get("schema_version") == 2
                    else run_directory
                ),
                indexed_corridor_id=(
                    next(iter(corridor_ids)) if corridor_ids else None
                ),
            )
        except ArtifactPathError as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact path is invalid",
            ) from exc
        except ContractNormalizationError as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact manifest is invalid",
            ) from exc
        if normalized.source_schema_version == 2:
            if normalized.corridor_id is None:
                raise HTTPException(
                    status_code=500,
                    detail="Indexed agent manifest identity is unavailable",
                )
            if normalized.execution_id != selected_execution_id:
                raise HTTPException(
                    status_code=409,
                    detail="Run artifact manifest does not match the selected execution",
                )
            validate_v2_agent_lineage(
                indexed_manifests,
                run_id=normalized.run_id,
                corridor_id=normalized.corridor_id,
                workflow_id=normalized.workflow_id or "",
                execution_id=normalized.execution_id or "",
            )

        artifact = normalized.artifacts.get(artifact_name)
        if artifact is None:
            raise HTTPException(status_code=404, detail="Run artifact not found")
        try:
            if artifact.path.suffix.casefold() != ".json":
                raise HTTPException(
                    status_code=415,
                    detail="Only JSON artifacts can be retrieved",
                )
            artifact_path = verify_normalized_artifact(normalized, artifact)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact is unavailable",
            ) from exc
        except ArtifactPathError as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact path is invalid",
            ) from exc
        except ArtifactChecksumError as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact checksum does not match manifest",
            ) from exc

        try:
            return json.loads(artifact_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact is unavailable",
            ) from exc
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=500,
                detail="Stored run artifact is invalid JSON",
            ) from exc

    @app.get(
        "/runs/{run_id}/scenarios",
        response_model=list[ScenarioSummary],
    )
    def get_run_scenarios(
        run_id: str,
        execution_id: str | None = Query(default=None),
        connection: sqlite3.Connection = Depends(get_connection),
    ) -> list[ScenarioSummary]:
        selected_execution_id = select_execution_id(
            run_id, execution_id, connection
        )
        rows = connection.execute(
            """
            SELECT scenario_name AS scenario, demand_multiplier,
                   duration_seconds, status
            FROM scenarios
            WHERE run_id=? AND execution_id=?
            ORDER BY demand_multiplier, scenario_name
            """,
            (run_id, selected_execution_id),
        ).fetchall()
        return [ScenarioSummary(**dict(row)) for row in rows]

    return app


app = create_app()


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
