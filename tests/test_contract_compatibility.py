import json
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from api import create_app
from run_registry import open_registry, register_manifest


FIXTURE_PATH = (
    Path(__file__).parent
    / "fixtures"
    / "contract_compatibility_cases.json"
)


class HistoricalContractCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temporary_directory.name)
        self.database = self.project_root / "runs.db"
        self.cases = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        connection = open_registry(self.database)

        for case in self.cases:
            run_root = self.project_root / "runs" / case["storage_root"]
            if case["manifest_layout"] == "nested_records":
                record_directory = (
                    run_root / "records" / case["source_run_id"]
                )
            else:
                record_directory = run_root
            record_directory.mkdir(parents=True, exist_ok=True)

            artifact_path = run_root / case["artifact_path"]
            artifact_path.parent.mkdir(parents=True, exist_ok=True)
            artifact_path.write_text(
                json.dumps(case["artifact_payload"]),
                encoding="utf-8",
            )

            artifact_entry = {
                "path": (
                    Path("runs")
                    / case["storage_root"]
                    / case["artifact_path"]
                ).as_posix(),
                "producer": case.get("artifact_producer", case["agent"]),
            }
            if case["entry_scope"] == "run_scoped":
                artifact_entry["run_id"] = case["source_run_id"]
                artifact_entry["scope"] = "run"

            artifact_manifest = {
                "schema_version": 1,
                "run_id": case["source_run_id"],
                "artifacts": {
                    case["artifact_name"]: artifact_entry,
                },
            }
            (record_directory / "artifacts.json").write_text(
                json.dumps(artifact_manifest),
                encoding="utf-8",
            )

            agent_manifest = {
                "run_id": case["source_run_id"],
                "corridor_id": case["corridor_id"],
                "agent": case["agent"],
                "status": case["agent_status"],
                "input_files": [],
                "output_files": [str(artifact_path)],
                "warnings": [],
                "accepted_shortfalls": {},
                "errors": [],
            }
            agent_manifest_path = (
                record_directory / "project_setup.json"
                if case["manifest_layout"] == "nested_records"
                else record_directory / "validation_agent.json"
            )
            agent_manifest_path.write_text(
                json.dumps(agent_manifest),
                encoding="utf-8",
            )
            case["physical_run_root"] = run_root
            case["agent_manifest_path"] = agent_manifest_path
            if case["indexed"]:
                register_manifest(
                    connection,
                    agent_manifest,
                    agent_manifest_path,
                )

        connection.close()
        self.client = TestClient(
            create_app(self.database, project_root=self.project_root)
        )

    def tearDown(self):
        self.client.close()
        self.temporary_directory.cleanup()

    def test_indexed_historical_layouts_serve_registered_artifacts(self):
        indexed_cases = [case for case in self.cases if case["indexed"]]
        self.assertEqual(len(indexed_cases), 3)

        for case in indexed_cases:
            with self.subTest(case=case["case_id"]):
                artifact = self.client.get(
                    f"/runs/{case['source_run_id']}/artifacts/"
                    f"{case['artifact_name']}"
                )
                self.assertEqual(artifact.status_code, 200)
                self.assertEqual(artifact.json(), case["artifact_payload"])

                run = self.client.get(f"/runs/{case['source_run_id']}")
                self.assertEqual(run.status_code, 200)
                self.assertEqual(run.json()["corridor_id"], case["corridor_id"])

    def test_unindexed_filesystem_run_is_not_api_visible(self):
        case = next(case for case in self.cases if not case["indexed"])
        self.assertTrue(case["physical_run_root"].is_dir())
        self.assertTrue(case["agent_manifest_path"].is_file())

        run = self.client.get(f"/runs/{case['source_run_id']}")
        artifact = self.client.get(
            f"/runs/{case['source_run_id']}/artifacts/"
            f"{case['artifact_name']}"
        )
        self.assertEqual(run.status_code, 404)
        self.assertEqual(artifact.status_code, 404)

    def test_acceptance_scope_is_preserved_in_artifact_payload(self):
        case = next(
            case
            for case in self.cases
            if case["case_id"] == "i75-mapped-network"
        )
        response = self.client.get(
            f"/runs/{case['source_run_id']}/artifacts/"
            f"{case['artifact_name']}"
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            payload["acceptance_scope"],
            "network baseline only",
        )
        self.assertEqual(
            payload["simulation_acceptance"]["status"],
            "not_replaced",
        )

    def test_i75_accepted_baseline_keeps_later_scenario_event_separate(self):
        case = next(
            case
            for case in self.cases
            if case["case_id"] == "i75-accepted-simulation"
        )
        response = self.client.get(
            f"/runs/{case['source_run_id']}/artifacts/"
            f"{case['artifact_name']}"
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            payload["accepted_simulation_metrics"]["production_collisions"],
            0,
        )
        self.assertEqual(
            payload["post_acceptance_scenario_recheck"]["demand_20pct"][
                "status"
            ],
            "SAFETY_EVENT_DETECTED",
        )
        self.assertFalse(
            payload["post_acceptance_scenario_recheck"][
                "production_baseline_changed"
            ]
        )


if __name__ == "__main__":
    unittest.main()
