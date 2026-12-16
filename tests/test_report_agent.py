import tempfile
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(
    0,
    str(
        PROJECT_ROOT
        / "experiments"
        / "i4_corridor"
        / "report_agent_v1"
    ),
)

from report_agent import (
    _build_report,
    _configured_run_inputs,
    _scenario_status,
)
from run_artifacts import register_run_artifacts


class ReportAgentTests(unittest.TestCase):
    def test_configured_inputs_require_current_run_artifacts(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            artifacts = {}
            for name in (
                "validation_report",
                "production_simulation_report",
                "traffic_analysis_summary",
            ):
                path = root / "runs" / "run-1" / f"{name}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}", encoding="utf-8")
                artifacts[name] = path
            register_run_artifacts(
                root,
                "runs",
                "run-1",
                "Pipeline",
                artifacts,
            )

            resolved = _configured_run_inputs(root, "runs", "run-1")

            self.assertEqual(resolved, artifacts)
            with self.assertRaisesRegex(
                FileNotFoundError,
                "Run artifact manifest not found",
            ):
                _configured_run_inputs(root, "runs", "run-2")

    def test_report_uses_configured_project_and_direction_boundaries(self):
        config = {
            "project": {"id": "sample", "name": "Sample Freeway"},
            "baseline_acceptance": {
                "status": "ACCEPTED_BY_USER",
                "run_id": "run-1",
            },
            "boundaries": {
                "north": {"name": "North Gate"},
                "south": {"name": "South Gate"},
                "east": {"name": "East Gate"},
                "west": {"name": "West Gate"},
            },
            "directions": {
                "NB": {
                    "enabled": True,
                    "origin_boundary": "south",
                    "destination_boundary": "north",
                },
                "SB": {
                    "enabled": True,
                    "origin_boundary": "north",
                    "destination_boundary": "south",
                },
                "EB": {"enabled": False},
                "WB": {"enabled": False},
            },
            "accepted_shortfalls": {"NB_unallocated_veh_h": 12.5},
        }
        validation = {
            "status": "PASS",
            "smoke_validation": {
                "status": "CONDITIONAL_PASS",
                "loaded": 25,
                "inserted": 24,
            },
            "route_validation": {
                "NB": {
                    "status": "PASS",
                    "valid_route_count": 2,
                    "od_pair_count": 2,
                    "demand_difference_veh_h": 0.0,
                },
                "SB": {
                    "status": "PASS",
                    "valid_route_count": 2,
                    "od_pair_count": 2,
                    "demand_difference_veh_h": 0.0,
                },
            },
        }
        production = {
            "simulation": "production",
            "duration_s": 3600,
            "metrics": {
                "loaded": 100,
                "inserted": 90,
                "mean_speed_m_s": 19.76,
                "mean_trip_duration_s": 912.03,
                "mean_waiting_s": 14.83,
                "mean_time_loss_s": 254.63,
                "mean_route_length_m": 18663.84,
            },
        }
        traffic = {
            "status": "PASS",
            "limitations": [],
            "end_to_end_flow_balance": {
                "NB": {
                    "origin_boundary_veh_h": 100,
                    "internal_on_ramp_veh_h": 20,
                    "internal_off_ramp_veh_h": 10,
                    "expected_destination_veh_h": 110,
                    "observed_destination_veh_h": 112,
                    "observed_minus_expected_veh_h": 2,
                    "status": "IMBALANCE_DETECTED",
                },
                "SB": {
                    "origin_boundary_veh_h": 90,
                    "internal_on_ramp_veh_h": 5,
                    "internal_off_ramp_veh_h": 15,
                    "expected_destination_veh_h": 80,
                    "observed_destination_veh_h": 80,
                    "observed_minus_expected_veh_h": 0,
                    "status": "PASS",
                },
            },
        }

        report = _build_report(
            config,
            validation,
            production,
            traffic,
            None,
            "DISABLED_BY_CONFIGURATION",
        )

        self.assertIn("# Sample Freeway Technical Report", report)
        self.assertIn(
            "- Baseline acceptance: **ACCEPTED_BY_USER** (`run-1`)",
            report,
        )
        self.assertIn("| NB | South Gate | North Gate |", report)
        self.assertIn("| SB | North Gate | South Gate |", report)
        self.assertIn("`NB_unallocated_veh_h`", report)
        self.assertIn("Smoke validation status: **CONDITIONAL_PASS**.", report)
        self.assertIn(
            "| NB | 100 | 20 | 10 | 110 | 112 | 2 | IMBALANCE_DETECTED |",
            report,
        )
        self.assertIn("No scenario comparison was supplied", report)
        self.assertIn("Calibration was disabled by the corridor configuration", report)
        self.assertIn("| Average speed (m/s) | 19.76 |", report)
        self.assertIn("| Average trip duration (s) | 912.03 |", report)
        self.assertIn("| Average waiting time (s) | 14.83 |", report)
        self.assertIn("| Average time loss (s) | 254.63 |", report)
        self.assertIn("| Average route length (m) | 18,663.84 |", report)
        self.assertNotIn("I-4", report)
        self.assertNotIn("Florida Turnpike", report)

        scenario_report = _build_report(
            config,
            validation,
            production,
            traffic,
            {
                "baseline_comparison_status": "OMITTED_DURATION_MISMATCH",
                "scenarios": [
                    {
                        "scenario": "demand_10pct",
                        "demand_multiplier": 1.1,
                        "duration_seconds": 60,
                        "status": "CONDITIONAL_PASS",
                        "loaded": 25,
                        "collisions": 1,
                        "teleports": 1,
                    }
                ],
            },
            "DISABLED_BY_CONFIGURATION",
        )
        self.assertIn("Baseline deltas were omitted", scenario_report)
        self.assertIn("| demand_10pct | 1.10 | 60 | CONDITIONAL_PASS |", scenario_report)
        self.assertIn("| Collisions | Teleports |", scenario_report)

    def test_scenario_status_reflects_conditional_results(self):
        self.assertEqual(_scenario_status(None), "NOT_PROVIDED")
        self.assertEqual(
            _scenario_status(
                {"scenarios": [{"status": "CONDITIONAL_PASS"}]}
            ),
            "CONDITIONAL_PASS",
        )


if __name__ == "__main__":
    unittest.main()
