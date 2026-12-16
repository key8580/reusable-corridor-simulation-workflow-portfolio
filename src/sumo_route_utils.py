"""Helpers for combining direction-specific SUMO route files."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path


def combine_direction_routes(
    route_root: str | Path,
    output: str | Path,
    directions: list[str],
) -> int:
    root = ET.Element("routes")
    seen_types: set[str] = set()
    files = [
        Path(route_root) / direction.lower() / "routes.rou.xml"
        for direction in directions
    ]
    missing = [path for path in files if not path.is_file()]
    if missing:
        raise FileNotFoundError(
            "Direction route file(s) not found: "
            + ", ".join(str(path) for path in missing)
        )

    for route_file in files:
        for child in ET.parse(route_file).getroot():
            if child.tag == "vType":
                vehicle_id = child.attrib.get("id", "")
                if vehicle_id in seen_types:
                    continue
                seen_types.add(vehicle_id)
            root.append(child)

    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(
        output_path,
        encoding="UTF-8",
        xml_declaration=True,
    )
    return len(root)
