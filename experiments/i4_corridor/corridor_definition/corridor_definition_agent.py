"""Validate and save a configured freeway corridor definition from AADT data."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import geopandas as gpd

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from corridor_config import enabled_directions, load_corridor_config
from run_manifest import create_run_manifest, write_run_manifest


def _roadway_ids(definition: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for boundary in definition["directional_boundaries"].values():
        for value in boundary["origin_numbers"], boundary["destination_numbers"]:
            for item in value.split(";"):
                ids.add(item.split("(", 1)[0].strip())
    return ids


def validate_boundary(
    definition_path: Path, aadt_path: Path, output_path: Path
) -> dict[str, Any]:
    definition = json.loads(definition_path.read_text(encoding="utf-8"))
    aadt = gpd.read_file(aadt_path)
    if "ROADWAY" not in aadt.columns:
        raise ValueError("aadt.shp is missing the required ROADWAY field")

    available = {
        str(value).strip()
        for value in aadt["ROADWAY"].dropna().unique()
    }
    requested = _roadway_ids(definition)
    missing = sorted(requested - available)
    if missing:
        raise ValueError(
            "Boundary roadway IDs were not found in aadt.shp: "
            + ", ".join(missing)
        )

    ramp_ids = requested - {"75280000"}
    definition["status"] = "validated"
    definition["source"] = {
        "dataset": "aadt.shp",
        "path": str(aadt_path),
        "validated_records": {
            "unique_specified_ramps_found": len(ramp_ids),
            "shared_mainline_boundary_found": "75280000" in available,
            "roadway_field": "ROADWAY",
            "fid_reference": "FID values supplied with the boundary definition",
        },
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(definition, indent=2) + "\n", encoding="utf-8"
    )
    return definition


def validate_configured_boundary(
    project_root: Path,
    config_path: Path,
    aadt_path: Path,
    output_path: Path,
    run_id: str,
) -> dict[str, Any]:
    started = time.monotonic()
    config = load_corridor_config(config_path)
    manifest = create_run_manifest(
        run_id,
        config["project"]["id"],
        "Corridor Definition Agent",
    )

    aadt = gpd.read_file(aadt_path)
    if "ROADWAY" not in aadt.columns:
        raise ValueError("aadt.shp is missing the required ROADWAY field")

    available = {
        str(value).strip()
        for value in aadt["ROADWAY"].dropna().unique()
    }
    directional_boundaries: dict[str, Any] = {}
    missing: list[str] = []

    for direction in enabled_directions(config):
        definition = config["directions"][direction]
        origin_boundary = definition["origin_boundary"]
        destination_boundary = definition["destination_boundary"]
        origin_ids = [str(value).strip() for value in definition["origin_roadways"]]
        destination_ids = [
            str(value).strip()
            for value in definition["destination_roadways"]
        ]

        missing.extend(sorted(set(origin_ids + destination_ids) - available))
        directional_boundaries[direction] = {
            "enabled": True,
            "origin_boundary": origin_boundary,
            "destination_boundary": destination_boundary,
            "origin_name": config["boundaries"][origin_boundary]["name"],
            "destination_name": config["boundaries"][destination_boundary]["name"],
            "origin_roadways": origin_ids,
            "destination_roadways": destination_ids,
        }

    if missing:
        manifest["status"] = "FAIL"
        manifest["errors"] = [
            "Boundary roadway IDs were not found in aadt.shp: "
            + ", ".join(sorted(set(missing)))
        ]
        manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
        manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
        manifest_output = project_root / config["outputs"]["runs"] / run_id / "corridor_definition.json"
        write_run_manifest(manifest, manifest_output)
        raise ValueError(manifest["errors"][0])

    output = {
        "status": "validated",
        "project": config["project"],
        "network": config["network"],
        "boundaries": config["boundaries"],
        "directions": directional_boundaries,
        "enabled_directions": enabled_directions(config),
        "source": {
            "dataset": "aadt.shp",
            "path": str(aadt_path),
            "roadway_field": "ROADWAY",
        },
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(output, indent=2) + "\n",
        encoding="utf-8",
    )

    manifest["status"] = "PASS"
    manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
    manifest["runtime_seconds"] = round(time.monotonic() - started, 3)
    manifest["input_files"] = [str(config_path), str(aadt_path)]
    manifest["output_files"] = [str(output_path)]
    manifest["accepted_shortfalls"] = config.get("accepted_shortfalls", {})
    manifest_output = project_root / config["outputs"]["runs"] / run_id / "corridor_definition.json"
    write_run_manifest(manifest, manifest_output)
    manifest["output_files"].append(str(manifest_output))
    write_run_manifest(manifest, manifest_output)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Validate and save a configured freeway corridor boundary definition."
    )
    parser.add_argument("--boundary", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--run-id", default="20261123_v4_001")
    parser.add_argument("--aadt", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.config:
        project_root = (
            args.project_root.resolve()
            if args.project_root
            else Path(__file__).resolve().parents[3]
        )
        config_path = args.config.resolve()
        config = load_corridor_config(config_path)
        aadt_path = (
            args.aadt.resolve()
            if args.aadt
            else project_root / config["inputs"]["gis_aadt"]
        )
        output_path = (
            args.output.resolve()
            if args.output
            else project_root
            / config["outputs"]["runs"]
            / args.run_id
            / "corridor_definition_output.json"
        )
        validate_configured_boundary(
            project_root,
            config_path,
            aadt_path,
            output_path,
            args.run_id,
        )
        print(f"Validated configured corridor written to {output_path}")
        return
    if not args.boundary:
        parser.error("--boundary is required unless --config is provided")
    if not args.aadt or not args.output:
        parser.error("Legacy mode requires --aadt and --output")
    validate_boundary(args.boundary, args.aadt, args.output)
    print(f"Validated corridor definition written to {args.output}")


if __name__ == "__main__":
    main()
