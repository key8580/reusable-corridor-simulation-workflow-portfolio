import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from api import create_app
from run_registry import (
    open_registry,
    open_registry_readonly,
    register_manifest,
    register_scenarios,
)


class ReadServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temporary_directory.name)
        self.database = self.project_root / "runs.db"
        connection = open_registry(self.database)
        register_manifest(
            connection,
            {
                "schema_version": 1,
                "run_id": "demo-run",
                "corridor_id": "i4",
                "workflow_id": "freeway-workflow",
                "execution_id": "execution-1",
                "agent": "Data Agent",
                "status": "PASS",
                "runtime_seconds": 1.25,
                "input_files": ["input.csv"],
                "output_files": ["data.json"],
                "warnings": [],
                "accepted_shortfalls": {},
            },
            "data_agent.json",
        )
        register_manifest(
            connection,
            {
                "schema_version": 1,
                "run_id": "demo-run",
                "corridor_id": "i4",
                "workflow_id": "freeway-workflow",
                "execution_id": "execution-1",
                "agent": "Route Agent",
                "status": "CONDITIONAL_PASS",
                "runtime_seconds": 2.5,
                "input_files": ["od.csv"],
                "output_files": ["routes.xml"],
                "warnings": ["Accepted route shortfall"],
                "accepted_shortfalls": {"route_veh_h": 1.0},
            },
            "route_agent.json",
        )
        register_scenarios(
            connection,
            "demo-run",
            [
                {
                    "scenario": "demand_10pct",
                    "demand_multiplier": 1.1,
                    "duration_seconds": 3600,
                    "status": "CONDITIONAL_PASS",
                }
            ],
        )
        connection.close()

        self.artifact_path = (
            self.project_root
            / "runs"
            / "demo-run"
            / "scenario_paired_multiseed"
            / "paired_scenario_comparison.json"
        )
        self.artifact_path.parent.mkdir(parents=True)
        self.artifact_payload = {
            "report_type": "paired_seed_scenario_comparison",
            "scenarios": [
                {"name": "demand_20pct", "status": "SAFETY_EVENT_DETECTED"}
            ],
        }
        self.artifact_path.write_text(
            json.dumps(self.artifact_payload),
            encoding="utf-8",
        )
        artifact_manifest = {
            "schema_version": 1,
            "run_id": "demo-run",
            "artifacts": {
                "paired_seed_scenario_comparison": {
                    "path": (
                        "runs/demo-run/scenario_paired_multiseed/"
                        "paired_scenario_comparison.json"
                    ),
                    "producer": "Safety Diagnostics",
                }
            },
        }
        manifest_path = self.project_root / "runs" / "demo-run" / "artifacts.json"
        manifest_path.write_text(
            json.dumps(artifact_manifest),
            encoding="utf-8",
        )
        self.client = TestClient(
            create_app(self.database, project_root=self.project_root)
        )

    def tearDown(self):
        self.client.close()
        self.temporary_directory.cleanup()

    def write_v2_artifact_manifest(self):
        artifact_bytes = self.artifact_path.read_bytes()
        manifest_path = self.project_root / "runs" / "demo-run" / "artifacts.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "workflow_id": "freeway-workflow",
                    "execution_id": "execution-1",
                    "run_id": "demo-run",
                    "corridor_id": "i4",
                    "run_root": "runs/demo-run",
                    "artifacts": {
                        "paired_seed_scenario_comparison": {
                            "artifact_id": "artifact-1",
                            "path": (
                                "scenario_paired_multiseed/"
                                "paired_scenario_comparison.json"
                            ),
                            "producer": "Safety Diagnostics",
                            "media_type": "application/json",
                            "sha256": hashlib.sha256(artifact_bytes).hexdigest(),
                            "scope": "run",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

    def test_read_endpoints_return_registry_data(self):
        status = self.client.get("/status")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["database"], "connected")

        runs = self.client.get("/runs").json()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["run_id"], "demo-run")
        self.assertIsNone(runs[0]["scenario"])
        self.assertEqual(runs[0]["agent_count"], 2)
        self.assertEqual(runs[0]["passed_agents"], 1)
        self.assertEqual(runs[0]["conditional_agents"], 1)

        agents = self.client.get("/runs/demo-run/agents").json()
        self.assertEqual(
            [manifest["agent"] for manifest in agents],
            ["Data Agent", "Route Agent"],
        )

        scenarios = self.client.get("/runs/demo-run/scenarios").json()
        self.assertEqual(
            scenarios,
            [
                {
                    "scenario": "demand_10pct",
                    "demand_multiplier": 1.1,
                    "duration_seconds": 3600,
                    "status": "CONDITIONAL_PASS",
                }
            ],
        )

        artifact = self.client.get(
            "/runs/demo-run/artifacts/paired_seed_scenario_comparison"
        )
        self.assertEqual(artifact.status_code, 200)
        self.assertEqual(artifact.json(), self.artifact_payload)

    def test_run_not_found_and_pagination_validation(self):
        self.assertEqual(self.client.get("/runs/missing").status_code, 404)
        self.assertEqual(self.client.get("/runs/missing/agents").status_code, 404)
        self.assertEqual(self.client.get("/runs/missing/scenarios").status_code, 404)
        self.assertEqual(
            self.client.get(
                "/runs/missing/artifacts/paired_seed_scenario_comparison"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                "/runs/demo-run/artifacts/not_registered"
            ).status_code,
            404,
        )
        self.assertEqual(self.client.get("/runs?limit=0").status_code, 422)

    def test_artifact_endpoint_resolves_nested_run_directory(self):
        run_id = "nested-run"
        run_directory = self.project_root / "runs" / "dated-run"
        record_directory = run_directory / "records" / run_id
        record_directory.mkdir(parents=True)
        manifest_path = record_directory / "project_setup.json"
        run_manifest = {
            "run_id": run_id,
            "corridor_id": "i75",
            "agent": "Project Setup Agent",
            "status": "PASS",
        }
        manifest_path.write_text(json.dumps(run_manifest), encoding="utf-8")

        artifact_path = run_directory / "outputs" / "acceptance.json"
        artifact_path.parent.mkdir(parents=True)
        artifact_payload = {"acceptance_status": "accepted"}
        artifact_path.write_text(json.dumps(artifact_payload), encoding="utf-8")
        artifact_manifest = {
            "schema_version": 1,
            "run_id": run_id,
            "artifacts": {
                "baseline_acceptance": {
                    "path": "runs/dated-run/outputs/acceptance.json",
                    "producer": "Baseline Acceptance",
                }
            },
        }
        (record_directory / "artifacts.json").write_text(
            json.dumps(artifact_manifest),
            encoding="utf-8",
        )

        connection = open_registry(self.database)
        register_manifest(connection, run_manifest, manifest_path)
        connection.close()

        response = self.client.get(
            f"/runs/{run_id}/artifacts/baseline_acceptance"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), artifact_payload)

    def test_artifact_endpoint_rejects_paths_outside_run_directory(self):
        outside_artifact = self.project_root / "outside.json"
        outside_artifact.write_text('{"private": true}', encoding="utf-8")
        manifest_path = self.project_root / "runs" / "demo-run" / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["artifacts"]["paired_seed_scenario_comparison"]["path"] = (
            "outside.json"
        )
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        response = self.client.get(
            "/runs/demo-run/artifacts/paired_seed_scenario_comparison"
        )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.json(),
            {"detail": "Stored run artifact path is invalid"},
        )

    def test_artifact_endpoint_reads_v2_and_checks_its_checksum(self):
        self.write_v2_artifact_manifest()

        response = self.client.get(
            "/runs/demo-run/artifacts/paired_seed_scenario_comparison"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), self.artifact_payload)

        self.artifact_path.write_text('{"modified": true}', encoding="utf-8")
        response = self.client.get(
            "/runs/demo-run/artifacts/paired_seed_scenario_comparison"
        )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.json(),
            {"detail": "Stored run artifact checksum does not match manifest"},
        )

    def test_lineage_endpoint_verifies_artifacts_and_links_exact_acceptance(self):
        self.write_v2_artifact_manifest()
        manifest_path = self.project_root / "runs" / "demo-run" / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        source = manifest["artifacts"]["paired_seed_scenario_comparison"]
        acceptance_path = self.project_root / "runs" / "demo-run" / "acceptance.json"
        acceptance_payload = {
            "schema_version": 1,
            "corridor_id": "i4",
            "decisions": [
                {
                    "scope": "workflow_baseline",
                    "status": "accepted",
                    "gate_id": "G8",
                    "subject": {
                        "artifact_id": source["artifact_id"],
                        "sha256": source["sha256"],
                    },
                    "accepted_by": "reviewer",
                    "accepted_at": "2026-11-29T12:00:00Z",
                    "review_notes": "Reviewed the exact report.",
                    "conditions": ["Accepted shortfall remains."],
                }
            ],
        }
        acceptance_bytes = json.dumps(acceptance_payload).encode("utf-8")
        acceptance_path.write_bytes(acceptance_bytes)
        manifest["artifacts"]["workflow_acceptance_g8"] = {
            "artifact_id": "acceptance-artifact",
            "path": "acceptance.json",
            "producer": "Workflow Acceptance Recorder",
            "media_type": "application/json",
            "sha256": hashlib.sha256(acceptance_bytes).hexdigest(),
            "scope": "run",
            "inputs": [source["artifact_id"]],
        }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        response = self.client.get(
            "/runs/demo-run/lineage",
            params={"execution_id": "execution-1"},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["lineage_status"], "VERIFIED")
        self.assertEqual(
            payload["identity_verification_status"],
            "VERIFIED",
        )
        self.assertEqual(payload["identity"]["workflow_id"], "freeway-workflow")
        self.assertEqual(payload["identity"]["execution_id"], "execution-1")
        acceptance = next(
            item
            for item in payload["artifacts"]
            if item["name"] == "workflow_acceptance_g8"
        )
        self.assertEqual(acceptance["checksum_status"], "VERIFIED")
        self.assertEqual(
            acceptance["inputs"],
            [
                {
                    "artifact_id": source["artifact_id"],
                    "name": "paired_seed_scenario_comparison",
                    "resolved": True,
                }
            ],
        )
        decision = payload["acceptances"][0]["decisions"][0]
        self.assertEqual(decision["gate_id"], "G8")
        self.assertEqual(decision["accepted_by"], "reviewer")
        self.assertEqual(
            decision["subject"]["artifact_id"],
            source["artifact_id"],
        )

        self.artifact_path.write_text('{"tampered": true}', encoding="utf-8")
        tampered = self.client.get(
            "/runs/demo-run/lineage",
            params={"execution_id": "execution-1"},
        )
        self.assertEqual(tampered.status_code, 500)
        self.assertEqual(
            tampered.json(),
            {"detail": "Stored run artifact checksum does not match manifest"},
        )

    def test_lineage_stream_verifies_non_json_artifact_checksums(self):
        self.write_v2_artifact_manifest()
        artifact_path = self.project_root / "runs" / "demo-run" / "statistics.xml"
        artifact_bytes = b"<statistics>" + (b"x" * (1024 * 1024 + 17)) + b"</statistics>"
        artifact_path.write_bytes(artifact_bytes)
        manifest_path = self.project_root / "runs" / "demo-run" / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["artifacts"]["simulation_statistics"] = {
            "artifact_id": "statistics-artifact",
            "path": "statistics.xml",
            "producer": "Simulation Agent",
            "media_type": "application/xml",
            "sha256": hashlib.sha256(artifact_bytes).hexdigest(),
            "scope": "run",
        }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        response = self.client.get(
            "/runs/demo-run/lineage",
            params={"execution_id": "execution-1"},
        )

        self.assertEqual(response.status_code, 200)
        artifact = next(
            item
            for item in response.json()["artifacts"]
            if item["name"] == "simulation_statistics"
        )
        self.assertEqual(artifact["checksum_status"], "VERIFIED")
        self.assertEqual(response.json()["lineage_status"], "VERIFIED")

        artifact_path.write_bytes(b"<statistics>tampered</statistics>")
        tampered = self.client.get(
            "/runs/demo-run/lineage",
            params={"execution_id": "execution-1"},
        )
        self.assertEqual(tampered.status_code, 500)
        self.assertEqual(
            tampered.json(),
            {"detail": "Stored run artifact checksum does not match manifest"},
        )

    def test_lineage_labels_incomplete_agent_identity_without_hiding_artifacts(self):
        connection = open_registry(self.database)
        row = connection.execute(
            "SELECT manifest_json FROM runs WHERE run_id=? AND agent=?",
            ("demo-run", "Route Agent"),
        ).fetchone()
        indexed_manifest = json.loads(row["manifest_json"])
        indexed_manifest.pop("execution_id")
        connection.execute(
            "UPDATE runs SET manifest_json=? WHERE run_id=? AND agent=?",
            (
                json.dumps(indexed_manifest),
                "demo-run",
                "Route Agent",
            ),
        )
        connection.commit()
        connection.close()
        self.write_v2_artifact_manifest()

        response = self.client.get(
            "/runs/demo-run/lineage",
            params={"execution_id": "execution-1"},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["lineage_status"], "PARTIALLY_VERIFIED")
        self.assertEqual(
            payload["identity_verification_status"],
            "UNAVAILABLE",
        )
        self.assertEqual(
            payload["artifacts"][0]["checksum_status"],
            "VERIFIED",
        )
        self.assertEqual(len(payload["agents"]), 2)

    def test_v2_artifact_rejects_mismatched_indexed_execution(self):
        connection = open_registry(self.database)
        row = connection.execute(
            "SELECT manifest_json FROM runs WHERE run_id=? AND agent=?",
            ("demo-run", "Route Agent"),
        ).fetchone()
        indexed_manifest = json.loads(row["manifest_json"])
        indexed_manifest["execution_id"] = "different-execution"
        connection.execute(
            "UPDATE runs SET manifest_json=? WHERE run_id=? AND agent=?",
            (
                json.dumps(indexed_manifest),
                "demo-run",
                "Route Agent",
            ),
        )
        connection.commit()
        connection.close()

        self.write_v2_artifact_manifest()

        response = self.client.get(
            "/runs/demo-run/artifacts/paired_seed_scenario_comparison"
        )
        lineage_response = self.client.get(
            "/runs/demo-run/lineage",
            params={"execution_id": "execution-1"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(lineage_response.status_code, 409)
        self.assertEqual(
            response.json(),
            {
                "detail": (
                    "Run artifact manifest identity does not match "
                    "indexed agent manifests"
                )
            },
        )

    def test_v2_artifact_rejects_indexed_manifest_without_contract_identity(self):
        connection = open_registry(self.database)
        row = connection.execute(
            "SELECT manifest_json FROM runs WHERE run_id=? AND agent=?",
            ("demo-run", "Route Agent"),
        ).fetchone()
        indexed_manifest = json.loads(row["manifest_json"])
        indexed_manifest.pop("execution_id")
        connection.execute(
            "UPDATE runs SET manifest_json=? WHERE run_id=? AND agent=?",
            (
                json.dumps(indexed_manifest),
                "demo-run",
                "Route Agent",
            ),
        )
        connection.commit()
        connection.close()
        self.write_v2_artifact_manifest()

        response = self.client.get(
            "/runs/demo-run/artifacts/paired_seed_scenario_comparison"
        )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.json(),
            {"detail": "Indexed agent manifest identity is unavailable"},
        )

    def test_same_run_id_executions_are_selectable(self):
        self.write_v2_artifact_manifest()
        execution_root = self.project_root / "runs" / "retries" / "execution-2"
        execution_root.mkdir(parents=True)
        artifact_path = execution_root / "retry-report.json"
        artifact_payload = {"retry": 2}
        artifact_bytes = json.dumps(artifact_payload).encode("utf-8")
        artifact_path.write_bytes(artifact_bytes)
        agent_manifest = {
            "schema_version": 1,
            "workflow_id": "freeway-workflow",
            "execution_id": "execution-2",
            "run_id": "demo-run",
            "corridor_id": "i4",
            "agent": "Data Agent",
            "status": "PASS",
        }
        agent_manifest_path = execution_root / "data_agent.json"
        agent_manifest_path.write_text(json.dumps(agent_manifest), encoding="utf-8")
        connection = open_registry(self.database)
        register_manifest(connection, agent_manifest, agent_manifest_path)
        connection.close()
        (execution_root / "artifacts.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "workflow_id": "freeway-workflow",
                    "execution_id": "execution-2",
                    "run_id": "demo-run",
                    "corridor_id": "i4",
                    "run_root": "runs/retries/execution-2",
                    "artifacts": {
                        "paired_seed_scenario_comparison": {
                            "artifact_id": "retry-artifact-2",
                            "path": "retry-report.json",
                            "producer": "Data Agent",
                            "media_type": "application/json",
                            "sha256": hashlib.sha256(artifact_bytes).hexdigest(),
                            "scope": "run",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        ambiguous = self.client.get(
            "/runs/demo-run/artifacts/paired_seed_scenario_comparison"
        )
        ambiguous_lineage = self.client.get("/runs/demo-run/lineage")
        selected = self.client.get(
            "/runs/demo-run/artifacts/paired_seed_scenario_comparison",
            params={"execution_id": "execution-2"},
        )
        selected_lineage = self.client.get(
            "/runs/demo-run/lineage",
            params={"execution_id": "execution-2"},
        )
        summary = self.client.get(
            "/runs/demo-run",
            params={"execution_id": "execution-2"},
        )
        agents = self.client.get(
            "/runs/demo-run/agents",
            params={"execution_id": "execution-2"},
        )

        self.assertEqual(ambiguous.status_code, 409)
        self.assertEqual(ambiguous_lineage.status_code, 409)
        self.assertEqual(selected.status_code, 200)
        self.assertEqual(selected_lineage.status_code, 200)
        self.assertEqual(
            selected_lineage.json()["identity"]["execution_id"],
            "execution-2",
        )
        self.assertEqual(selected.json(), artifact_payload)
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary.json()["execution_id"], "execution-2")
        self.assertEqual(agents.status_code, 200)
        self.assertEqual(
            [manifest["execution_id"] for manifest in agents.json()],
            ["execution-2"],
        )

    def test_run_endpoint_rejects_ambiguous_summary_groups(self):
        connection = open_registry(self.database)
        register_manifest(
            connection,
            {
                "run_id": "ambiguous",
                "corridor_id": "i4",
                "agent": "Data Agent",
                "status": "PASS",
            },
            "data_agent.json",
        )
        register_manifest(
            connection,
            {
                "run_id": "ambiguous",
                "corridor_id": "i75",
                "agent": "Route Agent",
                "status": "PASS",
            },
            "route_agent.json",
        )
        connection.close()

        response = self.client.get("/runs/ambiguous")
        self.assertEqual(response.status_code, 409)

    def test_database_connection_is_read_only(self):
        connection = open_registry_readonly(self.database)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute(
                    "INSERT INTO runs (run_id, agent, status) "
                    "VALUES ('new-run', 'Test Agent', 'PASS')"
                )
        finally:
            connection.close()

    def test_missing_database_reports_unavailable_without_creating_file(self):
        missing_database = self.database.parent / "missing.db"
        client = TestClient(create_app(missing_database))
        try:
            response = client.get("/status")
        finally:
            client.close()

        self.assertEqual(response.status_code, 503)
        self.assertFalse(missing_database.exists())

    def test_incompatible_database_reports_unavailable_without_modifying_file(self):
        incompatible_database = self.database.parent / "legacy.db"
        connection = sqlite3.connect(incompatible_database)
        try:
            connection.execute(
                "CREATE TABLE runs (id INTEGER PRIMARY KEY, run_id TEXT)"
            )
            connection.commit()
        finally:
            connection.close()
        original_contents = incompatible_database.read_bytes()
        client = TestClient(create_app(incompatible_database))
        try:
            response = client.get("/status")
        finally:
            client.close()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json(),
            {"detail": "Run registry database is unavailable"},
        )
        self.assertEqual(incompatible_database.read_bytes(), original_contents)

    def test_service_has_no_write_endpoints(self):
        self.assertIn(self.client.post("/runs").status_code, (404, 405))


if __name__ == "__main__":
    unittest.main()
