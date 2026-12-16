import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import geopandas as gpd
import pandas as pd
import yaml
from shapely.geometry import LineString, Point

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT))

from corridor_input_preparation import (
    _boundary_features,
    _build_corridor_sequence,
    _classify_ramp,
    accept_network_candidate,
    generate_corridor_inputs,
)


class CorridorInputPreparationTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.output = Path(self.temporary_directory.name) / "sequence.geojson"

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_builds_and_orients_sequence_from_connected_aadt_features(self):
        aadt = gpd.GeoDataFrame(
            {
                "ROADWAY": ["main-west", "main-east"],
            },
            geometry=[
                LineString([(50, 0), (0, 0)]),
                LineString([(100, 0), (50, 0)]),
            ],
            crs="EPSG:26917",
        )
        config = {
            "directions": {
                "EB": {
                    "enabled": True,
                    "origin_roadways": ["main-west"],
                    "corridor_order": "ascending",
                }
            }
        }

        sequence = _build_corridor_sequence(
            config,
            aadt,
            ["main-west", "main-east"],
            self.output,
        )

        self.assertEqual(sequence.coords[0], (0.0, 0.0))
        self.assertEqual(sequence.coords[-1], (100.0, 0.0))
        feature_collection = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(
            feature_collection["features"][0]["properties"]["orientation_direction"],
            "EB",
        )

    def test_boundary_demand_uses_edge_specific_aadt_and_directional_d_factor(self):
        aadt = gpd.GeoDataFrame(
            {
                "ROADWAY": ["west", "east"],
                "AADT": [10000, 20000],
                "KFCTR": [10, 10],
                "DFCTR": [60, 60],
            },
            geometry=[
                LineString([(0, -1), (10, -1)]),
                LineString([(90, -1), (100, -1)]),
            ],
            crs="EPSG:26917",
        )
        sequence = LineString([(0, 0), (100, 0)])

        west = _boundary_features(
            aadt,
            sequence,
            ["west"],
            ["west-edge"],
            boundary="origin",
            direction="EB",
            corridor_order="ascending",
            d_factor_direction="EB",
        )
        east = _boundary_features(
            aadt,
            sequence,
            ["east"],
            ["east-edge"],
            boundary="origin",
            direction="WB",
            corridor_order="descending",
            d_factor_direction="EB",
        )

        self.assertEqual(west[0]["sumo_edge_id"], "west-edge")
        self.assertEqual(west[0]["demand_veh_per_hour"], 600)
        self.assertEqual(east[0]["sumo_edge_id"], "east-edge")
        self.assertEqual(east[0]["demand_veh_per_hour"], 800)

    def test_ramp_role_requires_freeway_and_direction_evidence(self):
        row = pd.Series(
            {
                "DESC_FRM": "LOCAL ROAD",
                "DESC_TO": "I-10 EB",
            }
        )

        self.assertEqual(_classify_ramp(row, ["I-10"]), ("EB", "ON_RAMP"))
        self.assertEqual(
            _classify_ramp(pd.Series({"DESC_FRM": "LOCAL", "DESC_TO": "US-1"}), ["I-10"]),
            ("REVIEW_REQUIRED", "REVIEW_REQUIRED"),
        )

    def test_disconnected_roadway_features_are_not_joined_with_synthetic_geometry(self):
        aadt = gpd.GeoDataFrame(
            {"ROADWAY": ["main-west", "main-east"]},
            geometry=[
                LineString([(0, 0), (10, 0)]),
                LineString([(20, 0), (30, 0)]),
            ],
            crs="EPSG:26917",
        )
        config = {
            "directions": {
                "EB": {
                    "enabled": True,
                    "origin_roadways": ["main-west"],
                    "corridor_order": "ascending",
                }
            }
        }

        with self.assertRaisesRegex(ValueError, "one connected LineString"):
            _build_corridor_sequence(
                config,
                aadt,
                ["main-west", "main-east"],
                self.output,
            )

    def test_g0_generates_candidates_and_acceptance_records_exact_network(self):
        root = Path(self.temporary_directory.name) / "project"
        (root / "configs").mkdir(parents=True)
        (root / "inputs").mkdir()
        line_rows = gpd.GeoDataFrame(
            {
                "ROADWAY": ["main-west", "main-east", "ramp-1"],
                "AADT": [10000, 12000, 2500],
                "KFCTR": [10, 10, 8],
                "DFCTR": [60, 60, 55],
                "BEGIN_POST": [0.0, 1.0, 0.0],
                "END_POST": [1.0, 2.0, 0.2],
                "DESC_FRM": ["LOCAL", "LOCAL", "SR-1"],
                "DESC_TO": ["I-10 EB", "LOCAL", "I-10 EB"],
            },
            geometry=[
                LineString([(0, 0), (50, 0)]),
                LineString([(50, 0), (100, 0)]),
                LineString([(40, 0), (40, 10)]),
            ],
            crs="EPSG:26917",
        )
        aadt_path = root / "inputs" / "aadt.geojson"
        line_rows.to_file(aadt_path, driver="GeoJSON")
        truck_path = root / "inputs" / "truck.geojson"
        line_rows[["ROADWAY", "geometry"]].to_file(
            truck_path,
            driver="GeoJSON",
        )
        ramp_path = root / "inputs" / "ramp_function.geojson"
        gpd.GeoDataFrame(
            {"ROADWAY": ["ramp-1"], "PFC": ["1"]},
            geometry=[LineString([(40, 0), (40, 10)])],
            crs="EPSG:26917",
        ).to_file(ramp_path, driver="GeoJSON")
        interchange_path = root / "inputs" / "interchanges.geojson"
        gpd.GeoDataFrame(
            {
                "ROADWAY": ["main-west"],
                "EXIT_NO": ["10"],
                "INTERCHG_T": ["01"],
                "BEGIN_POST": [1.0],
            },
            geometry=[Point(50, 10)],
            crs="EPSG:26917",
        ).to_file(interchange_path, driver="GeoJSON")
        network_path = root / "inputs" / "source.net.xml"
        network_path.write_text("<net />\n", encoding="utf-8")
        config = {
            "schema_version": 1,
            "project": {"id": "test-corridor", "name": "I-10 Test Corridor"},
            "network": {
                "type": "freeway",
                "freeway_name": "I-10",
                "netconvert_executable": "netconvert",
            },
            "boundaries": {
                "west": {"name": "West", "active": True},
                "east": {"name": "East", "active": True},
                "north": {"name": "", "active": False},
                "south": {"name": "", "active": False},
            },
            "directions": {
                "EB": {
                    "enabled": True,
                    "origin_boundary": "west",
                    "destination_boundary": "east",
                    "origin_roadways": ["main-west"],
                    "destination_roadways": ["main-east"],
                    "origin_edges": ["west-edge"],
                    "destination_edges": ["east-edge"],
                    "corridor_order": "ascending",
                },
                "WB": {"enabled": False},
                "NB": {"enabled": False},
                "SB": {"enabled": False},
            },
            "inputs": {
                "gis_aadt": "inputs/aadt.geojson",
                "gis_truck_volume": "inputs/truck.geojson",
                "gis_ramp_function": "inputs/ramp_function.geojson",
                "gis_interchanges": "inputs/interchanges.geojson",
                "source_network": "inputs/source.net.xml",
                "sequence_roadways": ["main-west", "main-east"],
            },
            "data_agent": {"direction_factor_direction": "EB"},
            "simulation": {
                "smoke_duration": 600,
                "production_duration": 3600,
                "step_length": 1,
                "truck_share": 0.1,
            },
            "outputs": {"runs": "runs"},
        }
        source_config = root / "configs" / "source.yaml"
        source_config.write_text(
            yaml.safe_dump(config, sort_keys=False),
            encoding="utf-8",
        )

        def fake_build_network(source_network, corridor, output, netconvert):
            output.mkdir(parents=True)
            (output / "network_buffered.net.xml").write_text(
                "<net />\n",
                encoding="utf-8",
            )
            (output / "network_summary.json").write_text(
                json.dumps({"status": "generated"}),
                encoding="utf-8",
            )
            return {"status": "generated", "manual_netedit_required": True}

        with patch(
            "experiments.i4_corridor.network_agent.build_network",
            side_effect=fake_build_network,
        ):
            result = generate_corridor_inputs(
                root,
                source_config,
                "g0-test",
                "configs/prepared.yaml",
            )

        prepared_path = root / result["prepared_config"]
        prepared = yaml.safe_load(prepared_path.read_text(encoding="utf-8"))
        self.assertEqual(prepared["preparation"]["status"], "pending_review")
        self.assertTrue((root / prepared["inputs"]["corridor_sequence"]).is_file())
        with (root / prepared["inputs"]["boundary_demand"]).open(
            encoding="utf-8",
            newline="",
        ) as stream:
            demand_rows = list(csv.DictReader(stream))
        self.assertEqual(len(demand_rows), 2)
        self.assertEqual(demand_rows[0]["sumo_edge_id"], "west-edge")
        self.assertAlmostEqual(
            float(demand_rows[0]["demand_veh_per_hour"]),
            600,
        )
        with (root / prepared["inputs"]["ramp_mapping"]).open(
            encoding="utf-8",
            newline="",
        ) as stream:
            mapping_rows = list(csv.DictReader(stream))
        self.assertEqual(mapping_rows[0]["ramp_role"], "ON_RAMP")
        self.assertEqual(mapping_rows[0]["mapping_status"], "unmapped")

        manifest = json.loads(
            (root / prepared["inputs"]["preparation_manifest"]).read_text(
                encoding="utf-8"
            )
        )
        reviewed_hashes = {
            key: output["sha256"]
            for key, output in manifest["generated_outputs"].items()
        }
        stale_hashes = dict(reviewed_hashes)
        stale_hashes["corridor_sequence"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "changed after review"):
            accept_network_candidate(
                root,
                prepared_path,
                "g0-test",
                "Reviewer",
                "Reviewed the GIS candidates and NetEdit network.",
                "configs/accepted.yaml",
                stale_hashes,
            )
        self.assertFalse(
            (root / "runs" / "g0-test" / "G0" / "preparation_acceptance.json").exists()
        )

        accept_network_candidate(
            root,
            prepared_path,
            "g0-test",
            "Reviewer",
            "Reviewed the GIS candidates and NetEdit network.",
            "configs/accepted.yaml",
            reviewed_hashes,
        )
        accepted = yaml.safe_load(
            (root / "configs" / "accepted.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(accepted["preparation"]["status"], "accepted")
        self.assertEqual(accepted["baseline_acceptance"]["status"], "ACCEPTED")
        self.assertTrue((root / accepted["inputs"]["preparation_acceptance"]).is_file())


if __name__ == "__main__":
    unittest.main()
