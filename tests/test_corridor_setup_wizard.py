import hashlib
import json
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
I75_PROFILE_INPUTS = (
    Path("GIS data/aadt/aadt.shp"),
    Path("GIS data/truck_volume/truck_volume.shp"),
    Path("experiments/i75_corridor/network_v1/inputs/i75_corridor_sequence.geojson"),
    Path("experiments/i75_corridor/network_v1/network_buffered.net.xml"),
    Path("experiments/i75_corridor/demand_v1/boundary_demand.csv"),
    Path("experiments/i75_corridor/demand_v1/ramp_demand.csv"),
    Path("experiments/i75_corridor/network_v1/ramp_sumo_edge_mapping.json"),
    Path("experiments/i75_corridor/network_v1/ramp_inventory_verified.json"),
)
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from corridor_setup_wizard import create_app
from project_setup_agent import (
    PROJECT_SETUP_REQUIRED_AGENT_SCRIPTS,
    PROJECT_SETUP_REQUIRED_PATH_INPUTS,
)
from run_registry import open_registry, register_manifest


def valid_config(project_root: Path, *, include_schema_version: bool = True):
    inputs = {}
    for key in PROJECT_SETUP_REQUIRED_PATH_INPUTS:
        relative_path = Path("inputs") / f"{key}.csv"
        path = project_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("test input\n", encoding="utf-8")
        inputs[key] = str(relative_path)
    agents = {}
    for key in PROJECT_SETUP_REQUIRED_AGENT_SCRIPTS:
        relative_path = Path("agents") / f"{key}.py"
        path = project_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# test agent\n", encoding="utf-8")
        agents[key] = str(relative_path)

    config = {
        "project": {"id": "test-corridor", "name": "Test Corridor"},
        "network": {"type": "freeway"},
        "boundaries": {
            "north": {"name": "North", "active": True},
            "south": {"name": "South", "active": True},
            "east": {"name": "", "active": False},
            "west": {"name": "", "active": False},
        },
        "directions": {
            "NB": {
                "enabled": True,
                "origin_boundary": "south",
                "destination_boundary": "north",
                "origin_edges": ["origin-edge"],
                "destination_edges": ["destination-edge"],
                "origin_roadways": ["origin-road"],
                "destination_roadways": ["destination-road"],
            }
        },
        "inputs": inputs,
        "agents": agents,
        "simulation": {
            "smoke_duration": 600,
            "production_duration": 3600,
            "step_length": 1,
            "truck_share": 0.1,
        },
        "outputs": {"runs": "runs"},
    }
    if include_schema_version:
        config["schema_version"] = 1
    return config


class CorridorSetupWizardTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temporary_directory.name)
        self.config_directory = self.project_root / "configs"
        self.config_directory.mkdir()
        self.client = TestClient(create_app(self.project_root))

    def tearDown(self):
        self.client.close()
        self.temporary_directory.cleanup()

    def test_lists_and_loads_existing_legacy_configuration_without_rewriting(self):
        config = valid_config(self.project_root, include_schema_version=False)
        path = self.config_directory / "corridor.template.yaml"
        original_text = yaml.safe_dump(config, sort_keys=False)
        path.write_text(original_text, encoding="utf-8")

        listing = self.client.get("/api/configs")
        loaded = self.client.get("/api/configs/corridor.template.yaml")

        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()["configurations"], ["corridor.template.yaml"])
        self.assertEqual(loaded.status_code, 200)
        self.assertNotIn("schema_version", loaded.json()["config"])
        self.assertEqual(path.read_text(encoding="utf-8"), original_text)

    def test_readiness_uses_shared_profile_and_returns_versioned_yaml(self):
        config = valid_config(self.project_root, include_schema_version=False)

        response = self.client.post("/api/readiness", json={"config": config})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["report"]["status"], "READY")
        self.assertEqual(
            [warning["code"] for warning in payload["report"]["warnings"]],
            ["legacy_unversioned_config"],
        )
        self.assertEqual(payload["normalized_config"]["schema_version"], 1)
        self.assertIn("schema_version: 1", payload["yaml_preview"])

    def test_full_pipeline_profile_reports_missing_run_evidence(self):
        config = valid_config(self.project_root)
        config["simulation"]["sumo_executable"] = sys.executable

        response = self.client.post(
            "/api/readiness",
            json={
                "config": config,
                "profile": "full_pipeline",
                "target": "smoke",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["report"]["profile"],
            "freeway-corridor-full-pipeline",
        )
        self.assertEqual(response.json()["report"]["status"], "INCOMPLETE")
        self.assertIsNone(response.json().get("yaml_preview"))

    def test_dashboard_mounts_run_registry_and_serves_lineage_screen(self):
        manifest_path = self.project_root / "runs" / "demo-run" / "agent.json"
        manifest_path.parent.mkdir(parents=True)
        manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "run_id": "demo-run",
                    "execution_id": "execution-1",
                    "corridor_id": "test-corridor",
                    "workflow_id": "freeway-corridor-simulation",
                    "agent": "Project Setup Agent",
                    "status": "PASS",
                }
            ),
            encoding="utf-8",
        )
        connection = open_registry(self.project_root / "runs" / "runs.db")
        register_manifest(
            connection,
            json.loads(manifest_path.read_text(encoding="utf-8")),
            manifest_path,
        )
        connection.close()

        page = self.client.get("/")
        runs = self.client.get("/api/registry/runs")

        self.assertEqual(page.status_code, 200)
        self.assertIn("G0 preparation", page.text)
        self.assertIn("id=\"start-g0\"", page.text)
        self.assertIn("id=\"accept-g0\"", page.text)
        self.assertIn("id=\"auto-open-sumo-gui\"", page.text)
        self.assertIn("Run lineage", page.text)
        self.assertEqual(runs.status_code, 200)
        self.assertEqual(runs.json()[0]["execution_id"], "execution-1")

    def test_dashboard_launches_only_allowlisted_gated_workflow_commands(self):
        config = valid_config(self.project_root)
        config_path = self.config_directory / "test_corridor.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        runner_script = self.project_root / "src" / "workflow_runner.py"
        runner_script.parent.mkdir(parents=True)
        runner_script.write_text("# test runner\n", encoding="utf-8")

        class FinishedProcess:
            pid = 12345

            @staticmethod
            def poll():
                return 0

        with patch(
            "dashboard_workflow_control.subprocess.Popen",
            return_value=FinishedProcess(),
        ) as popen:
            started = self.client.post(
                "/api/workflows",
                json={
                    "filename": "test_corridor.yaml",
                    "run_id": "test-corridor-run",
                },
            )
            self.assertEqual(started.status_code, 202, started.text)
            job = started.json()
            self.assertEqual(job["status"], "STAGE_FINISHED")
            snapshot = self.project_root / job["config_snapshot"]
            self.assertEqual(snapshot.read_text(encoding="utf-8"), config_path.read_text(encoding="utf-8"))
            start_command = popen.call_args.args[0]
            self.assertIn("--project-root", start_command)
            self.assertIn("--run-id", start_command)
            self.assertIn("--execution-id", start_command)
            self.assertNotIn("--shell", start_command)
            self.assertFalse(popen.call_args.kwargs["shell"])

            stage = self.client.post(
                f"/api/workflows/{job['run_id']}/{job['execution_id']}/stages",
                json={"stage": "G9"},
            )
            self.assertEqual(stage.status_code, 202, stage.text)
            stage_command = popen.call_args.args[0]
            self.assertIn("--run-g9-production", stage_command)

            acceptance = self.client.post(
                f"/api/workflows/{job['run_id']}/{job['execution_id']}/acceptances",
                json={
                    "gate_id": "G8",
                    "accepted_artifact_id": "validation-artifact",
                    "accepted_sha256": "a" * 64,
                    "accepted_by": "reviewer",
                    "acceptance_notes": "Reviewed the exact validation report.",
                },
            )
            self.assertEqual(acceptance.status_code, 202, acceptance.text)
            acceptance_command = popen.call_args.args[0]
            self.assertIn("--resume-g8-acceptance", acceptance_command)
            self.assertIn("--accepted-artifact-id", acceptance_command)
            self.assertIn("validation-artifact", acceptance_command)

            g10_acceptance = self.client.post(
                f"/api/workflows/{job['run_id']}/{job['execution_id']}/acceptances",
                json={
                    "gate_id": "G10",
                    "accepted_traffic_artifact_id": "traffic-artifact",
                    "accepted_traffic_sha256": "b" * 64,
                    "accepted_scenario_artifact_id": "scenario-artifact",
                    "accepted_scenario_sha256": "c" * 64,
                    "accepted_by": "reviewer",
                    "acceptance_notes": "Reviewed both exact G10 reports.",
                },
            )
            self.assertEqual(g10_acceptance.status_code, 202, g10_acceptance.text)
            g10_command = popen.call_args.args[0]
            self.assertIn("--resume-g10-acceptance", g10_command)
            self.assertIn("--accepted-traffic-artifact-id", g10_command)
            self.assertIn("traffic-artifact", g10_command)
            self.assertIn("--accepted-scenario-artifact-id", g10_command)
            self.assertIn("scenario-artifact", g10_command)
            self.assertNotIn("--accepted-artifact-id", g10_command)

            calls_before_invalid_g10 = popen.call_count
            invalid_g10 = self.client.post(
                f"/api/workflows/{job['run_id']}/{job['execution_id']}/acceptances",
                json={
                    "gate_id": "G10",
                    "accepted_traffic_artifact_id": "traffic-artifact",
                    "accepted_by": "reviewer",
                    "acceptance_notes": "Missing traffic hash.",
                },
            )
            self.assertEqual(invalid_g10.status_code, 422)
            self.assertEqual(popen.call_count, calls_before_invalid_g10)

    def test_g9_can_open_verified_production_config_with_isolated_outputs(self):
        config = valid_config(self.project_root)
        sumo_executable = self.project_root / "sumo.exe"
        sumo_gui_executable = self.project_root / "sumo-gui.exe"
        sumo_executable.write_text("", encoding="utf-8")
        sumo_gui_executable.write_text("", encoding="utf-8")
        config["simulation"]["sumo_executable"] = str(sumo_executable)
        config_path = self.config_directory / "test_corridor.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        runner_script = self.project_root / "src" / "workflow_runner.py"
        runner_script.parent.mkdir(parents=True)
        runner_script.write_text("# test runner\n", encoding="utf-8")

        class FinishedProcess:
            pid = 12345

            @staticmethod
            def poll():
                return 0

        with patch(
            "dashboard_workflow_control.subprocess.Popen",
            side_effect=[FinishedProcess(), FinishedProcess(), FinishedProcess()],
        ) as popen:
            started = self.client.post(
                "/api/workflows",
                json={
                    "filename": "test_corridor.yaml",
                    "run_id": "test-corridor-run",
                },
            )
            self.assertEqual(started.status_code, 202, started.text)
            job = started.json()

            run_root = self.project_root / "runs" / (
                f"{job['run_id']}--{job['execution_id']}"
            )
            g9_root = run_root / "stages" / "g9"
            g9_root.mkdir(parents=True)
            (g9_root / "i10.net.xml").write_text("<net />", encoding="utf-8")
            (g9_root / "production.rou.xml").write_text(
                "<routes />",
                encoding="utf-8",
            )
            production_config = g9_root / "production.sumocfg"
            production_config.write_text(
                "<configuration>"
                "<input><net-file value=\"i10.net.xml\"/>"
                "<route-files value=\"production.rou.xml\"/></input>"
                "<output><tripinfo-output value=\"tripinfo.xml\"/>"
                "<summary-output value=\"summary.xml\"/></output>"
                "</configuration>",
                encoding="utf-8",
            )
            artifacts = {
                "run_id": job["run_id"],
                "execution_id": job["execution_id"],
                "artifacts": {
                    "production_simulation_config": {
                        "path": "stages/g9/production.sumocfg",
                        "sha256": hashlib.sha256(
                            production_config.read_bytes()
                        ).hexdigest(),
                    }
                },
            }
            (run_root / "artifacts.json").write_text(
                json.dumps(artifacts),
                encoding="utf-8",
            )

            response = self.client.post(
                f"/api/workflows/{job['run_id']}/{job['execution_id']}/stages",
                json={"stage": "G9", "auto_open_sumo_gui": True},
            )

        self.assertEqual(response.status_code, 202, response.text)
        completed = response.json()
        self.assertEqual(completed["status"], "STAGE_FINISHED")
        self.assertEqual(completed["sumo_gui_status"], "LAUNCHED")
        self.assertTrue(completed["sumo_gui_launch_attempted"])
        self.assertEqual(popen.call_count, 3)
        gui_command = popen.call_args.args[0]
        self.assertEqual(gui_command[0], str(sumo_gui_executable))
        self.assertEqual(gui_command[1], "-c")

        gui_config_path = self.project_root / completed["sumo_gui_config_path"]
        gui_config = ET.parse(gui_config_path).getroot()
        production_config_xml = ET.parse(production_config).getroot()
        gui_inputs = gui_config.find("input")
        original_inputs = production_config_xml.find("input")
        self.assertEqual(
            [element.get("value") for element in gui_inputs],
            [
                str(g9_root / "i10.net.xml"),
                str(g9_root / "production.rou.xml"),
            ],
        )
        self.assertEqual(
            [element.tag for element in gui_inputs],
            [element.tag for element in original_inputs],
        )
        output_paths = [Path(element.get("value")) for element in gui_config.find("output")]
        self.assertTrue(all(path.parent == gui_config_path.parent / "outputs" for path in output_paths))
        self.assertEqual(
            [element.get("value") for element in production_config_xml.find("output")],
            ["tripinfo.xml", "summary.xml"],
        )

    def test_failed_g9_skips_sumo_gui_auto_open(self):
        config = valid_config(self.project_root)
        config_path = self.config_directory / "test_corridor.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        runner_script = self.project_root / "src" / "workflow_runner.py"
        runner_script.parent.mkdir(parents=True)
        runner_script.write_text("# test runner\n", encoding="utf-8")

        class FinishedProcess:
            pid = 12345

            @staticmethod
            def poll():
                return 0

        class FailedProcess:
            pid = 12346

            @staticmethod
            def poll():
                return 1

        with patch(
            "dashboard_workflow_control.subprocess.Popen",
            side_effect=[FinishedProcess(), FailedProcess()],
        ) as popen:
            started = self.client.post(
                "/api/workflows",
                json={
                    "filename": "test_corridor.yaml",
                    "run_id": "test-corridor-run",
                },
            )
            job = started.json()
            response = self.client.post(
                f"/api/workflows/{job['run_id']}/{job['execution_id']}/stages",
                json={"stage": "G9", "auto_open_sumo_gui": True},
            )

        self.assertEqual(response.status_code, 202, response.text)
        failed = response.json()
        self.assertEqual(failed["status"], "STAGE_EXITED_NONZERO")
        self.assertEqual(failed["sumo_gui_status"], "SKIPPED")
        self.assertIn("did not finish successfully", failed["sumo_gui_message"])
        self.assertEqual(popen.call_count, 2)

    def test_sumo_gui_launch_error_does_not_change_successful_g9_status(self):
        config = valid_config(self.project_root)
        config_path = self.config_directory / "test_corridor.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        runner_script = self.project_root / "src" / "workflow_runner.py"
        runner_script.parent.mkdir(parents=True)
        runner_script.write_text("# test runner\n", encoding="utf-8")

        class FinishedProcess:
            pid = 12345

            @staticmethod
            def poll():
                return 0

        with patch(
            "dashboard_workflow_control.subprocess.Popen",
            side_effect=[FinishedProcess(), FinishedProcess()],
        ) as popen:
            started = self.client.post(
                "/api/workflows",
                json={
                    "filename": "test_corridor.yaml",
                    "run_id": "test-corridor-run",
                },
            )
            job = started.json()
            run_root = self.project_root / "runs" / (
                f"{job['run_id']}--{job['execution_id']}"
            )
            (run_root / "stages" / "g9").mkdir(parents=True)
            (run_root / "artifacts.json").write_text(
                json.dumps(
                    {
                        "run_id": job["run_id"],
                        "execution_id": job["execution_id"],
                        "artifacts": {},
                    }
                ),
                encoding="utf-8",
            )

            response = self.client.post(
                f"/api/workflows/{job['run_id']}/{job['execution_id']}/stages",
                json={"stage": "G9", "auto_open_sumo_gui": True},
            )

        self.assertEqual(response.status_code, 202, response.text)
        result = response.json()
        self.assertEqual(result["status"], "STAGE_FINISHED")
        self.assertEqual(result["return_code"], 0)
        self.assertEqual(result["sumo_gui_status"], "FAILED")
        self.assertIn("not registered", result["sumo_gui_message"])
        self.assertEqual(popen.call_count, 2)

    def test_sumo_gui_auto_open_is_rejected_for_non_g9_stages(self):
        config = valid_config(self.project_root)
        config_path = self.config_directory / "test_corridor.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        runner_script = self.project_root / "src" / "workflow_runner.py"
        runner_script.parent.mkdir(parents=True)
        runner_script.write_text("# test runner\n", encoding="utf-8")

        class FinishedProcess:
            pid = 12345

            @staticmethod
            def poll():
                return 0

        with patch(
            "dashboard_workflow_control.subprocess.Popen",
            return_value=FinishedProcess(),
        ) as popen:
            started = self.client.post(
                "/api/workflows",
                json={
                    "filename": "test_corridor.yaml",
                    "run_id": "test-corridor-run",
                },
            )
            job = started.json()
            response = self.client.post(
                f"/api/workflows/{job['run_id']}/{job['execution_id']}/stages",
                json={"stage": "G7", "auto_open_sumo_gui": True},
            )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(popen.call_count, 1)

    def test_dashboard_blocks_g0_workflow_until_network_and_inputs_are_accepted(self):
        config = valid_config(self.project_root)
        config["preparation"] = {"required": True, "run_id": "g0-pending"}
        config_path = self.config_directory / "g0_pending.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

        with patch("dashboard_workflow_control.subprocess.Popen") as popen:
            response = self.client.post(
                "/api/workflows",
                json={
                    "filename": "g0_pending.yaml",
                    "run_id": "g0-pending-workflow",
                },
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn("G0 network and input review", response.text)
        popen.assert_not_called()

    def test_dashboard_runs_g0_generation_and_separates_its_jobs_from_workflow_jobs(self):
        config = valid_config(self.project_root)
        config["network"]["freeway_name"] = "Test Freeway"
        for key in ("source_network", "gis_ramp_function", "gis_interchanges"):
            path = self.project_root / "inputs" / f"{key}.dat"
            path.write_text("raw input\n", encoding="utf-8")
            config["inputs"][key] = str(path.relative_to(self.project_root))
        config["inputs"]["sequence_roadways"] = ["main-road"]
        config_path = self.config_directory / "raw_corridor.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        script = self.project_root / "src" / "corridor_input_preparation.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# G0 script\n", encoding="utf-8")

        class FinishedProcess:
            pid = 12345

            @staticmethod
            def poll():
                return 0

        with patch(
            "dashboard_workflow_control.subprocess.Popen",
            return_value=FinishedProcess(),
        ) as popen:
            response = self.client.post(
                "/api/g0/preparations",
                json={"filename": "raw_corridor.yaml", "run_id": "g0-dashboard-run"},
            )
            self.assertEqual(response.status_code, 202, response.text)
            job = response.json()

            g0_jobs = self.client.get("/api/g0/preparations/jobs")
            workflow_jobs = self.client.get("/api/workflows/jobs")

        self.assertEqual(job["operation"], "G0_PREPARATION")
        self.assertEqual(job["status"], "STAGE_FINISHED")
        command = popen.call_args.args[0]
        self.assertIn(str(script), command)
        self.assertIn("--prepared-config", command)
        self.assertEqual(g0_jobs.status_code, 200)
        self.assertEqual(len(g0_jobs.json()), 1)
        self.assertEqual(workflow_jobs.json(), [])

    def test_dashboard_reviews_g0_candidates_before_acceptance(self):
        config = valid_config(self.project_root)
        config["network"]["freeway_name"] = "Test Freeway"
        for key in ("source_network", "gis_ramp_function", "gis_interchanges"):
            path = self.project_root / "inputs" / f"{key}.dat"
            path.write_text("raw input\n", encoding="utf-8")
            config["inputs"][key] = str(path.relative_to(self.project_root))
        config["inputs"]["sequence_roadways"] = ["main-road"]
        config_path = self.config_directory / "raw_corridor.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        script = self.project_root / "src" / "corridor_input_preparation.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# G0 script\n", encoding="utf-8")

        class FinishedProcess:
            pid = 12345

            @staticmethod
            def poll():
                return 0

        output_keys = (
            "corridor_sequence",
            "corridor_network",
            "boundary_demand",
            "ramp_inventory",
            "ramp_mapping",
            "interchange_inventory",
            "ramp_review_candidates",
        )

        def fake_popen(command, cwd, stdout, stderr, shell):
            if "--prepared-config" in command:
                run_id = command[command.index("--run-id") + 1]
                prepared_config_path = self.project_root / command[
                    command.index("--prepared-config") + 1
                ]
                stage = self.project_root / "runs" / run_id / "G0"
                candidates = stage / "candidates"
                candidates.mkdir(parents=True)
                generated = {}
                for key in output_keys:
                    suffix = ".net.xml" if key == "corridor_network" else ".csv"
                    candidate_path = candidates / f"{key}{suffix}"
                    candidate_path.write_text(f"{key}\n", encoding="utf-8")
                    relative = candidate_path.relative_to(self.project_root).as_posix()
                    generated[key] = {
                        "path": relative,
                        "sha256": hashlib.sha256(candidate_path.read_bytes()).hexdigest(),
                    }
                manifest = {
                    "schema_version": 1,
                    "status": "PENDING_REVIEW",
                    "corridor_id": "test-corridor",
                    "run_id": run_id,
                    "generated_outputs": generated,
                    "review_required": ["Review candidate geometry and network."],
                }
                manifest_path = stage / "preparation_manifest.json"
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                prepared = yaml.safe_load(
                    (self.project_root / command[command.index("--config") + 1]).read_text(
                        encoding="utf-8"
                    )
                )
                prepared["inputs"]["corridor_network"] = generated["corridor_network"]["path"]
                prepared["inputs"]["preparation_manifest"] = manifest_path.relative_to(
                    self.project_root
                ).as_posix()
                prepared_config_path.write_text(
                    yaml.safe_dump(prepared),
                    encoding="utf-8",
                )
            else:
                accepted_config_path = self.project_root / command[
                    command.index("--accepted-config") + 1
                ]
                accepted_config_path.write_text("accepted: true\n", encoding="utf-8")
            return FinishedProcess()

        with patch(
            "dashboard_workflow_control.subprocess.Popen",
            side_effect=fake_popen,
        ) as popen:
            started = self.client.post(
                "/api/g0/preparations",
                json={"filename": "raw_corridor.yaml", "run_id": "g0-review-run"},
            )
            self.assertEqual(started.status_code, 202, started.text)
            generation_job = started.json()

            candidates = self.client.get(
                f"/api/g0/preparations/jobs/{generation_job['execution_id']}/candidates"
            )
            self.assertEqual(candidates.status_code, 200, candidates.text)
            self.assertEqual(len(candidates.json()["candidates"]), len(output_keys))
            reviewed_hashes = {
                item["key"]: item["current_sha256"]
                for item in candidates.json()["candidates"]
            }

            acceptance_url = (
                f"/api/g0/preparations/jobs/{generation_job['execution_id']}/acceptance"
            )
            unconfirmed = self.client.post(
                acceptance_url,
                json={
                    "reviewer": "reviewer",
                    "review_notes": "Reviewed the inputs and network.",
                    "reviewed_output_sha256": reviewed_hashes,
                },
            )
            self.assertEqual(unconfirmed.status_code, 422)
            self.assertEqual(popen.call_count, 1)

            changed_path = Path(candidates.json()["candidates"][0]["path"])
            changed_path.write_text("changed after review\n", encoding="utf-8")
            stale_review = self.client.post(
                acceptance_url,
                json={
                    "reviewer": "reviewer",
                    "review_notes": "Reviewed the inputs and network.",
                    "reviewed_output_sha256": reviewed_hashes,
                    "review_confirmed": True,
                },
            )
            self.assertEqual(stale_review.status_code, 409)
            self.assertIn("changed since review", stale_review.text)
            self.assertEqual(popen.call_count, 1)

            refreshed = self.client.get(
                f"/api/g0/preparations/jobs/{generation_job['execution_id']}/candidates"
            )
            reviewed_hashes = {
                item["key"]: item["current_sha256"]
                for item in refreshed.json()["candidates"]
            }
            accepted = self.client.post(
                acceptance_url,
                json={
                    "reviewer": "reviewer",
                    "review_notes": "Reviewed GIS, mapping candidates, and network in NetEdit.",
                    "reviewed_output_sha256": reviewed_hashes,
                    "review_confirmed": True,
                },
            )

        self.assertEqual(accepted.status_code, 202, accepted.text)
        self.assertEqual(accepted.json()["operation"], "G0_ACCEPTANCE")
        self.assertEqual(accepted.json()["status"], "STAGE_FINISHED")
        self.assertTrue(
            (self.config_directory / accepted.json()["accepted_config_filename"]).is_file()
        )
        self.assertIn("--accept-network", popen.call_args.args[0])
        self.assertIn("--expected-output-sha256-json", popen.call_args.args[0])

    def test_dashboard_rejects_modified_configuration_snapshot(self):
        config = valid_config(self.project_root)
        config_path = self.config_directory / "test_corridor.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        runner_script = self.project_root / "src" / "workflow_runner.py"
        runner_script.parent.mkdir(parents=True)
        runner_script.write_text("# test runner\n", encoding="utf-8")

        class FinishedProcess:
            pid = 12345

            @staticmethod
            def poll():
                return 0

        with patch(
            "dashboard_workflow_control.subprocess.Popen",
            return_value=FinishedProcess(),
        ) as popen:
            started = self.client.post(
                "/api/workflows",
                json={
                    "filename": "test_corridor.yaml",
                    "run_id": "snapshot-run",
                },
            )
            self.assertEqual(started.status_code, 202, started.text)
            job = started.json()
            snapshot = self.project_root / job["config_snapshot"]
            snapshot.write_text("tampered\n", encoding="utf-8")

            stage = self.client.post(
                f"/api/workflows/{job['run_id']}/{job['execution_id']}/stages",
                json={"stage": "G9"},
            )

        self.assertEqual(stage.status_code, 409)
        self.assertEqual(
            stage.json()["detail"],
            "Workflow configuration snapshot checksum does not match",
        )
        self.assertEqual(popen.call_count, 1)

    def test_dashboard_restart_marks_running_jobs_unknown_and_blocks_resume(self):
        config = valid_config(self.project_root)
        config_path = self.config_directory / "test_corridor.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        runner_script = self.project_root / "src" / "workflow_runner.py"
        runner_script.parent.mkdir(parents=True)
        runner_script.write_text("# test runner\n", encoding="utf-8")

        class RunningProcess:
            pid = 12345

            @staticmethod
            def poll():
                return None

        with patch(
            "dashboard_workflow_control.subprocess.Popen",
            return_value=RunningProcess(),
        ) as popen:
            started = self.client.post(
                "/api/workflows",
                json={
                    "filename": "test_corridor.yaml",
                    "run_id": "restart-run",
                },
            )
        self.assertEqual(started.status_code, 202, started.text)
        job = started.json()
        self.assertEqual(job["status"], "RUNNING")
        self.assertEqual(popen.call_count, 1)

        restarted_client = TestClient(create_app(self.project_root))
        try:
            jobs = restarted_client.get("/api/workflows/jobs")
            self.assertEqual(jobs.status_code, 200)
            self.assertEqual(jobs.json()[0]["status"], "STATUS_UNKNOWN")

            stage = restarted_client.post(
                f"/api/workflows/{job['run_id']}/{job['execution_id']}/stages",
                json={"stage": "G9"},
            )
        finally:
            restarted_client.close()

        self.assertEqual(stage.status_code, 409)
        self.assertIn("state is unknown", stage.json()["detail"])

    def test_dashboard_rejects_workflow_start_when_setup_is_blocked(self):
        config = valid_config(self.project_root)
        config["inputs"].pop("ramp_mapping")
        config_path = self.config_directory / "blocked.yaml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

        with patch("dashboard_workflow_control.subprocess.Popen") as popen:
            response = self.client.post(
                "/api/workflows",
                json={"filename": "blocked.yaml", "run_id": "blocked-run"},
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn("readiness", response.json()["detail"]["message"].lower())
        popen.assert_not_called()

    def test_project_setup_readiness_requires_and_checks_all_agent_scripts(self):
        config = valid_config(self.project_root)
        config["agents"].pop("report")

        response = self.client.post("/api/readiness", json={"config": config})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["report"]["status"], "BLOCKED")
        self.assertIn(
            "required_agent_script_missing",
            {item["code"] for item in response.json()["report"]["blockers"]},
        )

    @unittest.skipUnless(
        shutil.which("sumo")
        and all((PROJECT_ROOT / path).is_file() for path in I75_PROFILE_INPUTS),
        "needs SUMO and the I-75 profile inputs",
    )
    def test_i75_profile_is_ready_in_project_setup_wizard(self):
        config_path = PROJECT_ROOT / "configs" / "i75_corridor.yaml"
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        with TestClient(create_app(PROJECT_ROOT)) as client:
            response = client.post(
                "/api/readiness",
                json={"config": config},
            )

        self.assertEqual(response.status_code, 200)
        report = response.json()["report"]
        self.assertEqual(report["status"], "READY", report["blockers"])

    def test_execution_selection_requires_a_run_id(self):
        config = valid_config(self.project_root)
        config["simulation"]["sumo_executable"] = sys.executable

        response = self.client.post(
            "/api/readiness",
            json={
                "config": config,
                "profile": "full_pipeline",
                "execution_id": "attempt-2",
            },
        )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()["detail"],
            "execution_id requires a selected run_id.",
        )

    def test_saves_new_v1_yaml_and_never_overwrites_existing_files(self):
        original = self.config_directory / "corridor.yaml"
        original.write_text("preserve: this\n", encoding="utf-8")
        config = valid_config(self.project_root)

        saved = self.client.post(
            "/api/configs",
            json={"filename": "new_corridor.yaml", "config": config},
        )
        conflict = self.client.post(
            "/api/configs",
            json={"filename": "new_corridor.yaml", "config": config},
        )

        self.assertEqual(saved.status_code, 201)
        self.assertEqual(saved.json()["report"]["status"], "READY")
        saved_config = yaml.safe_load(
            (self.config_directory / "new_corridor.yaml").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(saved_config["schema_version"], 1)
        self.assertEqual(original.read_text(encoding="utf-8"), "preserve: this\n")
        self.assertEqual(conflict.status_code, 409)

    def test_allows_saving_a_blocked_draft_and_reports_blockers(self):
        config = valid_config(self.project_root)
        config["inputs"].pop("ramp_mapping")

        response = self.client.post(
            "/api/configs",
            json={"filename": "incomplete.yaml", "config": config},
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["report"]["status"], "BLOCKED")
        self.assertIn(
            "required_input_missing",
            {item["code"] for item in response.json()["report"]["blockers"]},
        )

    def test_rejects_unsafe_names_and_unsupported_schema_versions(self):
        config = valid_config(self.project_root)
        unsafe_name = self.client.post(
            "/api/configs",
            json={"filename": "../outside.yaml", "config": config},
        )
        future_version = dict(config, schema_version=2)
        unsupported_save = self.client.post(
            "/api/configs",
            json={"filename": "future.yaml", "config": future_version},
        )
        (self.config_directory / "future.yaml").write_text(
            "schema_version: 2\n", encoding="utf-8"
        )
        unsupported_load = self.client.get("/api/configs/future.yaml")

        self.assertEqual(unsafe_name.status_code, 422)
        self.assertEqual(unsupported_save.status_code, 422)
        self.assertEqual(unsupported_load.status_code, 422)
        self.assertFalse((self.project_root / "outside.yaml").exists())

    def test_readiness_reports_future_version_as_a_blocker(self):
        config = valid_config(self.project_root)
        config["schema_version"] = 2

        response = self.client.post("/api/readiness", json={"config": config})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["report"]["status"], "BLOCKED")
        self.assertIsNone(response.json()["yaml_preview"])
        self.assertEqual(
            response.json()["report"]["blockers"][0]["code"],
            "unsupported_schema_version",
        )


if __name__ == "__main__":
    unittest.main()
