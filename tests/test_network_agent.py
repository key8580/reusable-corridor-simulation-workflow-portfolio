import gzip
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "experiments" / "i4_corridor"))
import network_agent


NETWORK_AGENT = (
    PROJECT_ROOT
    / "experiments"
    / "i4_corridor"
    / "network_agent.py"
)


class NetworkAgentCliTests(unittest.TestCase):
    def test_help_displays_network_generation_arguments(self):
        result = subprocess.run(
            [sys.executable, str(NETWORK_AGENT), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--source-net", result.stdout)
        self.assertIn("--corridor", result.stdout)
        self.assertIn("--output", result.stdout)
        self.assertIn("--config", result.stdout)

    def test_net_offset_reads_gzipped_network_header(self):
        with TemporaryDirectory() as temporary_directory:
            network_path = Path(temporary_directory) / "source.net.xml.gz"
            with gzip.open(network_path, "wt", encoding="utf-8") as stream:
                stream.write(
                    '<net>\n  <location netOffset="-1.5,2.25" />\n</net>\n'
                )

            self.assertEqual(network_agent._net_offset(network_path), (-1.5, 2.25))

    def test_config_mode_uses_corridor_inputs_and_dedicated_output(self):
        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source_network = root / "source.net.xml"
            corridor_sequence = root / "corridor.geojson"
            source_network.write_text("<net/>", encoding="utf-8")
            corridor_sequence.write_text("{}", encoding="utf-8")
            config_path = root / "corridor.yaml"
            config = {
                "project": {"id": "test", "name": "Test Corridor"},
                "network": {"type": "freeway"},
                "boundaries": {
                    name: {
                        "name": name,
                        "active": name in {"north", "south"},
                    }
                    for name in ("north", "south", "east", "west")
                },
                "directions": {
                    "NB": {
                        "enabled": True,
                        "origin_boundary": "south",
                        "destination_boundary": "north",
                        "origin_roadways": ["nb-road"],
                        "destination_roadways": ["sb-road"],
                        "origin_edges": ["nb-origin"],
                        "destination_edges": ["nb-destination"],
                    }
                },
                "inputs": {
                    "source_network": "source.net.xml",
                    "corridor_sequence": "corridor.geojson",
                },
                "simulation": {
                    "smoke_duration": 600,
                    "production_duration": 3600,
                    "step_length": 1,
                    "truck_share": 0.1,
                },
                "outputs": {
                    "network": "candidate/network",
                    "runs": "runs",
                },
            }
            config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

            def fake_build(source, corridor, output, netconvert):
                output.mkdir(parents=True, exist_ok=True)
                return {"status": "generated"}

            with patch.object(network_agent, "build_network", side_effect=fake_build) as build:
                summary = network_agent.build_network_from_config(
                    root, config_path, "netconvert-test"
                )

            self.assertEqual(
                build.call_args.args,
                (
                    source_network,
                    corridor_sequence,
                    root / "candidate" / "network",
                    "netconvert-test",
                ),
            )
            self.assertEqual(summary["config"], str(config_path))
            stored = json.loads(
                (root / "candidate" / "network" / "network_summary.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(stored["config"], str(config_path))


if __name__ == "__main__":
    unittest.main()
