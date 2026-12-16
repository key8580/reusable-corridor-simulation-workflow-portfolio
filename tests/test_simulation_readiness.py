import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from corridor_config import AGENT_SCRIPT_KEYS
from project_setup_agent import PROJECT_SETUP_REQUIRED_PATH_INPUTS
from simulation_readiness import evaluate_full_pipeline_readiness


AGENTS = (
    "Corridor Definition Agent",
    "Data Agent",
    "Accepted Network Baseline",
    "Ramp Mapping Validator",
    "OD Agent",
    "Route Agent",
    "Simulation Agent",
    "Validation Agent",
    "Production Simulation Agent",
    "Traffic and Scenario Analysis Agent G10",
    "Report Agent",
    "Scenario Analysis Agent",
)
ARTIFACT_NAMES = (
    "corridor_definition_report",
    "data_summary",
    "network_summary",
    "network",
    "ramp_mapping_input",
    "ramp_inventory_input",
    "ramp_mapping_report",
    "ramp_mapping_reconciliation",
    "ramp_mapping_review",
    "ramp_mapping_acceptance",
    "od_summary",
    "od_execution_config",
    "od_pairs_nb",
    "route_corridor_sequence_input",
    "route_direction_constraints",
    "route_execution_config",
    "route_summary",
    "route_validation_report",
    "combined_route_file",
    "baseline_acceptance",
    "workflow_baseline_acceptance_g5",
    "workflow_baseline_acceptance_g6",
    "workflow_baseline_acceptance_g8",
    "smoke_simulation_report",
    "validation_report",
    "production_simulation_report",
    "production_simulation_statistics",
    "analysis_execution_config",
    "traffic_analysis_summary",
    "scenario_comparison",
    "technical_report",
    "report_status",
)
ARTIFACT_DEPENDENCIES = {
    "data_summary": ("corridor_definition_report",),
    "ramp_mapping_report": (
        "network",
        "data_summary",
        "ramp_mapping_input",
        "ramp_inventory_input",
    ),
    "ramp_mapping_reconciliation": (
        "ramp_mapping_report",
        "ramp_mapping_input",
        "ramp_inventory_input",
    ),
    "ramp_mapping_review": (
        "ramp_mapping_report",
        "ramp_mapping_reconciliation",
    ),
    "ramp_mapping_acceptance": (
        "ramp_mapping_report",
        "ramp_mapping_review",
    ),
    "od_execution_config": (
        "network",
        "data_summary",
        "ramp_mapping_report",
        "ramp_mapping_input",
    ),
    "od_summary": (
        "network",
        "data_summary",
        "ramp_mapping_report",
        "ramp_mapping_input",
        "od_execution_config",
    ),
    "workflow_baseline_acceptance_g5": ("od_summary",),
    "workflow_baseline_acceptance_g6": ("route_summary",),
    "workflow_baseline_acceptance_g8": ("validation_report",),
    "route_direction_constraints": (
        "network",
        "ramp_mapping_input",
        "route_corridor_sequence_input",
    ),
    "od_pairs_nb": (
        "network",
        "data_summary",
        "ramp_mapping_report",
        "ramp_mapping_input",
        "od_execution_config",
    ),
    "route_execution_config": (
        "network",
        "od_summary",
        "ramp_mapping_input",
        "route_direction_constraints",
        "route_corridor_sequence_input",
        "od_pairs_nb",
    ),
    "route_summary": (
        "network",
        "od_summary",
        "ramp_mapping_input",
        "route_execution_config",
        "route_direction_constraints",
        "route_corridor_sequence_input",
        "od_pairs_nb",
    ),
    "combined_route_file": (
        "network",
        "od_summary",
        "ramp_mapping_input",
        "route_execution_config",
        "route_direction_constraints",
        "route_corridor_sequence_input",
        "od_pairs_nb",
    ),
    "route_validation_report": (
        "network",
        "od_summary",
        "ramp_mapping_input",
        "route_execution_config",
        "route_direction_constraints",
        "route_corridor_sequence_input",
        "route_summary",
        "combined_route_file",
        "od_pairs_nb",
    ),
    "smoke_simulation_report": ("network", "combined_route_file"),
    "validation_report": (
        "network",
        "od_summary",
        "route_summary",
        "combined_route_file",
        "smoke_simulation_report",
    ),
    "production_simulation_report": (
        "network",
        "combined_route_file",
        "validation_report",
    ),
    "analysis_execution_config": (
        "network",
        "ramp_mapping_input",
        "route_direction_constraints",
        "route_corridor_sequence_input",
        "od_pairs_nb",
    ),
    "technical_report": tuple(
        name
        for name in ARTIFACT_NAMES
        if name not in {"technical_report", "report_status"}
    ),
    "traffic_analysis_summary": (
        "analysis_execution_config",
        "production_simulation_report",
        "production_simulation_statistics",
        "validation_report",
        "ramp_mapping_input",
    ),
    "scenario_comparison": (
        "analysis_execution_config",
        "production_simulation_report",
        "production_simulation_statistics",
        "validation_report",
        "network",
        "ramp_mapping_input",
        "route_direction_constraints",
        "route_corridor_sequence_input",
    ),
}


def valid_config(project_root: Path) -> dict:
    inputs = {}
    agents = {}
    for key in PROJECT_SETUP_REQUIRED_PATH_INPUTS:
        relative = Path("inputs") / f"{key}.csv"
        path = project_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("test input\n", encoding="utf-8")
        inputs[key] = str(relative)
    for key in AGENT_SCRIPT_KEYS:
        relative = Path("agents") / f"{key}.py"
        path = project_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# test agent\n", encoding="utf-8")
        agents[key] = str(relative)
    return {
        "schema_version": 1,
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
            "sumo_executable": sys.executable,
            "smoke_duration": 600,
            "production_duration": 3600,
            "step_length": 1,
            "truck_share": 0.1,
        },
        "outputs": {"runs": "runs"},
    }


def build_complete_run(
    project_root: Path,
    *,
    run_id: str = "complete-run",
    execution_id: str = "test-execution",
    physical_run_root: str | None = None,
    od_shortfall: float = 0,
    od_destination_shortfall: float = 0,
    acceptance_for_shortfall: bool = False,
    route_shortfall: float = 0,
    acceptance_for_route_shortfall: bool = False,
    invalid_route_count: int = 0,
    smoke_status: str = "PASS",
    smoke_network_artifact_id: str | None = None,
    data_summary_input_ids: tuple[str, ...] | None = None,
    scenario_multipliers: tuple[float, ...] = (),
) -> str:
    run_root = (
        project_root / physical_run_root
        if physical_run_root is not None
        else project_root / "runs" / run_id
    )
    run_root.mkdir(parents=True)
    artifact_ids = {
        name: f"{run_id}-{execution_id}-{name}" for name in ARTIFACT_NAMES
    }
    g4_findings = {
        "missing_sumo_edges": [],
        "unmapped_movements": 0,
        "inventory_movements_missing_mapping": [],
        "mapping_movements_not_in_inventory": [],
        "invalid_inventory_rows": [],
        "invalid_mapping_rows": [],
        "duplicate_inventory_movements": [],
        "duplicate_mapping_movements": [],
    }
    g4_conditions = []
    g4_input_sha256 = {
        "network": hashlib.sha256(b"network bytes").hexdigest(),
        "ramp_mapping": hashlib.sha256(b"ramp_mapping_input bytes").hexdigest(),
        "ramp_inventory": hashlib.sha256(b"ramp_inventory_input bytes").hexdigest(),
    }
    g4_finding_signature = hashlib.sha256(
        json.dumps(
            g4_findings,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    g4_report = {
        "status": "PASS",
        "corridor_id": "test-corridor",
        "enabled_directions": ["NB"],
        "network_artifact_id": artifact_ids["network"],
        "finding_signature": g4_finding_signature,
        "input_sha256": g4_input_sha256,
        "manual_review_status": "VALID",
        "manual_review_errors": [],
        **g4_findings,
        "blockers": [],
        "conditions": g4_conditions,
    }
    g4_report_sha256 = hashlib.sha256(
        json.dumps(g4_report, sort_keys=True).encode("utf-8")
    ).hexdigest()
    g4_reconciliation = {
        "schema_version": 1,
        "corridor_id": "test-corridor",
        "status": "NO_UNRESOLVED_FINDINGS",
        "report_artifact_id": artifact_ids["ramp_mapping_report"],
        "report_sha256": g4_report_sha256,
        "finding_signature": g4_finding_signature,
        "input_sha256": g4_input_sha256,
        "findings": g4_findings,
        "conditions": g4_conditions,
        "hard_blockers": [],
    }
    g4_review = {
        "schema_version": 1,
        "corridor_id": "test-corridor",
        "review_scope": "G4_ramp_mapping",
        "reviewer": "Test reviewer",
        "reviewed_at": "2026-01-01T00:00:00Z",
        "decision": "accept",
        "reviewed_input_sha256": g4_input_sha256,
        "finding_signature": g4_finding_signature,
        "conditions": g4_conditions,
        "review_notes": "Fixture acceptance for a clean G4 audit.",
    }
    g4_acceptance = {
        "schema_version": 1,
        "corridor_id": "test-corridor",
        "decisions": [
            {
                "scope": "workflow_baseline",
                "status": "accepted",
                "subject": {
                    "artifact_id": artifact_ids["ramp_mapping_report"],
                    "sha256": g4_report_sha256,
                },
                "review_artifact_id": artifact_ids["ramp_mapping_review"],
                "finding_signature": g4_finding_signature,
                "conditions": g4_conditions,
                "accepted_by": g4_review["reviewer"],
                "accepted_at": g4_review["reviewed_at"],
                "review_notes": g4_review["review_notes"],
            }
        ],
    }

    payloads = {
        "corridor_definition_report": {
            "status": "PASS",
            "corridor_id": "test-corridor",
            "enabled_directions": ["NB"],
        },
        "data_summary": {
            "status": "PASS",
            "directions": {"NB": {"status": "PASS"}},
        },
        "network_summary": {
            "status": "PASS",
            "network_artifact_id": artifact_ids["network"],
        },
        "ramp_mapping_report": g4_report,
        "ramp_mapping_reconciliation": g4_reconciliation,
        "ramp_mapping_review": g4_review,
        "ramp_mapping_acceptance": g4_acceptance,
        "od_summary": {
            "NB": {
                "status": "PASS",
                "unallocated_origin_demand_veh_h": od_shortfall,
                "unserved_destination_demand_veh_h": od_destination_shortfall,
            }
        },
        "route_direction_constraints": {
            "schema_version": 1,
            "artifact_id": artifact_ids["route_direction_constraints"],
            "corridor_id": "test-corridor",
            "network_artifact_id": artifact_ids["network"],
            "ramp_mapping_artifact_id": artifact_ids["ramp_mapping_input"],
            "corridor_sequence_artifact_id": artifact_ids[
                "route_corridor_sequence_input"
            ],
            "enabled_directions": ["NB"],
            "directions": {
                "NB": {
                    "allowed_edges": [
                        "origin-edge",
                        "mainline-edge",
                        "destination-edge",
                    ],
                    "mainline_edges": ["mainline-edge"],
                }
            },
        },
        "route_summary": {
            "NB": {
                "status": "PASS",
                "demand_difference_veh_h": 0,
                "directional_route_constraints_artifact_id": artifact_ids[
                    "route_direction_constraints"
                ],
            }
        },
        "route_validation_report": {
            "status": "PASS",
            "network_artifact_id": artifact_ids["network"],
            "od_artifact_id": artifact_ids["od_summary"],
            "route_direction_constraints_artifact_id": artifact_ids[
                "route_direction_constraints"
            ],
            "route_artifact_id": artifact_ids["combined_route_file"],
            "constraints_verified": {
                "local_road_routes": 0,
                "opposite_direction_contamination": 0,
                "invalid_routes": invalid_route_count,
                "interchange_bypass_routes": 0,
            },
        },
        "baseline_acceptance": {
            "corridor_id": "test-corridor",
            "decisions": [
                {
                    "scope": "network_baseline",
                    "status": "accepted",
                    "subject": {"artifact_id": artifact_ids["network"]},
                }
            ],
        },
        "workflow_baseline_acceptance_g5": {
            "corridor_id": "test-corridor",
            "decisions": [],
        },
        "workflow_baseline_acceptance_g6": {
            "corridor_id": "test-corridor",
            "decisions": [],
        },
        "workflow_baseline_acceptance_g8": {
            "corridor_id": "test-corridor",
            "decisions": [],
        },
        "smoke_simulation_report": {
            "status": smoke_status,
            "duration_s": 600,
            "network_artifact_id": (
                smoke_network_artifact_id or artifact_ids["network"]
            ),
            "route_artifact_id": artifact_ids["combined_route_file"],
            "metrics": {
                "loaded": 10,
                "inserted": 10,
                "completed_trips": 10,
                "collisions": 0,
                "teleports": 0,
            },
        },
        "validation_report": {
            "status": "PASS",
            "network_artifact_id": artifact_ids["network"],
            "od_artifact_id": artifact_ids["od_summary"],
            "route_summary_artifact_id": artifact_ids["route_summary"],
            "route_artifact_id": artifact_ids["combined_route_file"],
            "smoke_artifact_id": artifact_ids["smoke_simulation_report"],
            "network_loaded": True,
            "smoke_validation": {"status": "PASS"},
        },
        "production_simulation_report": {
            "status": "PASS",
            "duration_s": 3600,
            "network_artifact_id": artifact_ids["network"],
            "route_artifact_id": artifact_ids["combined_route_file"],
            "validation_artifact_id": artifact_ids["validation_report"],
            "metrics": {
                "loaded": 10,
                "inserted": 10,
                "completed_trips": 10,
                "collisions": 0,
                "teleports": 0,
            },
        },
        "traffic_analysis_summary": {
            "status": "PASS",
            "simulation_end_s": 3600,
            "production_artifact_id": artifact_ids["production_simulation_report"],
            "validation_artifact_id": artifact_ids["validation_report"],
        },
        "scenario_comparison": {
            "status": "SKIPPED",
            "production_artifact_id": artifact_ids["production_simulation_report"],
            "validation_artifact_id": artifact_ids["validation_report"],
            "route_direction_constraints_artifact_id": artifact_ids[
                "route_direction_constraints"
            ],
            "scenarios": [],
        },
        "report_status": {
            "status": "PASS",
            "project_id": "test-corridor",
            "artifact_ids": list(artifact_ids.values()),
        },
    }
    if scenario_multipliers:
        payloads["scenario_comparison"] = {
            "status": "PASS",
            "production_artifact_id": artifact_ids["production_simulation_report"],
            "validation_artifact_id": artifact_ids["validation_report"],
            "route_direction_constraints_artifact_id": artifact_ids[
                "route_direction_constraints"
            ],
            "scenarios": [
                {
                    "scenario": f"demand_{int(round((multiplier - 1) * 100))}pct",
                    "demand_multiplier": multiplier,
                    "duration_seconds": 3600,
                    "status": "PASS",
                }
                for multiplier in scenario_multipliers
            ],
        }

    if od_shortfall or od_destination_shortfall:
        payloads["od_summary"]["NB"]["status"] = "CONDITIONAL_PASS"
        payloads["workflow_baseline_acceptance_g5"]["decisions"].append(
            {
                "scope": "workflow_baseline",
                "status": "accepted" if acceptance_for_shortfall else "pending",
                "subject": {
                    "artifact_id": artifact_ids["od_summary"]
                },
            }
        )
    if route_shortfall:
        payloads["route_summary"]["NB"] = {
            "status": "CONDITIONAL_PASS",
            "demand_difference_veh_h": route_shortfall,
            "directional_route_constraints_artifact_id": artifact_ids[
                "route_direction_constraints"
            ],
        }
        payloads["workflow_baseline_acceptance_g6"]["decisions"].append(
            {
                "scope": "workflow_baseline",
                "status": (
                    "accepted"
                    if acceptance_for_route_shortfall
                    else "pending"
                ),
                "subject": {
                    "artifact_id": artifact_ids["route_summary"]
                },
            }
        )

    manifest_artifacts = {}
    for name in ARTIFACT_NAMES:
        filename = (
            f"{name}.json"
            if name in payloads
            else f"{name}.md"
            if name == "technical_report"
            else f"{name}.geojson"
            if name == "route_corridor_sequence_input"
            else f"{name}.yaml"
            if name in {
                "od_execution_config",
                "route_execution_config",
                "analysis_execution_config",
            }
            else f"{name}.csv"
            if name.startswith("od_pairs_")
            else f"{name}.dat"
        )
        content = (
            json.dumps(payloads[name], sort_keys=True).encode("utf-8")
            if name in payloads
            else b"# Technical report\n"
            if name == "technical_report"
            else b'{"type":"LineString","coordinates":[[0,0],[1,0]]}'
            if name == "route_corridor_sequence_input"
            else f"{name} bytes".encode("utf-8")
        )
        (run_root / filename).write_bytes(content)
        input_ids = [
            artifact_ids[dependency]
            for dependency in ARTIFACT_DEPENDENCIES.get(
                name,
                tuple(
                    upstream
                    for upstream in ARTIFACT_NAMES
                    if name == "report_status" and upstream != name
                ),
            )
        ]
        if name == "data_summary" and data_summary_input_ids is not None:
            input_ids = list(data_summary_input_ids)
        manifest_artifacts[name] = {
            "artifact_id": artifact_ids[name],
            "path": filename,
            "producer": "test",
            "media_type": (
                "application/json"
                if name in payloads
                else "text/markdown"
                if name == "technical_report"
                else "application/geo+json"
                if name == "route_corridor_sequence_input"
                else "application/yaml"
                if name in {
                    "od_execution_config",
                    "route_execution_config",
                    "analysis_execution_config",
                }
                else "text/csv"
                if name.startswith("od_pairs_")
                else "application/octet-stream"
            ),
            "sha256": hashlib.sha256(content).hexdigest(),
            "scope": "run",
            "inputs": input_ids,
        }

    manifest = {
        "schema_version": 2,
        "workflow_id": "freeway-corridor-simulation",
        "execution_id": execution_id,
        "run_id": run_id,
        "corridor_id": "test-corridor",
        "run_root": run_root.relative_to(project_root).as_posix(),
        "artifacts": manifest_artifacts,
    }
    (run_root / "artifacts.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )

    registry_path = project_root / "runs" / "runs.db"
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(registry_path)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT, execution_id TEXT, agent TEXT, status TEXT, corridor_id TEXT,
            manifest_json TEXT, manifest_path TEXT
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS scenarios (
            run_id TEXT, execution_id TEXT, scenario_name TEXT, demand_multiplier REAL,
            duration_seconds INTEGER, status TEXT
        )
        """
    )
    records_root = run_root / "records"
    records_root.mkdir()
    rows = []
    for index, agent in enumerate(AGENTS):
        agent_manifest = {
            "schema_version": 1,
            "workflow_id": "freeway-corridor-simulation",
            "execution_id": execution_id,
            "run_id": run_id,
            "corridor_id": "test-corridor",
            "agent": agent,
            "status": "PASS",
            "inputs": [],
            "outputs": [],
        }
        manifest_path = records_root / f"agent-{index}.json"
        manifest_path.write_text(json.dumps(agent_manifest), encoding="utf-8")
        rows.append(
            (
                run_id,
                execution_id,
                agent,
                "PASS",
                "test-corridor",
                json.dumps(agent_manifest),
                str(manifest_path.relative_to(project_root)),
            )
        )
    connection.executemany(
        """
        INSERT INTO runs
        (run_id, execution_id, agent, status, corridor_id, manifest_json, manifest_path)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    connection.executemany(
        """
        INSERT INTO scenarios
        (run_id, execution_id, scenario_name, demand_multiplier, duration_seconds, status)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                run_id,
                execution_id,
                scenario["scenario"],
                scenario["demand_multiplier"],
                scenario["duration_seconds"],
                scenario["status"],
            )
            for scenario in payloads["scenario_comparison"]["scenarios"]
        ],
    )
    connection.commit()
    connection.close()
    return run_id


def configure_g4_fixture(
    project_root: Path,
    run_id: str,
    *,
    findings: dict,
    conditions: list[str],
    decision: str,
    review_input_overrides: dict | None = None,
) -> None:
    run_root = project_root / "runs" / run_id
    manifest_path = run_root / "artifacts.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest["artifacts"]
    input_sha256 = {
        "network": entries["network"]["sha256"],
        "ramp_mapping": entries["ramp_mapping_input"]["sha256"],
        "ramp_inventory": entries["ramp_inventory_input"]["sha256"],
    }
    finding_signature = hashlib.sha256(
        json.dumps(
            findings,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    def write_artifact(name: str, payload: dict) -> bytes:
        content = json.dumps(payload, sort_keys=True).encode("utf-8")
        artifact_path = run_root / entries[name]["path"]
        artifact_path.write_bytes(content)
        entries[name]["sha256"] = hashlib.sha256(content).hexdigest()
        return content

    report = json.loads(
        (run_root / entries["ramp_mapping_report"]["path"]).read_text(
            encoding="utf-8"
        )
    )
    report.update(findings)
    report.update(
        {
            "status": "CONDITIONAL_PASS" if conditions else "PASS",
            "finding_signature": finding_signature,
            "input_sha256": input_sha256,
            "manual_review_status": "VALID",
            "manual_review_errors": [],
            "blockers": [],
            "conditions": conditions,
        }
    )
    report_bytes = write_artifact("ramp_mapping_report", report)
    report_hash = hashlib.sha256(report_bytes).hexdigest()
    reconciliation = {
        "schema_version": 1,
        "corridor_id": "test-corridor",
        "status": (
            "RECONCILED_WITH_CONDITIONS"
            if conditions
            else "NO_UNRESOLVED_FINDINGS"
        ),
        "report_artifact_id": entries["ramp_mapping_report"]["artifact_id"],
        "report_sha256": report_hash,
        "finding_signature": finding_signature,
        "input_sha256": input_sha256,
        "findings": findings,
        "conditions": conditions,
        "hard_blockers": [],
    }
    write_artifact("ramp_mapping_reconciliation", reconciliation)
    reviewed_input_sha256 = dict(input_sha256)
    if review_input_overrides:
        reviewed_input_sha256.update(review_input_overrides)
    review = {
        "schema_version": 1,
        "corridor_id": "test-corridor",
        "review_scope": "G4_ramp_mapping",
        "reviewer": "Test reviewer",
        "reviewed_at": "2026-01-01T00:00:00Z",
        "decision": decision,
        "reviewed_input_sha256": reviewed_input_sha256,
        "finding_signature": finding_signature,
        "conditions": conditions,
        "review_notes": "Fixture review against exact G4 evidence.",
    }
    write_artifact("ramp_mapping_review", review)
    acceptance = {
        "schema_version": 1,
        "corridor_id": "test-corridor",
        "decisions": [
            {
                "scope": "workflow_baseline",
                "status": "rejected" if decision == "reject" else "accepted",
                "subject": {
                    "artifact_id": entries["ramp_mapping_report"]["artifact_id"],
                    "sha256": report_hash,
                },
                "review_artifact_id": entries["ramp_mapping_review"]["artifact_id"],
                "finding_signature": finding_signature,
                "conditions": conditions,
                "accepted_by": review["reviewer"],
                "accepted_at": review["reviewed_at"],
                "review_notes": review["review_notes"],
            }
        ],
    }
    write_artifact("ramp_mapping_acceptance", acceptance)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


class FullPipelineReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temporary_directory.name)
        self.config = valid_config(self.project_root)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def evaluate(self, run_id: str | None, target: str = "workflow_complete"):
        return evaluate_full_pipeline_readiness(
            self.config,
            project_root=self.project_root,
            target=target,
            run_id=run_id,
        )

    def test_no_run_is_incomplete_and_names_missing_run_evidence(self):
        report = self.evaluate(None, target="smoke")

        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertIn("Select a run", report["gates"][1]["missing_evidence"][0])

    def test_selected_run_without_manifest_is_incomplete(self):
        run_root = self.project_root / "runs" / "not-produced-yet"
        run_root.mkdir(parents=True)

        report = self.evaluate("not-produced-yet", target="smoke")

        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertIn("manifest is missing", report["gates"][0]["missing_evidence"][0])

    def test_complete_v2_evidence_reaches_workflow_complete(self):
        run_id = build_complete_run(self.project_root)

        report = self.evaluate(run_id)

        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(report["run_id"], run_id)
        self.assertEqual(report["schema_version"], 2)
        self.assertTrue(all(gate["status"] == "PASS" for gate in report["gates"]))

    def test_reviewed_ramp_mapping_gaps_allow_conditional_smoke_readiness(self):
        run_id = build_complete_run(self.project_root)
        configure_g4_fixture(
            self.project_root,
            run_id,
            findings={
                "missing_sumo_edges": [],
                "unmapped_movements": 1,
                "inventory_movements_missing_mapping": [
                    {
                        "direction": "NB",
                        "ramp_role": "ON_RAMP",
                        "roadway_id": "ramp-1",
                    }
                ],
                "mapping_movements_not_in_inventory": [],
                "invalid_inventory_rows": [],
                "invalid_mapping_rows": [],
                "duplicate_inventory_movements": [],
                "duplicate_mapping_movements": [],
            },
            conditions=[
                "1 required inventory movements lack a valid mapping."
            ],
            decision="accept_conditional_pass",
        )

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "READY")
        self.assertEqual(report["gates"][4]["status"], "CONDITIONAL_PASS")
        self.assertFalse(report["gates"][4]["missing_evidence"])

    def test_stale_ramp_mapping_review_blocks_readiness(self):
        run_id = build_complete_run(self.project_root)
        configure_g4_fixture(
            self.project_root,
            run_id,
            findings={
                "missing_sumo_edges": [],
                "unmapped_movements": 0,
                "inventory_movements_missing_mapping": [],
                "mapping_movements_not_in_inventory": [],
                "invalid_inventory_rows": [],
                "invalid_mapping_rows": [],
                "duplicate_inventory_movements": [],
                "duplicate_mapping_movements": [],
            },
            conditions=[],
            decision="accept",
            review_input_overrides={"network": "0" * 64},
        )

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["gates"][4]["status"], "BLOCKED")
        self.assertTrue(
            any("stale, or invalid" in blocker for blocker in report["gates"][4]["blockers"])
        )

    def test_missing_ramp_review_keeps_g4_incomplete(self):
        run_id = build_complete_run(self.project_root)
        run_root = self.project_root / "runs" / run_id
        manifest_path = run_root / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        del manifest["artifacts"]["ramp_mapping_review"]
        del manifest["artifacts"]["ramp_mapping_acceptance"]
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertEqual(report["gates"][4]["status"], "NOT_RUN")
        self.assertTrue(report["gates"][4]["missing_evidence"])

    def test_missing_network_edge_remains_blocked_without_manual_review(self):
        run_id = build_complete_run(self.project_root)
        run_root = self.project_root / "runs" / run_id
        manifest_path = run_root / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        del manifest["artifacts"]["ramp_mapping_review"]
        del manifest["artifacts"]["ramp_mapping_acceptance"]
        report_entry = manifest["artifacts"]["ramp_mapping_report"]
        report_path = run_root / report_entry["path"]
        ramp_report = json.loads(report_path.read_text(encoding="utf-8"))
        ramp_report["status"] = "FAIL"
        ramp_report["missing_sumo_edges"] = ["missing-edge"]
        ramp_report["blockers"] = [
            "One or more mapped SUMO edges are absent from this network."
        ]
        report_bytes = json.dumps(ramp_report, sort_keys=True).encode("utf-8")
        report_path.write_bytes(report_bytes)
        report_entry["sha256"] = hashlib.sha256(report_bytes).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["gates"][4]["status"], "BLOCKED")
        self.assertIn(
            "One or more mapped SUMO edges are absent from this network.",
            report["gates"][4]["blockers"],
        )

    def test_same_run_id_retries_require_and_accept_execution_selection(self):
        run_id = "reused-logical-run"
        build_complete_run(
            self.project_root,
            run_id=run_id,
            execution_id="attempt-1",
            physical_run_root="runs/retries/attempt-1",
        )
        build_complete_run(
            self.project_root,
            run_id=run_id,
            execution_id="attempt-2",
            physical_run_root="runs/retries/attempt-2",
        )

        ambiguous = self.evaluate(run_id)
        selected = evaluate_full_pipeline_readiness(
            self.config,
            project_root=self.project_root,
            target="workflow_complete",
            run_id=run_id,
            execution_id="attempt-2",
        )

        self.assertEqual(ambiguous["status"], "INCOMPLETE")
        self.assertTrue(
            any(
                "multiple executions" in item
                for item in ambiguous["gates"][0]["missing_evidence"]
            )
        )
        self.assertEqual(selected["status"], "COMPLETE")
        self.assertEqual(selected["execution_id"], "attempt-2")

    def test_scenario_registry_matches_comparison_artifact(self):
        run_id = build_complete_run(
            self.project_root,
            scenario_multipliers=(1.1, 1.2),
        )
        self.config["scenario"] = {"multipliers": [1.1, 1.2]}

        report = self.evaluate(run_id)

        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(report["gates"][10]["status"], "PASS")
        self.assertEqual(report["gates"][11]["status"], "PASS")

    def test_scenario_registry_drift_blocks_workflow_completion(self):
        run_id = build_complete_run(
            self.project_root,
            scenario_multipliers=(1.1,),
        )
        self.config["scenario"] = {"multipliers": [1.1]}
        connection = sqlite3.connect(self.project_root / "runs" / "runs.db")
        connection.execute(
            "UPDATE scenarios SET demand_multiplier = 1.3 WHERE run_id = ?",
            (run_id,),
        )
        connection.commit()
        connection.close()

        report = self.evaluate(run_id)

        self.assertEqual(report["status"], "BLOCKED")
        self.assertTrue(
            any(
                "does not match the comparison artifact" in item
                for item in report["gates"][11]["blockers"]
            )
        )

    def test_missing_scenario_registry_record_keeps_workflow_incomplete(self):
        run_id = build_complete_run(
            self.project_root,
            scenario_multipliers=(1.1,),
        )
        self.config["scenario"] = {"multipliers": [1.1]}
        connection = sqlite3.connect(self.project_root / "runs" / "runs.db")
        connection.execute("DELETE FROM scenarios WHERE run_id = ?", (run_id,))
        connection.commit()
        connection.close()

        report = self.evaluate(run_id)

        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertTrue(
            any(
                "missing scenario records" in item
                for item in report["gates"][11]["missing_evidence"]
            )
        )

    def test_duplicate_scenario_registry_record_blocks_workflow_completion(self):
        run_id = build_complete_run(
            self.project_root,
            scenario_multipliers=(1.1,),
        )
        self.config["scenario"] = {"multipliers": [1.1]}
        connection = sqlite3.connect(self.project_root / "runs" / "runs.db")
        connection.execute(
            """
            INSERT INTO scenarios
            (run_id, execution_id, scenario_name, demand_multiplier,
             duration_seconds, status)
            SELECT run_id, execution_id, scenario_name, demand_multiplier,
                   duration_seconds, status
            FROM scenarios WHERE run_id = ?
            """,
            (run_id,),
        )
        connection.commit()
        connection.close()

        report = self.evaluate(run_id)

        self.assertEqual(report["status"], "BLOCKED")
        self.assertTrue(
            any(
                "duplicate scenario records" in item
                for item in report["gates"][11]["blockers"]
            )
        )

    def test_v1_manifest_does_not_establish_v2_lineage(self):
        run_id = "legacy-run"
        run_root = self.project_root / "runs" / run_id
        run_root.mkdir(parents=True)
        (run_root / "artifacts.json").write_text(
            json.dumps({"schema_version": 1, "run_id": run_id, "artifacts": {}}),
            encoding="utf-8",
        )

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertTrue(
            any("Legacy artifact manifests" in item for item in report["gates"][0]["missing_evidence"])
        )

    def test_conditional_shortfall_requires_explicit_acceptance(self):
        run_id = build_complete_run(
            self.project_root,
            od_shortfall=1,
            acceptance_for_shortfall=False,
        )
        self.config["accepted_shortfalls"] = {"NB_OD_unallocated_veh_h": 2}

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertEqual(report["gates"][5]["status"], "CONDITIONAL_PASS")
        self.assertTrue(report["gates"][5]["missing_evidence"])

    def test_explicitly_accepted_shortfall_can_satisfy_readiness(self):
        run_id = build_complete_run(
            self.project_root,
            od_shortfall=1,
            acceptance_for_shortfall=True,
        )
        self.config["accepted_shortfalls"] = {"NB_OD_unallocated_veh_h": 2}

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "READY")
        self.assertEqual(report["gates"][5]["status"], "CONDITIONAL_PASS")
        self.assertFalse(report["gates"][5]["missing_evidence"])

    def test_destination_shortfall_requires_explicit_acceptance(self):
        run_id = build_complete_run(
            self.project_root,
            od_destination_shortfall=1,
        )
        self.config["accepted_shortfalls"] = {
            "NB_destination_shortfall_veh_h": 2
        }

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertEqual(report["gates"][5]["status"], "CONDITIONAL_PASS")
        self.assertTrue(report["gates"][5]["missing_evidence"])

    def test_destination_shortfall_above_limit_blocks_readiness(self):
        run_id = build_complete_run(
            self.project_root,
            od_destination_shortfall=3,
        )
        self.config["accepted_shortfalls"] = {
            "NB_destination_shortfall_veh_h": 2
        }

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["gates"][5]["status"], "BLOCKED")
        self.assertTrue(
            any(
                "unserved_destination_demand_veh_h 3 exceeds" in blocker
                for blocker in report["gates"][5]["blockers"]
            )
        )

    def test_explicitly_accepted_destination_shortfall_can_satisfy_readiness(self):
        run_id = build_complete_run(
            self.project_root,
            od_destination_shortfall=1,
            acceptance_for_shortfall=True,
        )
        self.config["accepted_shortfalls"] = {
            "NB_destination_shortfall_veh_h": 2
        }

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "READY")
        self.assertEqual(report["gates"][5]["status"], "CONDITIONAL_PASS")
        self.assertFalse(report["gates"][5]["missing_evidence"])

    def test_conditional_route_shortfall_requires_explicit_acceptance(self):
        run_id = build_complete_run(
            self.project_root,
            route_shortfall=1,
        )
        self.config["accepted_shortfalls"] = {"NB_route_veh_h": 2}

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertEqual(report["gates"][6]["status"], "CONDITIONAL_PASS")
        self.assertTrue(report["gates"][6]["missing_evidence"])

    def test_explicitly_accepted_route_shortfall_can_satisfy_readiness(self):
        run_id = build_complete_run(
            self.project_root,
            route_shortfall=1,
            acceptance_for_route_shortfall=True,
        )
        self.config["accepted_shortfalls"] = {"NB_route_veh_h": 2}

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "READY")
        self.assertEqual(report["gates"][6]["status"], "CONDITIONAL_PASS")
        self.assertFalse(report["gates"][6]["missing_evidence"])

    def test_artifact_input_from_another_run_blocks_data_gate(self):
        run_id = build_complete_run(
            self.project_root,
            data_summary_input_ids=("run-a-corridor-definition",),
        )

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["gates"][2]["status"], "BLOCKED")
        self.assertIn("same-run input IDs", report["gates"][2]["blockers"][0])

    def test_report_referencing_another_runs_network_is_blocked(self):
        run_a = build_complete_run(self.project_root, run_id="run-a")
        run_a_manifest = json.loads(
            (self.project_root / "runs" / run_a / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        run_a_network_id = run_a_manifest["artifacts"]["network"]["artifact_id"]
        run_b = build_complete_run(
            self.project_root,
            run_id="run-b",
            smoke_network_artifact_id=run_a_network_id,
        )

        report = self.evaluate(run_b, target="production")

        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["gates"][7]["status"], "BLOCKED")
        self.assertIn("registered network", report["gates"][7]["blockers"][0])

    def test_checksum_mismatch_blocks_run_evidence(self):
        run_id = build_complete_run(self.project_root)
        changed = (
            self.project_root / "runs" / run_id / "network.dat"
        )
        changed.write_text("changed after manifest", encoding="utf-8")

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("checksum", report["gates"][0]["blockers"][0].lower())

    def test_artifact_path_escape_blocks_run_evidence(self):
        run_id = build_complete_run(self.project_root)
        manifest_path = self.project_root / "runs" / run_id / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["artifacts"]["network"]["path"] = "../../outside.net.xml"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("path must be relative", report["gates"][0]["blockers"][0])

    def test_registered_run_with_missing_artifact_is_blocked(self):
        run_id = build_complete_run(self.project_root)
        (self.project_root / "runs" / run_id / "data_summary.json").unlink()

        report = self.evaluate(run_id)

        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("data_summary", report["gates"][0]["blockers"][0])

    def test_artifacts_without_registry_entries_remain_incomplete(self):
        run_id = build_complete_run(self.project_root)
        connection = sqlite3.connect(
            self.project_root / "runs" / "runs.db"
        )
        connection.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
        connection.commit()
        connection.close()

        report = self.evaluate(run_id)

        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertTrue(
            any(
                "not indexed in the run registry" in item
                for item in report["gates"][11]["missing_evidence"]
            )
        )

    def test_registry_manifest_drift_blocks_workflow_completion(self):
        run_id = build_complete_run(self.project_root)
        agent_manifest_path = (
            self.project_root
            / "runs"
            / run_id
            / "records"
            / "agent-0.json"
        )
        agent_manifest = json.loads(
            agent_manifest_path.read_text(encoding="utf-8")
        )
        agent_manifest["execution_id"] = "different-execution"
        agent_manifest_path.write_text(
            json.dumps(agent_manifest),
            encoding="utf-8",
        )

        report = self.evaluate(run_id)

        self.assertEqual(report["status"], "BLOCKED")
        self.assertTrue(
            any(
                "differs from the registry record" in item
                for item in report["gates"][11]["blockers"]
            )
        )

    def test_failed_route_validation_blocks_readiness(self):
        run_id = build_complete_run(self.project_root, invalid_route_count=1)

        report = self.evaluate(run_id, target="smoke")

        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["gates"][6]["status"], "BLOCKED")

    def test_failed_smoke_simulation_blocks_production_readiness(self):
        run_id = build_complete_run(self.project_root, smoke_status="FAIL")

        report = self.evaluate(run_id, target="production")

        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["gates"][7]["status"], "BLOCKED")

    def test_missing_project_input_blocks_full_pipeline(self):
        (self.project_root / self.config["inputs"]["gis_aadt"]).unlink()

        report = self.evaluate(None, target="smoke")

        self.assertEqual(report["status"], "BLOCKED")
        self.assertTrue(report["gates"][0]["blockers"])


if __name__ == "__main__":
    unittest.main()
