import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(
    0,
    str(PROJECT_ROOT / "experiments" / "i4_corridor" / "simulation_v1"),
)

from simulation_agent import (
    _routes_for_run,
    _simulation_template,
    _statistics,
    run_from_execution,
    run_production_from_execution,
)


class SimulationStatisticsTests(unittest.TestCase):
    def test_teleports_are_read_from_sumo_statistics(self):
        statistics = """<statistics>
          <performance realTimeFactor="3.0"/>
          <vehicles loaded="10" inserted="8" running="3" waiting="1"/>
          <teleports total="4"/>
          <safety collisions="2"/>
          <vehicleTripStatistics count="5" speed="12.5" duration="30"
            waitingTime="2" timeLoss="4" routeLength="100"/>
        </statistics>"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "statistics.xml"
            path.write_text(statistics, encoding="utf-8")

            metrics = _statistics(path)

        self.assertEqual(metrics["teleports"], 4)
        self.assertEqual(metrics["collisions"], 2)

    def test_missing_teleport_metrics_fail_instead_of_reporting_zero(self):
        statistics = """<statistics>
          <performance realTimeFactor="3.0"/>
          <vehicles loaded="10" inserted="8" running="3" waiting="1"/>
          <safety collisions="0"/>
          <vehicleTripStatistics count="5" speed="12.5" duration="30"
            waitingTime="2" timeLoss="4" routeLength="100"/>
        </statistics>"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "statistics.xml"
            path.write_text(statistics, encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "missing required metrics"):
                _statistics(path)


class SimulationTemplateTests(unittest.TestCase):
    def test_configured_template_is_used_for_both_modes(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            template = root / "i75_template.sumocfg"
            template.write_text("<configuration/>", encoding="utf-8")

            for mode in ("smoke", "production"):
                with self.subTest(mode=mode):
                    self.assertEqual(
                        _simulation_template(
                            root,
                            {"config_template": "i75_template.sumocfg"},
                            root / "simulation",
                            mode,
                        ),
                        template,
                    )

    def test_default_templates_preserve_i4_output_paths(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "smoke_600.sumocfg").touch()
            (root / "combined.sumocfg").touch()

            self.assertEqual(
                _simulation_template(root, {}, root, "smoke"),
                root / "smoke_600.sumocfg",
            )
            self.assertEqual(
                _simulation_template(root, {}, root, "production"),
                root / "combined.sumocfg",
            )

    def test_missing_template_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)

            with self.assertRaisesRegex(FileNotFoundError, "template not found"):
                _simulation_template(
                    root,
                    {"config_template": "missing.sumocfg"},
                    root / "simulation",
                    "smoke",
                )


class SimulationRouteResolutionTests(unittest.TestCase):
    def test_config_run_does_not_fall_back_to_shared_stale_routes(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            stale_route = root / "outputs" / "routes.rou.xml"
            stale_route.parent.mkdir(parents=True)
            stale_route.write_text("<routes/>", encoding="utf-8")

            with self.assertRaisesRegex(
                FileNotFoundError,
                "Run-specific route files are missing",
            ):
                _routes_for_run(root, "runs", "run-1", ["EB"])


class ExecutionSmokeSimulationTests(unittest.TestCase):
    def test_execution_smoke_report_retains_artifact_lineage(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            template = root / "smoke_template.sumocfg"
            template.write_text(
                """<configuration>
                  <input>
                    <net-file value="network.net.xml"/>
                    <route-files value="routes.rou.xml"/>
                  </input>
                  <time>
                    <begin value="0"/><end value="1"/><step-length value="1"/>
                  </time>
                  <output>
                    <tripinfo-output value="tripinfo.xml"/>
                    <vehroute-output value="vehicle_routes.xml"/>
                    <summary-output value="summary.xml"/>
                    <statistic-output value="statistics.xml"/>
                  </output>
                </configuration>""",
                encoding="utf-8",
            )
            config_path = root / "corridor.yaml"
            config_path.write_text("test: true\n", encoding="utf-8")
            sumo = root / "sumo.exe"
            sumo.touch()
            network = root / "network.net.xml"
            network.write_text("<net/>", encoding="utf-8")
            routes = root / "routes.rou.xml"
            routes.write_text("<routes/>", encoding="utf-8")
            output = root / "g7"
            config = {
                "simulation": {
                    "smoke_duration": 600,
                    "step_length": 1,
                    "sumo_executable": str(sumo),
                    "smoke_config_template": template.name,
                },
                "outputs": {"simulation": "simulation"},
                "accepted_shortfalls": {},
            }

            def fake_sumo(command, **_kwargs):
                stats = output / "statistics.xml"
                stats.write_text(
                    """<statistics>
                      <performance realTimeFactor="3.0"/>
                      <vehicles loaded="10" inserted="10" running="0" waiting="0"/>
                      <teleports total="0"/>
                      <safety collisions="0"/>
                      <vehicleTripStatistics count="10" speed="12.5" duration="30"
                        waitingTime="2" timeLoss="4" routeLength="100"/>
                    </statistics>""",
                    encoding="utf-8",
                )
                return type("Completed", (), {"returncode": 0, "stdout": "", "stderr": ""})()

            with (
                patch("simulation_agent.load_corridor_config", return_value=config),
                patch("simulation_agent.subprocess.run", side_effect=fake_sumo),
            ):
                report = run_from_execution(
                    root,
                    config_path,
                    network,
                    routes,
                    output,
                    "network-artifact",
                    "route-artifact",
                )

            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["network_artifact_id"], "network-artifact")
            self.assertEqual(report["route_artifact_id"], "route-artifact")
            self.assertEqual(report["metrics"]["collisions"], 0)
            self.assertEqual(report["metrics"]["teleports"], 0)
            self.assertEqual(
                json.loads(
                    (output / "smoke_simulation_report.json").read_text(
                        encoding="utf-8"
                    )
                ),
                report,
            )
            generated_config = ET.parse(output / "smoke.sumocfg").getroot()
            self.assertEqual(
                generated_config.find("input/net-file").get("value"),
                str(network).replace("\\", "/"),
            )
            self.assertEqual(
                generated_config.find("input/route-files").get("value"),
                str(routes).replace("\\", "/"),
            )


class ExecutionProductionSimulationTests(unittest.TestCase):
    def test_production_report_binds_validation_and_uses_configured_duration(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            template = root / "production_template.sumocfg"
            template.write_text(
                """<configuration>
                  <input>
                    <net-file value="network.net.xml"/>
                    <route-files value="routes.rou.xml"/>
                  </input>
                  <time>
                    <begin value="0"/><end value="1"/><step-length value="1"/>
                  </time>
                  <output>
                    <tripinfo-output value="tripinfo.xml"/>
                    <vehroute-output value="vehicle_routes.xml"/>
                    <summary-output value="summary.xml"/>
                    <statistic-output value="statistics.xml"/>
                  </output>
                </configuration>""",
                encoding="utf-8",
            )
            config_path = root / "corridor.yaml"
            config_path.write_text("test: true\n", encoding="utf-8")
            sumo = root / "sumo.exe"
            sumo.touch()
            network = root / "network.net.xml"
            network.write_text("<net/>", encoding="utf-8")
            routes = root / "routes.rou.xml"
            routes.write_text("<routes/>", encoding="utf-8")
            output = root / "g9"
            config = {
                "simulation": {
                    "production_duration": 3600,
                    "step_length": 1,
                    "sumo_executable": str(sumo),
                    "production_config_template": template.name,
                },
                "outputs": {"simulation": "simulation"},
                "accepted_shortfalls": {},
            }

            def fake_sumo(_command, **_kwargs):
                (output / "statistics.xml").write_text(
                    """<statistics>
                      <performance realTimeFactor="3.0"/>
                      <vehicles loaded="10" inserted="10" running="0" waiting="0"/>
                      <teleports total="0"/>
                      <safety collisions="0"/>
                      <vehicleTripStatistics count="10" speed="12.5" duration="30"
                        waitingTime="2" timeLoss="4" routeLength="100"/>
                    </statistics>""",
                    encoding="utf-8",
                )
                return type(
                    "Completed",
                    (),
                    {"returncode": 0, "stdout": "", "stderr": ""},
                )()

            with (
                patch("simulation_agent.load_corridor_config", return_value=config),
                patch("simulation_agent.subprocess.run", side_effect=fake_sumo),
            ):
                report = run_production_from_execution(
                    root,
                    config_path,
                    network,
                    routes,
                    output,
                    "network-artifact",
                    "route-artifact",
                    "validation-artifact",
                )

            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["duration_s"], 3600)
            self.assertEqual(report["network_artifact_id"], "network-artifact")
            self.assertEqual(report["route_artifact_id"], "route-artifact")
            self.assertEqual(
                report["validation_artifact_id"],
                "validation-artifact",
            )
            self.assertEqual(report["metrics"]["collisions"], 0)
            self.assertEqual(report["metrics"]["teleports"], 0)
            self.assertTrue(
                (output / "production_simulation_report.json").is_file()
            )
            generated_config = ET.parse(output / "production.sumocfg").getroot()
            self.assertEqual(
                generated_config.find("time/end").get("value"),
                "3600",
            )


if __name__ == "__main__":
    unittest.main()
