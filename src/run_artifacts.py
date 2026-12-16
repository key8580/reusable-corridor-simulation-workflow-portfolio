"""Register and resolve artifacts shared by agents in one run."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from contract_normalization import (
    normalize_artifact_manifest,
    verify_normalized_artifact,
)


ARTIFACTS_FILENAME = "artifacts.json"


def run_directory(
    project_root: str | Path,
    runs_root: str | Path,
    run_id: str,
) -> Path:
    if not run_id or run_id in {".", ".."} or Path(run_id).name != run_id:
        raise ValueError(f"Invalid run ID: {run_id!r}")
    root = Path(project_root).resolve()
    configured_runs = Path(runs_root)
    if not configured_runs.is_absolute():
        configured_runs = root / configured_runs
    return configured_runs.resolve() / run_id


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def register_run_artifacts(
    project_root: str | Path,
    runs_root: str | Path,
    run_id: str,
    producer: str,
    artifacts: dict[str, str | Path],
) -> Path:
    root = Path(project_root).resolve()
    run_path = run_directory(root, runs_root, run_id)
    manifest_path = run_path / ARTIFACTS_FILENAME
    manifest = {
        "schema_version": 1,
        "run_id": run_id,
        "artifacts": {},
    }
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            not isinstance(manifest, dict)
            or manifest.get("schema_version") != 1
            or manifest.get("run_id") != run_id
            or not isinstance(manifest.get("artifacts"), dict)
        ):
            raise ValueError(f"Invalid run artifact manifest: {manifest_path}")

    for name, value in artifacts.items():
        path = Path(value).resolve(strict=True)
        if not path.is_file():
            raise ValueError(f"Run artifact is not a file: {path}")
        if not _is_within(path, run_path):
            raise ValueError(
                f"Run artifact {name!r} is outside run directory "
                f"{run_path}: {path}"
            )
        try:
            stored_path = path.relative_to(root).as_posix()
        except ValueError:
            stored_path = str(path)
        manifest["artifacts"][name] = {
            "path": stored_path,
            "producer": producer,
            "run_id": run_id,
            "scope": "run",
        }

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest_path


def load_run_artifacts(
    project_root: str | Path,
    runs_root: str | Path,
    run_id: str,
    required: Iterable[str] = (),
    optional: Iterable[str] = (),
) -> dict[str, Path]:
    root = Path(project_root).resolve()
    run_path = run_directory(root, runs_root, run_id)
    manifest_path = run_path / ARTIFACTS_FILENAME
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"Run artifact manifest not found for {run_id}: {manifest_path}"
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    normalized = normalize_artifact_manifest(
        manifest,
        expected_run_id=run_id,
        project_root=root,
        runs_root=runs_root,
        indexed_run_root=run_path,
    )
    artifacts = normalized.artifacts
    required_names = list(required)
    missing = [name for name in required_names if name not in artifacts]
    if missing:
        raise ValueError(
            f"Run {run_id} is missing required artifacts: {', '.join(missing)}"
        )

    resolved: dict[str, Path] = {}
    for name in required_names + [
        item for item in optional if item in artifacts and item not in required_names
    ]:
        resolved[name] = verify_normalized_artifact(
            normalized,
            artifacts[name],
        )
    return resolved
