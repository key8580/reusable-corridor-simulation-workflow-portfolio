import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import geopandas as gpd
import pandas as pd
import yaml
from shapely.geometry import LineString


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(
    0,
    str(PROJECT_ROOT / "experiments" / "i4_corridor" / "data_agent_v2"),
)

import data_agent


class DataAgentV2Tests(unittest.TestCase):
    def test_north_south_directional_demand_uses_neutral_factor_columns(self):
        selected = pd.DataFrame(
            [
                {
                    "ROADWAY": "13075000",
                    "BEGIN_POST": 1.0,
                    "END_POST": 2.0,
                    "corridor_position_m": 5.0,
                    "AADT": 10000.0,
                    "KFCTR": 10.0,
                    "DFCTR": 60.0,
                    "truck_aadt": 1000.0,
                    "truck_match_status": "matched",
                }
            ]
        )

        demand = data_agent._demand_table(selected, "NB")

        self.assertIn("d_factor_ddhv", demand.columns)
        self.assertIn("complement_ddhv", demand.columns)
        self.assertNotIn("eb_ddhv", demand.columns)
        self.assertNotIn("wb_ddhv", demand.columns)
        self.assertAlmostEqual(demand.iloc[0]["d_factor_ddhv"], 600.0)
        self.assertAlmostEqual(demand.iloc[0]["complement_ddhv"], 400.0)

    def test_east_west_output_keeps_legacy_field_names_and_factors(self):
        selected = pd.DataFrame(
            [
                {
                    "ROADWAY": "10190000",
                    "BEGIN_POST": 1.0,
                    "END_POST": 2.0,
                    "corridor_position_m": 5.0,
                    "AADT": 10000.0,
                    "KFCTR": 10.0,
                    "DFCTR": 60.0,
                    "truck_aadt": 1000.0,
                    "truck_match_status": "matched",
                }
            ]
        )

        demand = data_agent._demand_table(selected, "EB")

        self.assertAlmostEqual(demand.iloc[0]["eb_ddhv"], 600.0)
        self.assertAlmostEqual(demand.iloc[0]["wb_ddhv"], 400.0)

    def test_explicit_north_south_factor_mapping_names_both_fields(self):
        selected = pd.DataFrame(
            [
                {
                    "ROADWAY": "13075000",
                    "BEGIN_POST": 1.0,
                    "END_POST": 2.0,
                    "corridor_position_m": 5.0,
                    "AADT": 10000.0,
                    "KFCTR": 10.0,
                    "DFCTR": 60.0,
                    "truck_aadt": 1000.0,
                    "truck_match_status": "matched",
                }
            ]
        )

        demand = data_agent._demand_table(selected, "NB", ("NB", "SB"))

        self.assertAlmostEqual(demand.iloc[0]["nb_ddhv"], 600.0)
        self.assertAlmostEqual(demand.iloc[0]["sb_ddhv"], 400.0)
        self.assertEqual(demand.iloc[0]["d_factor_direction"], "NB")
        self.assertEqual(demand.iloc[0]["complement_direction"], "SB")

    def test_configured_factor_direction_must_be_enabled_and_have_one_opposite(self):
        self.assertEqual(
            data_agent._directional_demand_pair(
                {"data_agent": {"direction_factor_direction": "NB"}},
                ["NB", "SB"],
            ),
            ("NB", "SB"),
        )
        with self.assertRaisesRegex(ValueError, "must be an enabled direction"):
            data_agent._directional_demand_pair(
                {"data_agent": {"direction_factor_direction": "EB"}},
                ["NB", "SB"],
            )
        with self.assertRaisesRegex(ValueError, "exactly two enabled directions"):
            data_agent._directional_demand_pair(
                {"data_agent": {"direction_factor_direction": "NB"}},
                ["NB"],
            )

    def test_direction_summary_uses_configured_sequence_roadways(self):
        selected = gpd.GeoDataFrame(
            [
                {
                    "ROADWAY": "13075000",
                    "BEGIN_POST": 1.0,
                    "END_POST": 2.0,
                    "corridor_position_m": 5.0,
                    "AADT": 10000.0,
                    "KFCTR": 10.0,
                    "DFCTR": 60.0,
                    "truck_aadt": 1000.0,
                    "truck_match_status": "matched",
                }
            ],
            geometry=[LineString([(0, 0), (1, 0)])],
            crs="EPSG:4326",
        )
        aadt = gpd.GeoDataFrame(geometry=[], crs="EPSG:4326")
        truck = gpd.GeoDataFrame(geometry=[], crs="EPSG:4326")

        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory)
            with (
                patch.object(data_agent, "_select_aadt", return_value=selected),
                patch.object(
                    data_agent, "_match_truck", return_value=(selected, 0)
                ),
                patch.object(data_agent, "_write_geojson"),
                patch.object(data_agent, "_write_csv"),
            ):
                summary = data_agent._build_direction(
                    "NB",
                    aadt,
                    truck,
                    LineString([(0, 0), (10, 0)]),
                    10.0,
                    output,
                    {"13075000", "10075000"},
                )
                mapped_summary = data_agent._build_direction(
                    "NB",
                    aadt,
                    truck,
                    LineString([(0, 0), (10, 0)]),
                    10.0,
                    output / "mapped",
                    {"13075000", "10075000"},
                    ("NB", "SB"),
                )

        self.assertEqual(summary["sequence_roadways"], ["10075000", "13075000"])
        self.assertEqual(summary["configured_direction"], "NB")
        self.assertEqual(summary["directional_demand_fields"], [
            "d_factor_ddhv",
            "complement_ddhv",
        ])
        self.assertEqual(summary["directional_demand_mapping_status"], "CONDITIONAL_PASS")
        self.assertEqual(summary["status"], "CONDITIONAL_PASS")
        self.assertEqual(mapped_summary["directional_demand_fields"], [
            "nb_ddhv",
            "sb_ddhv",
        ])
        self.assertEqual(
            mapped_summary["directional_demand_totals_veh_h"],
            {"nb_ddhv": 600.0, "sb_ddhv": 400.0},
        )
        self.assertEqual(mapped_summary["directional_demand_mapping_status"], "PASS")
        self.assertEqual(mapped_summary["status"], "PASS")

    def test_config_run_records_actual_config_as_boundary_source(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            for relative_path in (
                "inputs/aadt.shp",
                "inputs/truck.shp",
                "inputs/sequence.geojson",
            ):
                path = root / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("test", encoding="utf-8")
            config_path = root / "configs" / "i75.yaml"
            config_path.parent.mkdir(parents=True, exist_ok=True)
            directions = {}
            for direction, origin, destination in (
                ("NB", "south", "north"),
                ("SB", "north", "south"),
            ):
                directions[direction] = {
                    "enabled": True,
                    "origin_boundary": origin,
                    "destination_boundary": destination,
                    "origin_roadways": [f"{direction}-origin"],
                    "destination_roadways": [f"{direction}-destination"],
                    "origin_edges": [f"{direction}-origin-edge"],
                    "destination_edges": [f"{direction}-destination-edge"],
                }
            config = {
                "project": {"id": "i75", "name": "I-75 Corridor"},
                "network": {"type": "freeway"},
                "boundaries": {
                    name: {"name": name, "active": True}
                    for name in ("north", "south", "east", "west")
                },
                "directions": directions,
                "inputs": {
                    "sequence_roadways": ["13075000", "10075000"],
                    "gis_aadt": "inputs/aadt.shp",
                    "gis_truck_volume": "inputs/truck.shp",
                    "corridor_sequence": "inputs/sequence.geojson",
                },
                "simulation": {
                    "smoke_duration": 600,
                    "production_duration": 3600,
                    "step_length": 1,
                    "truck_share": 0.1,
                },
                "outputs": {
                    "data_agent": "outputs/data",
                    "runs": "runs",
                },
            }
            config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

            def fake_build_direction(direction, *args):
                (root / "outputs" / "data" / direction.lower()).mkdir(
                    parents=True, exist_ok=True
                )
                return {
                    "status": "CONDITIONAL_PASS",
                    "sequence_roadways": ["10075000", "13075000"],
                    "directional_demand_fields": [
                        "d_factor_ddhv",
                        "complement_ddhv",
                    ],
                    "directional_demand_mapping_status": "CONDITIONAL_PASS",
                }

            with (
                patch.object(data_agent, "_load_sequence", return_value=(LineString([(0, 0), (1, 0)]), 1.0)),
                patch.object(data_agent.gpd, "read_file", return_value=object()),
                patch.object(data_agent, "_build_direction", side_effect=fake_build_direction),
            ):
                summaries = data_agent.build_from_config(
                    root, config_path, "i75_config_test"
                )

            self.assertEqual(
                summaries["NB"]["boundary_source"], "configs/i75.yaml"
            )
            self.assertEqual(summaries["NB"]["origin_boundary"], "south")
            self.assertEqual(summaries["NB"]["destination_boundary"], "north")
            self.assertEqual(
                summaries["SB"]["directional_demand_fields"],
                ["d_factor_ddhv", "complement_ddhv"],
            )
            manifest = yaml.safe_load(
                (
                    root
                    / "runs"
                    / "i75_config_test"
                    / "data_agent.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["status"], "CONDITIONAL_PASS")
            self.assertEqual(len(manifest["warnings"]), 2)


if __name__ == "__main__":
    unittest.main()
