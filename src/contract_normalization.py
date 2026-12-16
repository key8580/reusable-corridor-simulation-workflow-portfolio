"""Normalize run artifact manifests for legacy and current contract readers."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any


class ContractNormalizationError(ValueError):
    """A manifest cannot be interpreted under a supported contract version."""


class ArtifactPathError(ContractNormalizationError):
    """An artifact path is invalid or escapes its declared run directory."""


class ArtifactChecksumError(ContractNormalizationError):
    """An artifact's stored bytes do not match its declared checksum."""


@dataclass(frozen=True)
class NormalizedArtifact:
    name: str
    artifact_id: str | None
    path: Path
    producer: str | None
    media_type: str | None
    sha256: str | None
    scope_inferred: bool
    inputs: tuple[Any, ...]


@dataclass(frozen=True)
class NormalizedArtifactManifest:
    source_schema_version: int
    workflow_id: str | None
    execution_id: str | None
    run_id: str
    corridor_id: str | None
    run_root: Path
    artifacts: dict[str, NormalizedArtifact]


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def _non_empty_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractNormalizationError(
            f"Artifact manifest field {field!r} must be a non-empty string"
        )
    return value


def _validate_run_id(run_id: Any) -> str:
    value = _non_empty_string(run_id, "run_id")
    if (
        value in {".", ".."}
        or "/" in value
        or "\\" in value
        or PureWindowsPath(value).drive
    ):
        raise ContractNormalizationError(f"Invalid run ID: {value!r}")
    return value


def _resolve_run_root(
    *,
    runs_root: Path,
    indexed_run_root: str | Path,
) -> Path:
    try:
        resolved_root = Path(indexed_run_root).resolve(strict=True)
        resolved_runs_root = runs_root.resolve(strict=True)
        resolved_root.relative_to(resolved_runs_root)
    except FileNotFoundError as exc:
        raise ArtifactPathError(
            f"Indexed run directory does not exist: {indexed_run_root}"
        ) from exc
    except ValueError as exc:
        raise ArtifactPathError(
            f"Indexed run directory is outside the configured runs root: "
            f"{indexed_run_root}"
        ) from exc
    except (OSError, RuntimeError) as exc:
        raise ArtifactPathError(
            f"Indexed run directory is unavailable: {indexed_run_root}"
        ) from exc

    if not resolved_root.is_dir():
        raise ArtifactPathError(
            f"Indexed run directory is not a directory: {resolved_root}"
        )
    return resolved_root


def _resolve_declared_run_root(
    value: Any,
    *,
    project_root: Path,
    runs_root: Path,
    indexed_run_root: Path,
) -> None:
    run_root_value = _non_empty_string(value, "run_root")
    if "\\" in run_root_value:
        raise ArtifactPathError("run_root must use forward slashes")
    posix_path = PurePosixPath(run_root_value)
    if (
        posix_path.is_absolute()
        or PureWindowsPath(run_root_value).drive
        or any(part in {"", ".", ".."} for part in run_root_value.split("/"))
    ):
        raise ArtifactPathError(f"Invalid project-relative run_root: {value!r}")

    try:
        declared_root = project_root.joinpath(*posix_path.parts).resolve()
        declared_root.relative_to(runs_root.resolve())
        declared_root.relative_to(indexed_run_root)
        indexed_run_root.relative_to(declared_root)
    except ValueError as exc:
        raise ArtifactPathError(
            "Declared run_root does not match the indexed run directory"
        ) from exc
    except (OSError, RuntimeError) as exc:
        raise ArtifactPathError(f"Declared run_root is unavailable: {value!r}") from exc


def _resolve_legacy_artifact_path(
    value: Any,
    *,
    project_root: Path,
    run_root: Path,
    name: str,
) -> Path:
    path_value = _non_empty_string(value, f"artifacts.{name}.path")
    path = Path(path_value)
    if not path.is_absolute():
        path = project_root / path
    try:
        resolved_path = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ArtifactPathError(
            f"Run artifact {name!r} path is unavailable: {path}"
        ) from exc
    if not _is_within(resolved_path, run_root):
        raise ArtifactPathError(
            f"Run artifact {name!r} is outside run directory "
            f"{run_root}: {resolved_path}"
        )
    return resolved_path


def _resolve_v2_artifact_path(
    value: Any,
    *,
    run_root: Path,
    name: str,
) -> Path:
    path_value = _non_empty_string(value, f"artifacts.{name}.path")
    posix_path = PurePosixPath(path_value)
    if (
        "\\" in path_value
        or posix_path.is_absolute()
        or PureWindowsPath(path_value).drive
        or any(part in {"", ".", ".."} for part in path_value.split("/"))
    ):
        raise ArtifactPathError(
            f"Run artifact {name!r} path must be relative to run_root "
            "and use forward slashes"
        )
    try:
        resolved_path = run_root.joinpath(*posix_path.parts).resolve()
    except (OSError, RuntimeError) as exc:
        raise ArtifactPathError(
            f"Run artifact {name!r} path is unavailable: {path_value}"
        ) from exc
    if not _is_within(resolved_path, run_root):
        raise ArtifactPathError(
            f"Run artifact {name!r} is outside run directory "
            f"{run_root}: {resolved_path}"
        )
    return resolved_path


def _optional_string(
    entry: dict[str, Any],
    field: str,
    *,
    artifact_name: str,
) -> str | None:
    if field not in entry:
        return None
    value = entry[field]
    if not isinstance(value, str) or not value.strip():
        raise ContractNormalizationError(
            f"Run artifact {artifact_name!r} has invalid {field}"
        )
    return value


def _validate_sha256(value: str | None, *, artifact_name: str) -> None:
    if value is not None and re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
        raise ContractNormalizationError(
            f"Run artifact {artifact_name!r} has invalid sha256"
        )


def normalize_artifact_manifest(
    manifest: Any,
    *,
    expected_run_id: str,
    project_root: str | Path,
    runs_root: str | Path,
    indexed_run_root: str | Path,
    indexed_corridor_id: str | None = None,
) -> NormalizedArtifactManifest:
    """Build a read model without rewriting or fabricating legacy identifiers."""
    root = Path(project_root).resolve()
    configured_runs_root = Path(runs_root)
    if not configured_runs_root.is_absolute():
        configured_runs_root = root / configured_runs_root
    configured_runs_root = configured_runs_root.resolve()
    run_root = _resolve_run_root(
        runs_root=configured_runs_root,
        indexed_run_root=indexed_run_root,
    )
    expected_id = _validate_run_id(expected_run_id)

    if not isinstance(manifest, dict):
        raise ContractNormalizationError("Run artifact manifest must be an object")
    schema_version = manifest.get("schema_version")
    if type(schema_version) is not int or schema_version not in {1, 2}:
        raise ContractNormalizationError(
            f"Unsupported run artifact manifest schema_version: "
            f"{schema_version!r}"
        )
    manifest_run_id = _validate_run_id(manifest.get("run_id"))
    if manifest_run_id != expected_id:
        raise ContractNormalizationError(
            f"Run artifact manifest run_id {manifest_run_id!r} does not match "
            f"indexed run_id {expected_id!r}"
        )

    workflow_id = None
    execution_id = None
    corridor_id = indexed_corridor_id
    if schema_version == 2:
        workflow_id = _non_empty_string(manifest.get("workflow_id"), "workflow_id")
        execution_id = _non_empty_string(
            manifest.get("execution_id"),
            "execution_id",
        )
        corridor_id = _non_empty_string(manifest.get("corridor_id"), "corridor_id")
        if indexed_corridor_id is not None and corridor_id != indexed_corridor_id:
            raise ContractNormalizationError(
                "Run artifact manifest corridor_id does not match indexed run"
            )
        _resolve_declared_run_root(
            manifest.get("run_root"),
            project_root=root,
            runs_root=configured_runs_root,
            indexed_run_root=run_root,
        )
    elif "run_root" in manifest:
        _resolve_declared_run_root(
            manifest["run_root"],
            project_root=root,
            runs_root=configured_runs_root,
            indexed_run_root=run_root,
        )

    entries = manifest.get("artifacts")
    if not isinstance(entries, dict):
        raise ContractNormalizationError(
            "Run artifact manifest field 'artifacts' must be an object"
        )

    normalized_artifacts: dict[str, NormalizedArtifact] = {}
    artifact_ids: set[str] = set()
    for name, entry in entries.items():
        if not isinstance(name, str) or not name.strip():
            raise ContractNormalizationError(
                "Run artifact names must be non-empty strings"
            )
        if not isinstance(entry, dict):
            raise ContractNormalizationError(
                f"Invalid {name!r} artifact entry in run manifest"
            )

        entry_run_id = entry.get("run_id")
        if entry_run_id is not None and entry_run_id != expected_id:
            raise ContractNormalizationError(
                f"Run artifact {name!r} has invalid run scope"
            )
        if "scope" in entry and entry["scope"] != "run":
            raise ContractNormalizationError(
                f"Run artifact {name!r} has invalid run scope"
            )

        if schema_version == 1:
            artifact_path = _resolve_legacy_artifact_path(
                entry.get("path"),
                project_root=root,
                run_root=run_root,
                name=name,
            )
        else:
            artifact_path = _resolve_v2_artifact_path(
                entry.get("path"),
                run_root=run_root,
                name=name,
            )

        artifact_id = _optional_string(
            entry,
            "artifact_id",
            artifact_name=name,
        )
        producer = _optional_string(entry, "producer", artifact_name=name)
        media_type = _optional_string(entry, "media_type", artifact_name=name)
        sha256 = _optional_string(entry, "sha256", artifact_name=name)
        _validate_sha256(sha256, artifact_name=name)
        if schema_version == 2 and any(
            value is None for value in (artifact_id, producer, media_type, sha256)
        ):
            raise ContractNormalizationError(
                f"Run artifact {name!r} is missing required v2 metadata"
            )
        if schema_version == 2 and entry.get("scope") != "run":
            raise ContractNormalizationError(
                f"Run artifact {name!r} is missing required run scope"
            )
        if artifact_id is not None:
            if artifact_id in artifact_ids:
                raise ContractNormalizationError(
                    f"Run artifact manifest repeats artifact_id {artifact_id!r}"
                )
            artifact_ids.add(artifact_id)
        inputs = entry.get("inputs", [])
        if not isinstance(inputs, list):
            raise ContractNormalizationError(
                f"Run artifact {name!r} has invalid inputs"
            )
        if schema_version == 2 and any(
            not isinstance(value, str) or not value.strip()
            for value in inputs
        ):
            raise ContractNormalizationError(
                f"Run artifact {name!r} has invalid v2 input artifact IDs"
            )

        normalized_artifacts[name] = NormalizedArtifact(
            name=name,
            artifact_id=artifact_id,
            path=artifact_path,
            producer=producer,
            media_type=media_type,
            sha256=sha256,
            scope_inferred=schema_version == 1 and "scope" not in entry,
            inputs=tuple(inputs),
        )

    return NormalizedArtifactManifest(
        source_schema_version=schema_version,
        workflow_id=workflow_id,
        execution_id=execution_id,
        run_id=expected_id,
        corridor_id=corridor_id,
        run_root=run_root,
        artifacts=normalized_artifacts,
    )


def verify_normalized_artifact(
    manifest: NormalizedArtifactManifest,
    artifact: NormalizedArtifact,
) -> Path:
    """Verify the selected artifact exists and, when available, matches SHA-256."""
    try:
        path = artifact.path.resolve(strict=True)
        path.relative_to(manifest.run_root)
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"Run artifact {artifact.name!r} not found for "
            f"{manifest.run_id}: {artifact.path}"
        ) from exc
    except ValueError as exc:
        raise ArtifactPathError(
            f"Run artifact {artifact.name!r} is outside run directory "
            f"{manifest.run_root}: {artifact.path}"
        ) from exc
    except (OSError, RuntimeError) as exc:
        raise ArtifactPathError(
            f"Run artifact {artifact.name!r} is unavailable: {artifact.path}"
        ) from exc
    if not path.is_file():
        raise FileNotFoundError(
            f"Run artifact {artifact.name!r} not found for "
            f"{manifest.run_id}: {path}"
        )

    if artifact.sha256 is not None:
        digest = hashlib.sha256()
        try:
            with path.open("rb") as artifact_file:
                for chunk in iter(lambda: artifact_file.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as exc:
            raise FileNotFoundError(
                f"Run artifact {artifact.name!r} is unavailable: {path}"
            ) from exc
        if digest.hexdigest().casefold() != artifact.sha256.casefold():
            raise ArtifactChecksumError(
                f"Run artifact {artifact.name!r} checksum does not match manifest"
            )
    return path
