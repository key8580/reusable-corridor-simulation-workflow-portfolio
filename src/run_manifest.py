"""Create standardized run manifests for reusable corridor agents."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def create_run_manifest(
    run_id: str,
    corridor_id: str,
    agent: str,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "corridor_id": corridor_id,
        "agent": agent,
        "status": "PENDING",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "completed_at": None,
        "runtime_seconds": None,
        "input_files": [],
        "output_files": [],
        "outputs": [],
        "warnings": [],
        "accepted_shortfalls": {},
        "errors": [],
    }


def write_run_manifest(
    manifest: dict[str, Any],
    output: str | Path,
) -> Path:
    path = Path(output)
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest["outputs"] = list(manifest.get("output_files", []))
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return path
