"""Read-only dashboard helpers: live input-path checks and a corridor map preview.

Both endpoints only read files. Relative paths resolve from the project root and
must stay inside it, matching the Project Setup readiness rules; absolute paths
are allowed because readiness accepts them too.
"""

from __future__ import annotations

import gzip
import json
import math
import re
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Iterable

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field


MAX_PATH_CHECKS = 64
MAX_GEOJSON_BYTES = 25 * 1024 * 1024
MAX_POINTS_PER_LINE = 4000
DIRECTION_KEYS = ("EB", "WB", "NB", "SB")
EDGE_ROLES = (("origin_edges", "origin"), ("destination_edges", "destination"))
_EPSG_PATTERN = re.compile(r"EPSG:{1,2}(\d+)", re.IGNORECASE)


class PathCheckRequest(BaseModel):
    paths: dict[str, str] = Field(default_factory=dict)


class MapPreviewRequest(BaseModel):
    config: dict[str, Any]


def resolve_project_path(root: Path, value: str) -> tuple[Path | None, str, str]:
    """Return (resolved path, status, message) without raising."""
    text = (value or "").strip()
    if not text:
        return None, "empty", "No path entered"
    candidate = Path(text).expanduser()
    is_absolute = candidate.is_absolute()
    if not is_absolute:
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return None, "invalid", "Path cannot be resolved"
    if not is_absolute:
        try:
            resolved.relative_to(root)
        except ValueError:
            return None, "outside_project", "Relative path leaves the project folder"
    if not resolved.exists():
        return resolved, "missing", "File not found"
    if not resolved.is_file():
        return resolved, "not_a_file", "Path is a folder, not a file"
    return resolved, "found", "File found"


def _iter_lines(geometry: dict[str, Any]) -> Iterable[list[list[float]]]:
    kind = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if kind == "LineString":
        yield coordinates
    elif kind == "MultiLineString":
        yield from coordinates
    elif kind == "Polygon":
        yield from coordinates
    elif kind == "MultiPolygon":
        for polygon in coordinates:
            yield from polygon
    elif kind == "GeometryCollection":
        for child in geometry.get("geometries") or []:
            yield from _iter_lines(child)


def _geojson_lines(data: dict[str, Any]) -> list[tuple[dict[str, Any], list[list[float]]]]:
    kind = data.get("type")
    if kind == "FeatureCollection":
        features = data.get("features") or []
    elif kind == "Feature":
        features = [data]
    else:
        features = [{"type": "Feature", "properties": {}, "geometry": data}]
    lines = []
    for feature in features:
        geometry = (feature or {}).get("geometry") or {}
        for line in _iter_lines(geometry):
            points = [point[:2] for point in line or [] if len(point) >= 2]
            if len(points) >= 2:
                lines.append(((feature or {}).get("properties") or {}, points))
    return lines


def _thin(points: list[list[float]]) -> list[list[float]]:
    if len(points) <= MAX_POINTS_PER_LINE:
        return points
    step = math.ceil(len(points) / MAX_POINTS_PER_LINE)
    return points[::step] + [points[-1]]


def _source_crs(data: dict[str, Any], sample: list[list[float]]) -> str | None:
    name = (((data.get("crs") or {}).get("properties") or {}).get("name")) or ""
    if "CRS84" in name.upper():
        return "EPSG:4326"
    match = _EPSG_PATTERN.search(name)
    if match:
        return f"EPSG:{match.group(1)}"
    if sample and all(-180 <= x <= 180 and -90 <= y <= 90 for x, y in sample[:50]):
        return "EPSG:4326"
    return None


def _open_network(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rb")
    return path.open("rb")


class _NetworkCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, int, frozenset[str]], dict[str, Any]] = {}

    def read(self, path: Path, edge_ids: frozenset[str]) -> dict[str, Any]:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, edge_ids)
        with self._lock:
            cached = self._entries.get(key)
        if cached is not None:
            return cached
        location: dict[str, str] = {}
        shapes: dict[str, list[list[float]]] = {}
        with _open_network(path) as stream:
            for _, element in ET.iterparse(stream, events=("end",)):
                tag = element.tag
                if tag == "location":
                    location = dict(element.attrib)
                elif tag == "edge":
                    edge_id = element.get("id")
                    if edge_id in edge_ids and edge_id not in shapes:
                        shape = element.get("shape")
                        if not shape:
                            lane = element.find("lane")
                            shape = lane.get("shape") if lane is not None else None
                        if shape:
                            shapes[edge_id] = [
                                [float(value) for value in pair.split(",")[:2]]
                                for pair in shape.split()
                            ]
                    element.clear()
                elif tag in {"junction", "connection", "tlLogic", "roundabout"}:
                    element.clear()
        result = {"location": location, "shapes": shapes}
        with self._lock:
            if len(self._entries) > 8:
                self._entries.clear()
            self._entries[key] = result
        return result


def create_dashboard_insights_router(project_root: str | Path) -> APIRouter:
    root = Path(project_root).expanduser().resolve()
    router = APIRouter(prefix="/api")
    network_cache = _NetworkCache()

    @router.post("/paths/check")
    def check_paths(request: PathCheckRequest) -> dict[str, Any]:
        if len(request.paths) > MAX_PATH_CHECKS:
            raise HTTPException(status_code=422, detail="Too many paths in one request")
        results = {}
        for key, value in request.paths.items():
            _, status, message = resolve_project_path(root, value)
            results[key] = {"status": status, "message": message}
        return {"results": results}

    @router.post("/map-preview")
    def map_preview(request: MapPreviewRequest) -> dict[str, Any]:
        try:
            from pyproj import Proj, Transformer
        except ImportError:
            return {
                "status": "UNAVAILABLE",
                "features": {"type": "FeatureCollection", "features": []},
                "warnings": [
                    "The map preview needs pyproj. Install requirements-agents.txt "
                    "into the dashboard environment."
                ],
            }

        config = request.config or {}
        inputs = config.get("inputs") if isinstance(config.get("inputs"), dict) else {}
        warnings: list[str] = []
        features: list[dict[str, Any]] = []

        sequence_value = inputs.get("corridor_sequence")
        sequence_path, status, message = resolve_project_path(
            root, sequence_value if isinstance(sequence_value, str) else ""
        )
        if status != "found":
            warnings.append(f"Corridor sequence not shown: {message.lower()}.")
        elif sequence_path.stat().st_size > MAX_GEOJSON_BYTES:
            warnings.append("Corridor sequence not shown: file is larger than 25 MB.")
        else:
            try:
                data = json.loads(sequence_path.read_text(encoding="utf-8"))
                lines = _geojson_lines(data if isinstance(data, dict) else {})
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                lines = []
                warnings.append(f"Corridor sequence could not be read as GeoJSON: {exc}")
            if lines:
                crs = _source_crs(data, lines[0][1])
                if crs is None:
                    warnings.append(
                        "Corridor sequence has no CRS and does not look like "
                        "longitude/latitude, so it cannot be placed on the map."
                    )
                else:
                    try:
                        transformer = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
                        for properties, points in lines:
                            thinned = _thin(points)
                            xs, ys = zip(*thinned)
                            lons, lats = transformer.transform(xs, ys)
                            features.append({
                                "type": "Feature",
                                "properties": {"kind": "corridor_sequence"},
                                "geometry": {
                                    "type": "LineString",
                                    "coordinates": [
                                        [round(lon, 6), round(lat, 6)]
                                        for lon, lat in zip(lons, lats)
                                    ],
                                },
                            })
                    except Exception as exc:  # pyproj raises several error types
                        warnings.append(f"Corridor sequence CRS {crs} could not be converted: {exc}")
            elif not any(w.startswith("Corridor sequence") for w in warnings):
                warnings.append("Corridor sequence contains no line geometry.")

        requested: dict[str, list[tuple[str, str]]] = {}
        directions = config.get("directions") if isinstance(config.get("directions"), dict) else {}
        for direction in DIRECTION_KEYS:
            definition = directions.get(direction)
            if not isinstance(definition, dict) or definition.get("enabled") is not True:
                continue
            for key, role in EDGE_ROLES:
                for edge_id in definition.get(key) or []:
                    if isinstance(edge_id, str) and edge_id.strip():
                        requested.setdefault(edge_id.strip(), []).append((direction, role))

        edge_status: list[dict[str, str]] = []
        if requested:
            network_path = None
            for network_key in ("corridor_network", "source_network"):
                value = inputs.get(network_key)
                path, status, _ = resolve_project_path(
                    root, value if isinstance(value, str) else ""
                )
                if status == "found":
                    network_path = path
                    break
            if network_path is None:
                warnings.append(
                    "Boundary edges not shown: neither the corridor network nor the "
                    "raw source network file was found."
                )
            else:
                try:
                    network = network_cache.read(network_path, frozenset(requested))
                except (OSError, ET.ParseError, ValueError, EOFError) as exc:
                    network = None
                    warnings.append(f"Network could not be read: {exc}")
                if network is not None:
                    location = network["location"]
                    projection = location.get("projParameter", "!")
                    offset = [
                        float(value)
                        for value in location.get("netOffset", "0,0").split(",")[:2]
                    ]
                    try:
                        inverse = None if projection in {"", "!"} else Proj(projection)
                    except Exception as exc:
                        inverse = None
                        warnings.append(f"Network projection is not usable: {exc}")
                    if inverse is None and projection in {"", "!"}:
                        warnings.append(
                            "The network has no geographic projection, so boundary "
                            "edges can be checked but not drawn."
                        )
                    for edge_id, uses in requested.items():
                        shape = network["shapes"].get(edge_id)
                        for direction, role in uses:
                            edge_status.append({
                                "edge_id": edge_id,
                                "direction": direction,
                                "role": role,
                                "status": "found" if shape else "missing",
                            })
                        if not shape:
                            continue
                        if inverse is None:
                            continue
                        coordinates = []
                        for x, y in shape:
                            lon, lat = inverse(x - offset[0], y - offset[1], inverse=True)
                            coordinates.append([round(lon, 6), round(lat, 6)])
                        for direction, role in uses:
                            features.append({
                                "type": "Feature",
                                "properties": {
                                    "kind": "boundary_edge",
                                    "edge_id": edge_id,
                                    "direction": direction,
                                    "role": role,
                                },
                                "geometry": {"type": "LineString", "coordinates": coordinates},
                            })
                    missing = sorted({item["edge_id"] for item in edge_status if item["status"] == "missing"})
                    if missing:
                        warnings.append(
                            f"{len(missing)} configured edge ID(s) are not in "
                            f"{network_path.name}: {', '.join(missing)}"
                        )

        drawn = bool(features)
        return {
            "status": "OK" if drawn and not warnings else ("PARTIAL" if drawn else "EMPTY"),
            "features": {"type": "FeatureCollection", "features": features},
            "edges": edge_status,
            "warnings": warnings,
        }

    return router
