import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from run_registry import (
    index_run_folder,
    list_scenarios,
    open_registry,
    open_registry_readonly,
    register_manifest,
    register_scenarios,
)


class RunRegistryTests(unittest.TestCase):
    def test_readonly_connection_can_be_closed_from_another_thread(self):
        import threading

        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "runs.db"
            open_registry(database).close()
            connection = open_registry_readonly(database)
            errors = []

            def use_and_close():
                try:
                    connection.execute("SELECT 1 FROM runs LIMIT 0")
                    connection.close()
                except sqlite3.Error as exc:
                    errors.append(exc)

            worker = threading.Thread(target=use_and_close)
            worker.start()
            worker.join()
            self.assertEqual(errors, [])

    def test_legacy_manifest_without_newer_optional_fields_is_indexed(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            run_folder = root / "legacy-run"
            run_folder.mkdir()
            legacy_manifest = {
                "run_id": "legacy-run",
                "corridor_id": "i4",
                "agent": "Data Agent",
                "status": "PASS",
                "started_at": "2026-11-23T22:01:05+00:00",
                "completed_at": "2026-11-23T22:01:07+00:00",
                "runtime_seconds": 2.466,
                "input_files": ["corridor.yaml"],
                "output_files": ["data_agent_summary.json"],
                "warnings": [],
                "accepted_shortfalls": {},
                "errors": [],
            }
            manifest_path = run_folder / "data_agent.json"
            manifest_path.write_text(
                json.dumps(legacy_manifest),
                encoding="utf-8",
            )
            database = root / "runs.db"

            indexed = index_run_folder(database, run_folder)

            connection = open_registry(database)
            try:
                row = connection.execute(
                    """
                    SELECT scenario, outputs_json, manifest_json
                    FROM runs
                    WHERE run_id=? AND agent=?
                    """,
                    ("legacy-run", "Data Agent"),
                ).fetchone()
                summary = connection.execute(
                    """
                    SELECT scenario, agent_count, passed_agents, blocked_agents
                    FROM run_summary
                    WHERE run_id=?
                    """,
                    ("legacy-run",),
                ).fetchone()
            finally:
                connection.close()

        self.assertEqual(indexed, [legacy_manifest])
        self.assertIsNone(row["scenario"])
        self.assertEqual(json.loads(row["outputs_json"]), [])
        self.assertEqual(json.loads(row["manifest_json"]), legacy_manifest)
        self.assertIsNone(summary["scenario"])
        self.assertEqual(summary["agent_count"], 1)
        self.assertEqual(summary["passed_agents"], 1)
        self.assertEqual(summary["blocked_agents"], 0)

    def test_scenario_indexing_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            runs = root / "runs"
            run_folder = runs / "scenario-run"
            run_folder.mkdir(parents=True)
            comparison = root / "outputs" / "scenario_comparison.json"
            comparison.parent.mkdir(parents=True)
            comparison.write_text(
                json.dumps(
                    {
                        "run_id": "scenario-run",
                        "scenarios": [
                            {
                                "scenario": "demand_10pct",
                                "demand_multiplier": 1.1,
                                "duration_seconds": 3600,
                                "status": "CONDITIONAL_PASS",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            manifest = {
                "run_id": "scenario-run",
                "agent": "Scenario Analysis Agent",
                "status": "CONDITIONAL_PASS",
                "output_files": [str(comparison)],
            }
            (run_folder / "scenario_agent.json").write_text(
                json.dumps(manifest),
                encoding="utf-8",
            )
            database = root / "runs.db"

            index_run_folder(database, runs)
            index_run_folder(database, runs)

            scenarios = list_scenarios(database)
            self.assertEqual(len(scenarios), 1)
            self.assertEqual(scenarios[0]["scenario_name"], "demand_10pct")
            self.assertEqual(scenarios[0]["status"], "CONDITIONAL_PASS")
            connection = open_registry(database)
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                1,
            )
            self.assertIn(
                "blocked_agents",
                {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(run_summary)"
                    ).fetchall()
                },
            )
            connection.close()

    def test_malformed_manifest_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "broken_agent.json").write_text("{", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "Invalid manifest JSON"):
                index_run_folder(root / "runs.db", root)

    def test_corridor_definition_manifest_is_indexed(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "corridor_definition.json").write_text(
                json.dumps(
                    {
                        "run_id": "corridor-run",
                        "agent": "Corridor Definition Agent",
                        "status": "PASS",
                    }
                ),
                encoding="utf-8",
            )

            indexed = index_run_folder(root / "runs.db", root)

        self.assertEqual(len(indexed), 1)
        self.assertEqual(indexed[0]["agent"], "Corridor Definition Agent")

    def test_registry_migration_preserves_rows_and_allows_same_run_retry(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "runs.db"
            connection = sqlite3.connect(database)
            connection.executescript(
                """
                CREATE TABLE runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL, corridor_id TEXT, agent TEXT NOT NULL,
                    scenario TEXT, status TEXT NOT NULL, started_at TEXT,
                    completed_at TEXT, runtime_seconds REAL,
                    input_files_json TEXT, output_files_json TEXT,
                    outputs_json TEXT, warnings_json TEXT,
                    accepted_shortfalls_json TEXT, errors_json TEXT,
                    manifest_json TEXT, manifest_path TEXT,
                    UNIQUE(run_id, agent)
                );
                CREATE TABLE scenarios (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL, scenario_name TEXT NOT NULL,
                    demand_multiplier REAL, duration_seconds INTEGER,
                    status TEXT, UNIQUE(run_id, scenario_name)
                );
                """
            )
            first_manifest = {
                "run_id": "retryable-run",
                "execution_id": "execution-1",
                "corridor_id": "i4",
                "agent": "Data Agent",
                "status": "PASS",
            }
            connection.execute(
                """
                INSERT INTO runs
                (run_id, corridor_id, agent, status, manifest_json, manifest_path)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    "retryable-run",
                    "i4",
                    "Data Agent",
                    "PASS",
                    json.dumps(first_manifest),
                    str(root / "first" / "data_agent.json"),
                ),
            )
            connection.commit()
            connection.close()

            connection = open_registry(database)
            second_manifest = {
                **first_manifest,
                "execution_id": "execution-2",
                "status": "CONDITIONAL_PASS",
            }
            register_manifest(
                connection,
                second_manifest,
                root / "second" / "data_agent.json",
            )
            for execution_id, multiplier in (
                ("execution-1", 1.1),
                ("execution-2", 1.2),
            ):
                register_scenarios(
                    connection,
                    "retryable-run",
                    [
                        {
                            "scenario": "demand_10pct",
                            "demand_multiplier": multiplier,
                            "duration_seconds": 3600,
                            "status": "PASS",
                        }
                    ],
                    execution_id=execution_id,
                )
            rows = connection.execute(
                """
                SELECT execution_id, status FROM runs
                WHERE run_id=? AND agent=? ORDER BY execution_id
                """,
                ("retryable-run", "Data Agent"),
            ).fetchall()
            summary_count = connection.execute(
                "SELECT COUNT(*) FROM run_summary WHERE run_id=?",
                ("retryable-run",),
            ).fetchone()[0]
            scenario_rows = connection.execute(
                """
                SELECT execution_id, demand_multiplier FROM scenarios
                WHERE run_id=? ORDER BY execution_id
                """,
                ("retryable-run",),
            ).fetchall()
            connection.close()

        self.assertEqual(
            [(row["execution_id"], row["status"]) for row in rows],
            [("execution-1", "PASS"), ("execution-2", "CONDITIONAL_PASS")],
        )
        self.assertEqual(summary_count, 2)
        self.assertEqual(
            [(row["execution_id"], row["demand_multiplier"]) for row in scenario_rows],
            [("execution-1", 1.1), ("execution-2", 1.2)],
        )


if __name__ == "__main__":
    unittest.main()
