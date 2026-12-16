"""Store reusable corridor agent run manifests in SQLite."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    execution_id TEXT NOT NULL DEFAULT '',
    corridor_id TEXT,
    agent TEXT NOT NULL,
    scenario TEXT,
    status TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    runtime_seconds REAL,
    input_files_json TEXT,
    output_files_json TEXT,
    outputs_json TEXT,
    warnings_json TEXT,
    accepted_shortfalls_json TEXT,
    errors_json TEXT,
    manifest_json TEXT,
    manifest_path TEXT,
    UNIQUE(run_id, execution_id, agent)
);

CREATE TABLE IF NOT EXISTS scenarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    execution_id TEXT NOT NULL DEFAULT '',
    scenario_name TEXT NOT NULL,
    demand_multiplier REAL,
    duration_seconds INTEGER,
    status TEXT,
    UNIQUE(run_id, execution_id, scenario_name)
);

CREATE INDEX IF NOT EXISTS idx_runs_corridor
ON runs(corridor_id);
CREATE INDEX IF NOT EXISTS idx_runs_status
ON runs(status);
CREATE INDEX IF NOT EXISTS idx_runs_execution
ON runs(run_id, execution_id);

DROP VIEW IF EXISTS run_summary;
CREATE VIEW run_summary AS
SELECT
    run_id,
    execution_id,
    corridor_id,
    scenario,
    COUNT(*) AS agent_count,
    SUM(CASE WHEN status='PASS' THEN 1 ELSE 0 END) AS passed_agents,
    SUM(CASE WHEN status='FAIL' THEN 1 ELSE 0 END) AS failed_agents,
    SUM(CASE WHEN status='CONDITIONAL_PASS' THEN 1 ELSE 0 END) AS conditional_agents,
    SUM(CASE WHEN status='BLOCKED' THEN 1 ELSE 0 END) AS blocked_agents,
    ROUND(SUM(COALESCE(runtime_seconds, 0.0)), 3) AS total_runtime_seconds,
    MIN(started_at) AS started_at,
    MAX(completed_at) AS completed_at
FROM runs
GROUP BY run_id, execution_id, corridor_id, scenario;
"""


def open_registry(database: str | Path) -> sqlite3.Connection:
    path = Path(database)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    _migrate_execution_identity(connection)
    connection.executescript(SCHEMA)
    return connection


RUN_COLUMNS = (
    "id",
    "run_id",
    "execution_id",
    "corridor_id",
    "agent",
    "scenario",
    "status",
    "started_at",
    "completed_at",
    "runtime_seconds",
    "input_files_json",
    "output_files_json",
    "outputs_json",
    "warnings_json",
    "accepted_shortfalls_json",
    "errors_json",
    "manifest_json",
    "manifest_path",
)
SCENARIO_COLUMNS = (
    "id",
    "run_id",
    "execution_id",
    "scenario_name",
    "demand_multiplier",
    "duration_seconds",
    "status",
)


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone() is not None


def _has_execution_unique(
    connection: sqlite3.Connection,
    table: str,
    expected: tuple[str, ...],
) -> bool:
    for index in connection.execute(f"PRAGMA index_list({table})"):
        if not index["unique"]:
            continue
        columns = tuple(
            row["name"]
            for row in connection.execute(f"PRAGMA index_info({index['name']})")
        )
        if columns == expected:
            return True
    return False


def _migrate_execution_identity(connection: sqlite3.Connection) -> None:
    for table, columns, unique_columns in (
        ("runs", RUN_COLUMNS, ("run_id", "execution_id", "agent")),
        (
            "scenarios",
            SCENARIO_COLUMNS,
            ("run_id", "execution_id", "scenario_name"),
        ),
    ):
        if not _table_exists(connection, table):
            continue
        existing_columns = {
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({table})")
        }
        if (
            "execution_id" in existing_columns
            and _has_execution_unique(connection, table, unique_columns)
        ):
            continue

        old_rows = [
            dict(row)
            for row in connection.execute(f"SELECT * FROM {table}")
        ]
        temporary_table = f"{table}_execution_migration"
        connection.execute("BEGIN")
        try:
            connection.execute("DROP VIEW IF EXISTS run_summary")
            connection.execute(f"DROP TABLE IF EXISTS {temporary_table}")
            if table == "runs":
                connection.execute(
                    f"""
                    CREATE TABLE {temporary_table} (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        execution_id TEXT NOT NULL DEFAULT '',
                        corridor_id TEXT,
                        agent TEXT NOT NULL,
                        scenario TEXT,
                        status TEXT NOT NULL,
                        started_at TEXT,
                        completed_at TEXT,
                        runtime_seconds REAL,
                        input_files_json TEXT,
                        output_files_json TEXT,
                        outputs_json TEXT,
                        warnings_json TEXT,
                        accepted_shortfalls_json TEXT,
                        errors_json TEXT,
                        manifest_json TEXT,
                        manifest_path TEXT,
                        UNIQUE(run_id, execution_id, agent)
                    )
                    """
                )
            else:
                connection.execute(
                    f"""
                    CREATE TABLE {temporary_table} (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        execution_id TEXT NOT NULL DEFAULT '',
                        scenario_name TEXT NOT NULL,
                        demand_multiplier REAL,
                        duration_seconds INTEGER,
                        status TEXT,
                        UNIQUE(run_id, execution_id, scenario_name)
                    )
                    """
                )
            for old_row in old_rows:
                row = {name: old_row.get(name) for name in columns}
                if not row.get("execution_id"):
                    if table == "runs" and row.get("manifest_json"):
                        try:
                            stored_manifest = json.loads(row["manifest_json"])
                        except (TypeError, json.JSONDecodeError):
                            stored_manifest = {}
                        if isinstance(stored_manifest, dict):
                            row["execution_id"] = (
                                stored_manifest.get("execution_id") or ""
                            )
                    elif table == "scenarios":
                        agent_row = connection.execute(
                            """
                            SELECT execution_id FROM runs
                            WHERE run_id=? AND agent='Scenario Analysis Agent'
                            ORDER BY id DESC LIMIT 1
                            """,
                            (row["run_id"],),
                        ).fetchone()
                        row["execution_id"] = (
                            agent_row["execution_id"] if agent_row else ""
                        )
                row["execution_id"] = row.get("execution_id") or ""
                connection.execute(
                    f"""
                    INSERT INTO {temporary_table} ({", ".join(columns)})
                    VALUES ({", ".join("?" for _ in columns)})
                    """,
                    tuple(row[name] for name in columns),
                )
            connection.execute(f"DROP TABLE {table}")
            connection.execute(
                f"ALTER TABLE {temporary_table} RENAME TO {table}"
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise


def open_registry_readonly(database: str | Path) -> sqlite3.Connection:
    path = Path(database).resolve()
    # FastAPI may open, use, and close a request's connection on different
    # worker threads. Each request owns its connection and uses it serially,
    # so the same-thread check only causes spurious ProgrammingErrors when
    # requests run concurrently.
    connection = sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        check_same_thread=False,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def register_manifest(
    connection: sqlite3.Connection,
    manifest: dict[str, Any],
    manifest_path: str | Path,
) -> int:
    execution_id = manifest.get("execution_id") or ""
    values = (
        manifest["run_id"],
        execution_id,
        manifest.get("corridor_id"),
        manifest["agent"],
        manifest.get("scenario"),
        manifest["status"],
        manifest.get("started_at"),
        manifest.get("completed_at"),
        manifest.get("runtime_seconds"),
        json.dumps(manifest.get("input_files", [])),
        json.dumps(manifest.get("output_files", [])),
        json.dumps(manifest.get("outputs", [])),
        json.dumps(manifest.get("warnings", [])),
        json.dumps(manifest.get("accepted_shortfalls", {})),
        json.dumps(manifest.get("errors", [])),
        json.dumps(manifest),
        str(manifest_path),
    )
    connection.execute(
        """
        INSERT INTO runs (
            run_id, execution_id, corridor_id, agent, scenario, status, started_at,
            completed_at, runtime_seconds, input_files_json,
            output_files_json, outputs_json, warnings_json,
            accepted_shortfalls_json, errors_json, manifest_json,
            manifest_path
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_id, execution_id, agent) DO UPDATE SET
            corridor_id=excluded.corridor_id,
            scenario=excluded.scenario,
            status=excluded.status,
            started_at=excluded.started_at,
            completed_at=excluded.completed_at,
            runtime_seconds=excluded.runtime_seconds,
            input_files_json=excluded.input_files_json,
            output_files_json=excluded.output_files_json,
            outputs_json=excluded.outputs_json,
            warnings_json=excluded.warnings_json,
            accepted_shortfalls_json=excluded.accepted_shortfalls_json,
            errors_json=excluded.errors_json,
            manifest_json=excluded.manifest_json,
            manifest_path=excluded.manifest_path
        """,
        values,
    )
    connection.commit()
    row = connection.execute(
        "SELECT id FROM runs WHERE run_id=? AND execution_id=? AND agent=?",
        (manifest["run_id"], execution_id, manifest["agent"]),
    ).fetchone()
    return int(row["id"])


def register_scenarios(
    connection: sqlite3.Connection,
    run_id: str,
    scenarios: Iterable[dict[str, Any]],
    execution_id: str | None = None,
) -> int:
    if execution_id is None:
        rows = connection.execute(
            "SELECT DISTINCT execution_id FROM runs WHERE run_id=?",
            (run_id,),
        ).fetchall()
        if len(rows) > 1:
            raise ValueError(
                "execution_id is required when a run_id has multiple executions"
            )
        execution_id = rows[0]["execution_id"] if rows else ""
    registered = 0
    for scenario in scenarios:
        values = (
            run_id,
            execution_id,
            scenario["scenario"],
            float(scenario["demand_multiplier"]),
            int(scenario["duration_seconds"]),
            scenario["status"],
        )
        connection.execute(
            """
            INSERT INTO scenarios (
                run_id, execution_id, scenario_name, demand_multiplier,
                duration_seconds, status
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, execution_id, scenario_name) DO UPDATE SET
                demand_multiplier=excluded.demand_multiplier,
                duration_seconds=excluded.duration_seconds,
                status=excluded.status
            """,
            values,
        )
        registered += 1
    connection.commit()
    return registered


def _is_manifest_path(path: Path) -> bool:
    return path.name in {
        "corridor_definition.json",
        "project_setup.json",
    } or path.name.endswith("_agent.json")


def index_run_folder(
    database: str | Path,
    run_folder: str | Path,
) -> list[dict[str, Any]]:
    connection = open_registry(database)
    folder = Path(run_folder)
    indexed = []
    try:
        for manifest_path in sorted(folder.rglob("*.json")):
            if not _is_manifest_path(manifest_path):
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid manifest JSON: {manifest_path}") from exc
            required = {"run_id", "agent", "status"}
            if not isinstance(manifest, dict) or not required <= set(manifest):
                raise ValueError(
                    f"Manifest is missing required fields {sorted(required)}: "
                    f"{manifest_path}"
                )
            register_manifest(connection, manifest, manifest_path)
            indexed.append(manifest)

        for manifest in indexed:
            if manifest["agent"] != "Scenario Analysis Agent":
                continue
            for output in manifest.get("output_files", []):
                summary_path = Path(output)
                if summary_path.name != "scenario_comparison.json":
                    continue
                if not summary_path.is_absolute():
                    summary_path = folder / summary_path
                if not summary_path.exists():
                    raise FileNotFoundError(
                        f"Scenario comparison file not found: {summary_path}"
                    )
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
                if summary.get("run_id") != manifest["run_id"]:
                    raise ValueError(
                        f"Scenario comparison run_id does not match manifest: "
                        f"{summary_path}"
                    )
                register_scenarios(
                    connection,
                    summary["run_id"],
                    summary.get("scenarios", []),
                    execution_id=manifest.get("execution_id") or "",
                )
    finally:
        connection.close()
    return indexed


def list_runs(database: str | Path) -> list[dict[str, Any]]:
    connection = open_registry(database)
    rows = connection.execute(
        """
        SELECT run_id, execution_id, corridor_id, agent, scenario, status,
               started_at, completed_at, runtime_seconds,
               accepted_shortfalls_json, manifest_path
        FROM runs
        ORDER BY started_at DESC, agent
        """
    ).fetchall()
    connection.close()
    return [dict(row) for row in rows]


def list_scenarios(database: str | Path) -> list[dict[str, Any]]:
    connection = open_registry(database)
    rows = connection.execute(
        """
        SELECT run_id, execution_id, scenario_name, demand_multiplier,
               duration_seconds, status
        FROM scenarios
        ORDER BY run_id, demand_multiplier
        """
    ).fetchall()
    connection.close()
    return [dict(row) for row in rows]
