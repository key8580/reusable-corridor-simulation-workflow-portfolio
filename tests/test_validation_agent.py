import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
VALIDATION_AGENT = (
    PROJECT_ROOT
    / "experiments"
    / "i4_corridor"
    / "simulation_v1"
)
sys.path.insert(0, str(VALIDATION_AGENT))
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from run_artifacts import register_run_artifacts
from validation_agent import (
    build_validation_report,
    run_from_config,
    run_from_execution,
)


class ValidationAgentTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "project": {"id": "sample", "name": "Sample Corridor"},
            "network": {"type": "freeway"},
            "boundaries": {
                name: {
                    "name": name.title(),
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
                },
                "WB": {
                    "enabled": True,
                    "origin_boundary": "east",
                    "destination_boundary": "west",
                    "origin_edges": ["from-wb"],
                    "destination_edges": ["to-wb"],
                    "origin_roadways": ["road-2"],
                    "destination_roadways": ["road-1"],
                },
                "NB": {"enabled": False},
                "SB": {"enabled": False},
            },
            "inputs": {"corridor_network": "inputs/network.net.xml"},
            "simulation": {
                "smoke_duration": 60,
                "production_duration": 3600,
                "step_length": 1,
                "truck_share": 0.1,
            },
            "outputs": {"runs": "runs"},
            "accepted_shortfalls": {
                "EB_OD_unallocated_veh_h": 196.4285,
                "EB_route_veh_h": 233.766,
                "WB_route_veh_h": 440.559,
                "WB_destination_shortfall_veh_h": 125.8755,
            },
        }

    def _summaries(self, od_shortfall=196.4285, route_shortfall=233.766):
        od = {
            "EB": {
                "status": "FAIL",
                "direction": "EB",
                "zone_count": 64,
                "boundary_zone_count": 4,
                "internal_zone_count": 60,
                "reason": "Configured demand source",
                "unallocated_origin_demand_veh_h": od_shortfall,
                "unserved_destination_demand_veh_h": 0.0,
            }
        }
        routes = {
            "EB": {
                "status": "FAIL",
                "direction": "EB",
                "od_pair_count": 63,
                "valid_route_count": 62,
                "failed_route_count": 1,
                "od_demand_veh_h": 34780.06,
                "routed_demand_veh_h": 34780.06 - route_shortfall,
                "demand_difference_veh_h": route_shortfall,
            }
        }
        od["WB"] = {
            "status": "PASS",
            "direction": "WB",
            "zone_count": 64,
            "boundary_zone_count": 4,
            "internal_zone_count": 60,
            "reason": "Configured demand source",
            "unallocated_origin_demand_veh_h": 0.0,
            "unserved_destination_demand_veh_h": 125.8755,
        }
        routes["WB"] = {
            "status": "FAIL",
            "direction": "WB",
            "od_pair_count": 69,
            "valid_route_count": 67,
            "failed_route_count": 2,
            "od_demand_veh_h": 33146.8185,
            "routed_demand_veh_h": 32706.2595,
            "demand_difference_veh_h": 440.559,
        }
        smoke = {
            "status": "PASS",
            "metrics": {
                "loaded": 100,
                "inserted": 90,
                "running": 20,
                "waiting": 10,
                "completed_trips": 70,
                "collisions": 0,
                "teleports": 0,
            },
        }
        return od, routes, smoke

    def test_accepted_shortfalls_are_conditional_not_silent_passes(self):
        od, routes, smoke = self._summaries()

        report = build_validation_report(
            self.config,
            True,
            od,
            routes,
            smoke,
        )

        self.assertEqual(report["status"], "CONDITIONAL_PASS")
        self.assertEqual(
            report["route_validation"]["EB"]["status"],
            "CONDITIONAL_PASS",
        )
        self.assertEqual(
            report["od_validation"]["EB"]["status"],
            "CONDITIONAL_PASS",
        )
        self.assertEqual(report["smoke_validation"]["arrived"], 70)
        self.assertEqual(
            report["known_shortfalls"]["wb_destination_direct_demand_shortfall_veh_h"],
            125.8755,
        )

    def test_nb_shortfalls_use_direction_specific_acceptance_limits(self):
        config = self.config.copy()
        config["directions"] = {
            "NB": {"enabled": True},
            "SB": {"enabled": True},
        }
        config["accepted_shortfalls"] = {
            "NB_OD_unallocated_veh_h": 1.0,
            "NB_route_veh_h": 2.0,
            "SB_destination_shortfall_veh_h": 3.0,
        }
        od = {
            "NB": {
                "unallocated_origin_demand_veh_h": 1.0,
                "unserved_destination_demand_veh_h": 0.0,
            },
            "SB": {
                "unallocated_origin_demand_veh_h": 0.0,
                "unserved_destination_demand_veh_h": 1.5,
            },
        }
        routes = {
            "NB": {"demand_difference_veh_h": 2.0},
            "SB": {"demand_difference_veh_h": 0.0},
        }
        smoke = self._summaries()[2]

        report = build_validation_report(config, True, od, routes, smoke)

        self.assertEqual(report["status"], "CONDITIONAL_PASS")
        self.assertEqual(report["od_validation"]["NB"]["status"], "CONDITIONAL_PASS")
        self.assertEqual(
            report["route_validation"]["NB"]["status"],
            "CONDITIONAL_PASS",
        )
        self.assertEqual(
            report["known_shortfalls"][
                "sb_destination_direct_demand_shortfall_veh_h"
            ],
            1.5,
        )
        config["accepted_shortfalls"]["SB_destination_shortfall_veh_h"] = 1.0
        over_limit_report = build_validation_report(
            config,
            True,
            od,
            routes,
            smoke,
        )
        self.assertEqual(over_limit_report["status"], "FAIL")
        self.assertEqual(
            over_limit_report["known_shortfalls"][
                "sb_destination_direct_demand_shortfall_veh_h"
            ],
            1.5,
        )

    def test_shortfall_beyond_accepted_limit_fails_validation(self):
        od, routes, smoke = self._summaries(route_shortfall=300)

        report = build_validation_report(
            self.config,
            True,
            od,
            routes,
            smoke,
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertIn("exceeds accepted limit", report["summary"])

    def test_smoke_safety_failure_fails_validation(self):
        od, routes, smoke = self._summaries(od_shortfall=0, route_shortfall=0)
        smoke["metrics"]["collisions"] = 1

        report = build_validation_report(
            self.config,
            True,
            od,
            routes,
            smoke,
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertIn("1 collisions", report["summary"])

    def test_accepted_smoke_safety_metrics_are_conditional(self):
        self.config["accepted_shortfalls"] = {}
        self.config["accepted_simulation_metrics"] = {
            "smoke_collisions": 1,
            "smoke_teleports": 1,
        }
        od, routes, smoke = self._summaries(od_shortfall=0, route_shortfall=0)
        routes["WB"]["demand_difference_veh_h"] = 0
        smoke["metrics"]["collisions"] = 1
        smoke["metrics"]["teleports"] = 1

        report = build_validation_report(
            self.config,
            True,
            od,
            routes,
            smoke,
        )

        self.assertEqual(report["status"], "CONDITIONAL_PASS")
        self.assertEqual(
            report["smoke_validation"]["status"],
            "CONDITIONAL_PASS",
        )
        self.assertEqual(
            report["accepted_simulation_metrics"]["smoke_collisions"],
            1,
        )

    def test_smoke_safety_metrics_beyond_accepted_limit_fail(self):
        self.config["accepted_simulation_metrics"] = {"smoke_collisions": 1}
        od, routes, smoke = self._summaries(od_shortfall=0, route_shortfall=0)
        smoke["metrics"]["collisions"] = 2

        report = build_validation_report(
            self.config,
            True,
            od,
            routes,
            smoke,
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertIn("exceeding accepted limit 1.0", report["summary"])

    def test_config_run_registers_its_validation_report(self):
        import yaml

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            network_path = root / "inputs" / "network.net.xml"
            network_path.parent.mkdir(parents=True)
            network_path.write_text("<net/>", encoding="utf-8")
            config_path = root / "corridor.yaml"
            config_path.write_text(
                yaml.safe_dump(self.config),
                encoding="utf-8",
            )
            od, routes, smoke = self._summaries()
            artifact_paths = {}
            for name, value in (
                ("od_summary", od),
                ("route_summary", routes),
                ("smoke_simulation_report", smoke),
            ):
                path = root / "runs" / "run-1" / f"{name}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(value), encoding="utf-8")
                artifact_paths[name] = path
            register_run_artifacts(
                root,
                "runs",
                "run-1",
                "Upstream Agents",
                artifact_paths,
            )
            network = type("Network", (), {"getEdges": lambda self: [1]})()
            with patch(
                "validation_agent.sumolib.net.readNet",
                return_value=network,
            ):
                report = run_from_config(
                    root,
                    config_path,
                    "run-1",
                )

            run_directory = root / "runs" / "run-1"
            manifest = json.loads(
                (run_directory / "artifacts.json").read_text(
                    encoding="utf-8"
                )
            )
            registered_path = Path(
                manifest["artifacts"]["validation_report"]["path"]
            )
            if not registered_path.is_absolute():
                registered_path = root / registered_path
            self.assertTrue(registered_path.is_file())

        self.assertEqual(report["status"], "CONDITIONAL_PASS")
        self.assertEqual(
            manifest["artifacts"]["validation_report"]["producer"],
            "Validation Agent",
        )

    def test_execution_run_preserves_exact_artifact_lineage(self):
        import yaml

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            network_path = root / "network.net.xml"
            network_path.write_text("<net/>", encoding="utf-8")
            config_path = root / "corridor.yaml"
            config_path.write_text(
                yaml.safe_dump(self.config),
                encoding="utf-8",
            )
            od, routes, smoke = self._summaries()
            input_paths = {}
            for name, value in (
                ("od_summary", od),
                ("route_summary", routes),
                ("smoke_report", smoke),
            ):
                path = root / f"{name}.json"
                path.write_text(json.dumps(value), encoding="utf-8")
                input_paths[name] = path

            network = type("Network", (), {"getEdges": lambda self: [1]})()
            output_dir = root / "stages" / "g8"
            with patch(
                "validation_agent.sumolib.net.readNet",
                return_value=network,
            ):
                report = run_from_execution(
                    root,
                    config_path,
                    network_path,
                    input_paths["od_summary"],
                    input_paths["route_summary"],
                    input_paths["smoke_report"],
                    output_dir,
                    network_artifact_id="network-id",
                    od_artifact_id="od-id",
                    route_summary_artifact_id="route-summary-id",
                    route_artifact_id="combined-routes-id",
                    smoke_artifact_id="smoke-id",
                )

            persisted = json.loads(
                (output_dir / "validation_report.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(report["status"], "CONDITIONAL_PASS")
        self.assertEqual(persisted, report)
        self.assertEqual(report["network_artifact_id"], "network-id")
        self.assertEqual(report["od_artifact_id"], "od-id")
        self.assertEqual(
            report["route_summary_artifact_id"],
            "route-summary-id",
        )
        self.assertEqual(report["route_artifact_id"], "combined-routes-id")
        self.assertEqual(report["smoke_artifact_id"], "smoke-id")


if __name__ == "__main__":
    unittest.main()
