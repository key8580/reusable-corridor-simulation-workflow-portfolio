"""Build a SUMO network around the connected I-4 corridor."""

from __future__ import annotations

import argparse
import gzip
import json
import subprocess
import sys
from pathlib import Path

import geopandas as gpd
import sumolib
from shapely.geometry import LineString


PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
from corridor_config import load_corridor_config


BUFFER_M = 5000.0


def _project_path(project_root: Path, value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else project_root / path


def _load_corridor(path: Path) -> LineString:
    data = gpd.read_file(path)
    if data.empty or not isinstance(data.geometry.iloc[0], LineString):
        raise ValueError("The configured corridor sequence must contain one LineString")
    return data.geometry.iloc[0]


def _net_offset(net_path: Path) -> tuple[float, float]:
    if net_path.suffix.lower() == ".gz":
        network_stream = gzip.open(
            net_path,
            "rt",
            encoding="utf-8",
            errors="ignore",
        )
    else:
        network_stream = net_path.open(
            "r",
            encoding="utf-8",
            errors="ignore",
        )

    with network_stream as stream:
        for line in stream:
            if "<location " in line:
                attributes = dict(
                    item.split("=", 1)
                    for item in line.replace("/>", "").split()[1:]
                    if "=" in item
                )
                raw = attributes["netOffset"].strip('"')
                x, y = raw.split(",")
                return float(x), float(y)
    raise ValueError("SUMO network location/netOffset is missing")


def _select_edges(net_path: Path, corridor: LineString, edge_file: Path) -> tuple[int, int]:
    net = sumolib.net.readNet(str(net_path), withInternal=True)
    offset_x, offset_y = _net_offset(net_path)
    projected = LineString(
        [(x + offset_x, y + offset_y) for x, y in corridor.coords]
    )
    buffer = projected.buffer(BUFFER_M)
    selected: list[str] = []
    regular_count = 0
    internal_count = 0
    for edge in net.getEdges():
        shape = edge.getShape()
        if not shape:
            continue
        line = LineString(shape)
        if not line.intersects(buffer):
            continue
        selected.append(edge.getID())
        if edge.getID().startswith(":"):
            internal_count += 1
        else:
            regular_count += 1
    edge_file.write_text("\n".join(selected) + "\n", encoding="utf-8")
    return regular_count, internal_count


def build_network(
    source_net: Path, corridor: Path, output: Path, netconvert: str
) -> dict[str, object]:
    output.mkdir(parents=True, exist_ok=True)
    edge_file = output / "buffer_selected_edges.txt"
    regular_count, internal_count = _select_edges(
        source_net, _load_corridor(corridor), edge_file
    )
    generated_net = output / "network_buffered.net.xml"
    if generated_net.resolve() == source_net.resolve():
        raise ValueError("Generated network output must not overwrite the source network")
    command = [
        netconvert,
        "--sumo-net-file",
        str(source_net),
        "--keep-edges.input-file",
        str(edge_file),
        "--remove-edges.explicit",
        "true",
        "--junctions.join",
        "false",
        "--output-file",
        str(generated_net),
    ]
    subprocess.run(command, check=True)
    summary = {
        "status": "generated",
        "source_network": str(source_net),
        "corridor_sequence": str(corridor),
        "buffer_m": BUFFER_M,
        "preserved_local_roads": True,
        "selected_regular_edges": regular_count,
        "selected_internal_edges": internal_count,
        "manual_netedit_required": True,
        "manual_netedit_status": "pending",
        "generated_network": str(generated_net),
        "validation_status": "pending_manual_netedit",
    }
    (output / "network_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary


def build_network_from_config(
    project_root: Path,
    config_path: Path,
    netconvert: str = "netconvert",
    output_override: Path | None = None,
) -> dict[str, object]:
    project_root = project_root.resolve()
    config_path = _project_path(project_root, config_path).resolve()
    config = load_corridor_config(config_path)
    inputs = config["inputs"]
    outputs = config["outputs"]
    for key in ("source_network", "corridor_sequence"):
        if not isinstance(inputs.get(key), str) or not inputs[key].strip():
            raise ValueError(f"inputs.{key} is required for configured network generation")
    output_value = output_override or outputs.get("network")
    if not output_value:
        raise ValueError(
            "outputs.network is required for configured network generation "
            "unless --output is supplied"
        )

    source_net = _project_path(project_root, inputs["source_network"])
    corridor = _project_path(project_root, inputs["corridor_sequence"])
    output = _project_path(project_root, output_value)
    for path in (source_net, corridor):
        if not path.is_file():
            raise FileNotFoundError(f"Configured network input not found: {path}")

    summary = build_network(source_net, corridor, output, netconvert)
    summary["config"] = str(config_path)
    (output / "network_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--source-net", type=Path)
    parser.add_argument("--corridor", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--netconvert", default="netconvert")
    args = parser.parse_args()
    if args.config:
        if args.source_net or args.corridor:
            parser.error("--source-net and --corridor cannot be combined with --config")
        project_root = args.project_root.resolve() if args.project_root else PROJECT_ROOT
        summary = build_network_from_config(
            project_root,
            args.config,
            args.netconvert,
            args.output,
        )
    else:
        if not args.source_net or not args.corridor or not args.output:
            parser.error(
                "Standalone mode requires --source-net, --corridor, and --output"
            )
        summary = build_network(
            args.source_net,
            args.corridor,
            args.output,
            args.netconvert,
        )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
