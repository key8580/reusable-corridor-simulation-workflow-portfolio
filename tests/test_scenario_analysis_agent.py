import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(
    0,
    str(
        PROJECT_ROOT
        / "experiments"
        / "i4_corridor"
        / "scenario_analysis_agent_v1"
    ),
)

from scenario_analysis_agent import (
    _configured_paths,
    _read_statistics,
    _scenario_comparison,
    _scenario_multipliers,
    _scenario_result_status,
)


class ScenarioAnalysisTests(unittest.TestCase):
    def test_statistics_parser_reads_teleports_and_trip_metrics(self):
        statistics = """<statistics>
          <performance realTimeFactor="2.5"/>
          <vehicles loaded="10" inserted="8" running="3" waiting="1"/>
          <teleports total="2"/>
          <safety collisions="1"/>
          <vehicleTripStatistics count="5" speed="12.5" duration="30"
            waitingTime="2" timeLoss="4" routeLength="100"/>
        </statistics>"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "statistics.xml"
            path.write_text(statistics, encoding="utf-8")

            metrics = _read_statistics(path)

        self.assertEqual(metrics["teleports"], 2)
        self.assertEqual(metrics["collisions"], 1)
        self.assertEqual(metrics["mean_speed_m_s"], 12.5)
        self.assertEqual(metrics["completed_trips"], 5)

    def test_comparison_computes_deltas_from_baseline_metrics(self):
        baseline = {
            "simulation": "production_3600",
            "metrics": {
                "loaded": 100,
                "inserted": 90,
                "running": 20,
                "waiting": 10,
                "completed_trips": 70,
                "collisions": 0,
                "teleports": 2,
                "average_speed_m_s": 20.0,
                "average_trip_duration_s": 100.0,
                "average_waiting_s": 5.0,
                "average_time_loss_s": 10.0,
                "average_route_length_m": 500.0,
            },
        }
        result = {
            "scenario": "demand_10pct",
            "demand_multiplier": 1.1,
            "duration_seconds": 3600,
            "status": "PASS",
            "metrics": {
                "loaded": 110,
                "inserted": 95,
                "running": 25,
                "waiting": 15,
                "completed_trips": 75,
                "collisions": 0,
                "mean_speed_m_s": 18.5,
                "mean_trip_duration_s": 110.0,
                "mean_waiting_s": 7.0,
                "mean_time_loss_s": 15.0,
                "mean_route_length_m": 490.0,
                "teleports": 3,
                "real_time_factor": 2.0,
            },
        }

        comparison = _scenario_comparison(
            "run-1",
            3600,
            [result],
            baseline,
        )

        self.assertEqual(comparison["run_id"], "run-1")
        self.assertEqual(comparison["scenarios"][0]["waiting_change"], 5)
        self.assertEqual(
            comparison["scenarios"][0]["mean_speed_m_s_change"],
            -1.5,
        )
        self.assertEqual(comparison["scenarios"][0]["teleports_change"], 1)

    def test_comparison_accepts_simulation_agent_metric_names(self):
        baseline = {
            "simulation": "production_3600",
            "duration_s": 3600,
            "metrics": {
                "loaded": 100,
                "inserted": 90,
                "running": 20,
                "waiting": 10,
                "completed_trips": 70,
                "collisions": 0,
                "teleports": 2,
                "mean_speed_m_s": 20.0,
                "mean_trip_duration_s": 100.0,
                "mean_waiting_s": 5.0,
                "mean_time_loss_s": 10.0,
                "mean_route_length_m": 500.0,
            },
        }
        result = {
            "scenario": "demand_10pct",
            "demand_multiplier": 1.1,
            "duration_seconds": 3600,
            "status": "PASS",
            "metrics": {
                "loaded": 110,
                "inserted": 95,
                "running": 25,
                "waiting": 15,
                "completed_trips": 75,
                "collisions": 0,
                "teleports": 3,
                "mean_speed_m_s": 18.5,
                "mean_trip_duration_s": 110.0,
                "mean_waiting_s": 7.0,
                "mean_time_loss_s": 15.0,
                "mean_route_length_m": 490.0,
            },
        }

        comparison = _scenario_comparison(
            "run-mean-metrics",
            3600,
            [result],
            baseline,
        )

        row = comparison["scenarios"][0]
        self.assertEqual(row["mean_speed_m_s_change"], -1.5)
        self.assertEqual(row["mean_trip_duration_s_change"], 10.0)
        self.assertEqual(row["mean_waiting_s_change"], 2.0)
        self.assertEqual(row["mean_time_loss_s_change"], 5.0)
        self.assertEqual(row["mean_route_length_m_change"], -10.0)

    def test_configured_paths_use_corridor_output_locations(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            route_agent = root / "agents" / "route_agent.py"
            sumo = root / "tools" / "sumo.exe"
            sumo.parent.mkdir(parents=True)
            sumo.touch()
            config = {
                "inputs": {
                    "corridor_network": "inputs/network.net.xml",
                    "ramp_mapping": "inputs/ramp_mapping.csv",
                },
                "outputs": {
                    "corridor": "corridors/sample",
                    "od": "outputs/od",
                    "simulation": "outputs/simulation",
                    "scenario": "outputs/scenarios",
                    "runs": "runs",
                },
                "simulation": {
                    "sumo_executable": "tools/sumo.exe",
                    "config_template": "configs/sumo_template.sumocfg",
                },
            }

            paths = _configured_paths(config, root, route_agent)
            config["simulation"].pop("config_template")
            default_template = _configured_paths(config, root)[
                "sumo_config_template"
            ]

        self.assertEqual(paths["corridor"], root / "corridors" / "sample")
        self.assertEqual(paths["network"], root / "inputs" / "network.net.xml")
        self.assertEqual(paths["od"], root / "outputs" / "od")
        self.assertNotIn("baseline", paths)
        self.assertEqual(paths["route_agent"], route_agent.resolve())
        self.assertEqual(paths["sumo"], root / "tools" / "sumo.exe")
        self.assertEqual(
            paths["sumo_config_template"],
            root / "configs" / "sumo_template.sumocfg",
        )
        self.assertEqual(
        default_template,
        root / "outputs" / "simulation" / "combined.sumocfg",
        )

    def test_scenario_multipliers_skip_baseline_and_require_unique_labels(self):
        self.assertEqual(
            _scenario_multipliers([1.0, 1.1, 1.2]),
            [1.1, 1.2],
        )
        with self.assertRaisesRegex(ValueError, "unique percentage labels"):
            _scenario_multipliers([1.101, 1.102])
        with self.assertRaisesRegex(ValueError, "must exceed 1.0"):
            _scenario_multipliers([1.0])

    def test_safety_events_make_scenario_status_conditional(self):
        routes = {"NB": {"status": "PASS"}, "SB": {"status": "PASS"}}
        metrics = {"collisions": 1, "teleports": 1}

        self.assertEqual(
            _scenario_result_status(routes, metrics),
            "CONDITIONAL_PASS",
        )
        self.assertEqual(
            _scenario_result_status(
                routes,
                metrics,
                {"collisions": 1, "teleports": 1},
            ),
            "CONDITIONAL_PASS",
        )
        self.assertEqual(
            _scenario_result_status(
                routes,
                metrics,
                {"collisions": 0, "teleports": 1},
            ),
            "FAIL",
        )

    def test_comparison_omits_deltas_when_run_durations_differ(self):
        baseline = {
            "simulation": "production_3600",
            "duration_s": 3600,
            "metrics": {"loaded": 100},
        }
        result = {
            "scenario": "demand_10pct",
            "demand_multiplier": 1.1,
            "duration_seconds": 60,
            "status": "PASS",
            "metrics": {"loaded": 10},
        }

        comparison = _scenario_comparison(
            "run-60",
            60,
            [result],
            baseline,
        )

        self.assertEqual(
            comparison["baseline_comparison_status"],
            "OMITTED_DURATION_MISMATCH",
        )
        self.assertNotIn("loaded_change", comparison["scenarios"][0])


if __name__ == "__main__":
    unittest.main()
