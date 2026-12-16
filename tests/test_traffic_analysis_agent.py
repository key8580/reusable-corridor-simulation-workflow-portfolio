import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TRAFFIC_AGENT = (
    PROJECT_ROOT
    / "experiments"
    / "i4_corridor"
    / "traffic_analysis_agent_v1"
)
sys.path.insert(0, str(TRAFFIC_AGENT))

from traffic_analysis_agent import (
    _flow_balance_rows,
    _production_safety_acceptance,
    _read_boundary_demand,
    main,
)
from run_artifacts import register_run_artifacts


class TrafficAnalysisAgentTests(unittest.TestCase):
    def test_nb_sb_ramp_rows_support_i75_columns_and_direction_order(self):
        import pandas as pd

        ramp = pd.DataFrame(
            [
                {
                    "direction": "NB",
                    "ramp_role": "on",
                    "sequence_position_m": 10,
                    "demand_veh_per_hour": 100,
                    "roadway_id": "nb-on",
                },
                {
                    "direction": "NB",
                    "ramp_role": "off",
                    "sequence_position_m": 20,
                    "demand_veh_per_hour": 30,
                    "roadway_id": "nb-off",
                },
                {
                    "direction": "SB",
                    "ramp_role": "on",
                    "sequence_position_m": 10,
                    "demand_veh_per_hour": 50,
                    "roadway_id": "sb-on",
                },
                {
                    "direction": "SB",
                    "ramp_role": "off",
                    "sequence_position_m": 20,
                    "demand_veh_per_hour": 10,
                    "roadway_id": "sb-off",
                },
            ]
        )

        rows = _flow_balance_rows(
            ramp,
            {
                "NB": {"corridor_order": "descending"},
                "SB": {"corridor_order": "ascending"},
            },
            {"NB": 1000, "SB": 2000},
        )

        self.assertEqual(
            [(row["direction"], row["position_m"]) for row in rows],
            [("NB", 20.0), ("NB", 10.0), ("SB", 10.0), ("SB", 20.0)],
        )
        self.assertEqual(rows[1]["estimated_mainline_veh_h"], 1070.0)
        self.assertEqual(rows[3]["estimated_mainline_veh_h"], 2040.0)

    def test_i75_boundary_csv_uses_direct_origin_and_destination_demand(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "boundary.csv"
            path.write_text(
                "direction,boundary_position,demand_veh_per_hour\n"
                "NB,origin,3895.2\n"
                "NB,origin,1038.96\n"
                "NB,destination,9307.44\n"
                "SB,origin,7432.56\n"
                "SB,origin,1483.515\n"
                "SB,destination,4343.76\n",
                encoding="utf-8",
            )

            origin, destination = _read_boundary_demand(path, ["NB", "SB"])

        self.assertEqual(origin, {"NB": 4934.16, "SB": 8916.075})
        self.assertEqual(destination, {"NB": 9307.44, "SB": 4343.76})

    def test_i4_boundary_json_reads_directional_totals(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "boundary.json"
            path.write_text(
                json.dumps(
                    {
                        "EB": {
                            "total_demand_veh_h": 100,
                            "destination": {"total_demand_veh_h": 90},
                        },
                        "WB": {
                            "total_demand_veh_h": 80,
                            "destination": {"total_demand_veh_h": 85},
                        },
                    }
                ),
                encoding="utf-8",
            )

            origin, destination = _read_boundary_demand(path, ["EB", "WB"])

        self.assertEqual(origin, {"EB": 100, "WB": 80})
        self.assertEqual(destination, {"EB": 90, "WB": 85})

    def test_production_safety_uses_configured_accepted_limits(self):
        safety = _production_safety_acceptance(
            {"collisions": 5, "teleports": 5},
            {"production_collisions": 5, "production_teleports": 5},
        )

        self.assertEqual(safety["status"], "ACCEPTED")

    def test_config_mode_registers_only_current_run_inputs_and_summary(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            run_directory = root / "runs" / "run-1"
            run_directory.mkdir(parents=True)
            (root / "inputs").mkdir()
            config = {
                "project": {"id": "sample", "name": "Sample Corridor"},
                "network": {"type": "freeway"},
                "boundaries": {
                    name: {
                        "name": name,
                        "active": name in {"east", "west"},
                    }
                    for name in ("north", "south", "east", "west")
                },
                "directions": {
                    "EB": {
                        "enabled": True,
                        "origin_boundary": "west",
                        "destination_boundary": "east",
                        "origin_edges": ["from"],
                        "destination_edges": ["to"],
                        "origin_roadways": ["road-1"],
                        "destination_roadways": ["road-2"],
                    }
                },
                "inputs": {"ramp_mapping": "inputs/ramp_mapping.csv"},
                "simulation": {
                    "smoke_duration": 60,
                    "production_duration": 3600,
                    "step_length": 1,
                    "truck_share": 0.1,
                },
                "outputs": {"runs": "runs"},
            }
            config_path = root / "corridor.yaml"
            import yaml

            config_path.write_text(
                yaml.safe_dump(config),
                encoding="utf-8",
            )
            (root / "inputs" / "ramp_mapping.csv").write_text(
                "direction,ramp_role,demand_veh_h,along_corridor_m,roadway_id\n"
                "EB,ON_RAMP,100,100,road-1\n"
                "EB,OFF_RAMP,20,200,road-1\n",
                encoding="utf-8",
            )
            (run_directory / "validation_report.json").write_text(
                json.dumps({"known_shortfalls": {}}),
                encoding="utf-8",
            )
            production_report = run_directory / "production.json"
            production_report.write_text(
                json.dumps(
                    {
                        "simulation": "production_3600",
                        "duration_s": 3600,
                    }
                ),
                encoding="utf-8",
            )
            register_run_artifacts(
                root,
                "runs",
                "run-1",
                "Validation Stage",
                {"validation_report": run_directory / "validation_report.json"},
            )
            register_run_artifacts(
                root,
                "runs",
                "run-1",
                "Simulation Agent",
                {"production_simulation_report": production_report},
            )
            (run_directory / "statistics.xml").write_text(
                "<statistics>"
                '<vehicles loaded="1" inserted="1" running="0" waiting="0"/>'
                '<safety collisions="0"/>'
                '<vehicleTripStatistics count="1" speed="10" duration="10" '
                'waitingTime="0" timeLoss="0" routeLength="100"/>'
                '<performance end="3600" realTimeFactor="1.0"/>'
                "</statistics>",
                encoding="utf-8",
            )

            with patch(
                "sys.argv",
                [
                    "traffic_analysis_agent.py",
                    "--config",
                    str(config_path),
                    "--project-root",
                    str(root),
                    "--run-id",
                    "run-1",
                ],
            ), contextlib.redirect_stdout(io.StringIO()):
                main()

            artifact_manifest = json.loads(
                (run_directory / "artifacts.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertIn("validation_report", artifact_manifest["artifacts"])
            self.assertIn(
                "traffic_analysis_summary",
                artifact_manifest["artifacts"],
            )
            summary_path = (
                run_directory
                / "traffic_analysis"
                / "corridor_performance_summary.json"
            )
            self.assertTrue(summary_path.is_file())
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "PASS")
            self.assertEqual(summary["limitations"], [])


if __name__ == "__main__":
    unittest.main()
