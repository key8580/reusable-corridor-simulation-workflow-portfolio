"""Validate a reusable corridor configuration and generate a run manifest."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from corridor_config import AGENT_SCRIPT_KEYS, enabled_directions, load_corridor_config
from run_manifest import create_run_manifest, write_run_manifest


PROJECT_SETUP_REQUIRED_PATH_INPUTS = (
    "gis_aadt",
    "gis_truck_volume",
    "corridor_sequence",
    "corridor_network",
    "boundary_demand",
    "ramp_inventory",
    "ramp_mapping",
    "interchange_inventory",
)
PROJECT_SETUP_REQUIRED_AGENT_SCRIPTS = AGENT_SCRIPT_KEYS


def run(project_root: Path, config_path: Path, run_id: str) -> dict:
    started = time.monotonic()
    config = load_corridor_config(config_path)
    manifest = create_run_manifest(run_id, config["project"]["id"], "Project Setup Agent")
    manifest["started_at"] = datetime.now(timezone.utc).isoformat()

    missing_inputs = []
    for key in PROJECT_SETUP_REQUIRED_PATH_INPUTS:
        value = config["inputs"].get(key)
        if not value:
            missing_inputs.append(key)
            continue
        path = project_root / value
        if not path.exists():
            missing_inputs.append(value)
    agents = config.get("agents")
    for key in PROJECT_SETUP_REQUIRED_AGENT_SCRIPTS:
        value = agents.get(key) if isinstance(agents, dict) else None
        if not isinstance(value, str) or not value.strip():
            missing_inputs.append(f"agents.{key}")
            continue
        path = (project_root / value).resolve()
        try:
            path.relative_to(project_root.resolve())
        except ValueError:
            missing_inputs.append(f"agents.{key}")
            continue
        if not path.is_file():
            missing_inputs.append(value)

    enabled = enabled_directions(config)
    if missing_inputs:
        manifest["status"] = "FAIL"
        manifest["errors"] = [
            "Missing or absent required input: " + item
            for item in missing_inputs
        ]
    else:
        manifest["status"] = "PASS"
        manifest["warnings"] = []

    manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
    manifest["enabled_directions"] = enabled
    manifest["input_files"] = [str(config_path)]
    manifest["input_files"].extend(
        str(project_root / value)
        for value in config["inputs"].values()
        if isinstance(value, str) and (project_root / value).exists()
    )

    output = project_root / config["outputs"]["runs"] / run_id / "project_setup.json"
    manifest["output_files"] = [str(output)]
    manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
    write_run_manifest(manifest, output)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--run-id", default="20261123_001")
    args = parser.parse_args()

    manifest = run(args.project_root.resolve(), args.config.resolve(), args.run_id)
    print(json.dumps(manifest, indent=2))
    if manifest["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
