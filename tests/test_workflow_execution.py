import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from corridor_config import load_corridor_config
from contract_normalization import normalize_artifact_manifest
from run_registry import open_registry
from simulation_readiness import evaluate_full_pipeline_readiness
from workflow_execution import (
    ArtifactOutput,
    WorkflowGateFailedError,
    WorkflowStageBlockedError,
    create_execution,
    load_execution,
    record_g4_ramp_mapping_acceptance,
    record_g5_od_acceptance,
    record_g6_route_acceptance,
    record_g8_validation_acceptance,
    record_g10_analysis_acceptance,
    run_gated_stage,
)


def _readiness_report(**statuses):
    return {
        "status": "INCOMPLETE",
        "gates": [
            {"id": f"G{index}", "status": statuses.get(f"G{index}", "NOT_RUN")}
            for index in range(12)
        ],
    }


class WorkflowExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.config = {
            "project": {"id": "i4"},
            "outputs": {"runs": "runs"},
        }

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_retries_get_distinct_physical_roots_and_v2_manifests(self):
        first = create_execution(self.root, self.config, "i4-smoke")
        second = create_execution(self.root, self.config, "i4-smoke")

        self.assertNotEqual(first.execution_id, second.execution_id)
        self.assertNotEqual(first.run_root, second.run_root)
        for execution in (first, second):
            manifest = json.loads(
                (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["schema_version"], 2)
            self.assertEqual(manifest["run_id"], "i4-smoke")
            self.assertEqual(manifest["execution_id"], execution.execution_id)
            self.assertEqual(manifest["corridor_id"], "i4")
            normalized = normalize_artifact_manifest(
                manifest,
                expected_run_id=execution.run_id,
                project_root=self.root,
                runs_root=execution.runs_root,
                indexed_run_root=execution.run_root,
            )
            self.assertEqual(normalized.execution_id, execution.execution_id)
            self.assertEqual(normalized.run_root, execution.run_root)

        connection = open_registry(self.root / "runs" / "runs.db")
        try:
            rows = connection.execute(
                "SELECT DISTINCT execution_id FROM runs WHERE run_id=?",
                ("i4-smoke",),
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual({row["execution_id"] for row in rows}, {
            first.execution_id,
            second.execution_id,
        })

    def test_new_execution_is_resolved_by_the_readiness_evaluator(self):
        execution = create_execution(self.root, self.config, "i4-smoke")

        report = evaluate_full_pipeline_readiness(
            self.config,
            project_root=self.root,
            target="smoke",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )

        self.assertEqual(report["execution_id"], execution.execution_id)
        self.assertEqual(report["workflow_id"], "freeway-corridor-simulation")
        self.assertNotIn(
            "A valid v2 run artifact manifest is required for run evidence.",
            report["gates"][0]["missing_evidence"],
        )

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_exact_g4_acceptance_registers_review_and_resumes_controller(
        self,
        readiness,
    ):
        execution = create_execution(self.root, self.config, "i4-smoke")
        prerequisite_report = _readiness_report(
            **{
                "G0": "PASS",
                "G1": "PASS",
                "G2": "PASS",
                "G3": "PASS",
            }
        )
        awaiting_acceptance = _readiness_report(
            **{
                "G0": "PASS",
                "G1": "PASS",
                "G2": "PASS",
                "G3": "PASS",
                "G4": "NOT_RUN",
            }
        )
        awaiting_acceptance["gates"][4]["missing_evidence"] = [
            "Registered artifact 'ramp_mapping_review' is missing.",
            "Registered artifact 'ramp_mapping_acceptance' is missing.",
        ]
        accepted = _readiness_report(
            **{
                "G0": "PASS",
                "G1": "PASS",
                "G2": "PASS",
                "G3": "PASS",
                "G4": "PASS",
            }
        )
        readiness.side_effect = [
            prerequisite_report,
            awaiting_acceptance,
            awaiting_acceptance,
            accepted,
        ]
        finding_signature = "a" * 64
        input_sha256 = {
            "network": "b" * 64,
            "ramp_mapping": "c" * 64,
            "ramp_inventory": "d" * 64,
        }
        report_payload = {
            "status": "PASS",
            "corridor_id": execution.corridor_id,
            "manual_review_status": "MISSING",
            "manual_review_errors": [],
            "finding_signature": finding_signature,
            "input_sha256": input_sha256,
            "conditions": [],
            "blockers": [],
        }

        def produce_g4_report(stage_root):
            report_path = stage_root / "ramp_mapping_report.json"
            report_path.write_text(json.dumps(report_payload), encoding="utf-8")
            report_sha256 = hashlib.sha256(report_path.read_bytes()).hexdigest()
            reconciliation_path = (
                stage_root / "ramp_mapping_reconciliation.json"
            )
            reconciliation_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "corridor_id": execution.corridor_id,
                        "report_artifact_id": "g4-report-artifact",
                        "report_sha256": report_sha256,
                        "finding_signature": finding_signature,
                        "input_sha256": input_sha256,
                        "conditions": [],
                    }
                ),
                encoding="utf-8",
            )
            return {
                "ramp_mapping_report": ArtifactOutput(
                    report_path,
                    "Ramp Mapping Validator",
                    "application/json",
                    artifact_id="g4-report-artifact",
                ),
                "ramp_mapping_reconciliation": ArtifactOutput(
                    reconciliation_path,
                    "Ramp Mapping Reconciliation",
                    "application/json",
                    inputs=("ramp_mapping_report",),
                ),
            }

        with self.assertRaises(WorkflowGateFailedError):
            run_gated_stage(
                execution,
                "G4",
                "Ramp Mapping Validator",
                produce_g4_report,
            )
        artifact_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        report_record = artifact_manifest["artifacts"]["ramp_mapping_report"]
        loaded = load_execution(
            self.root,
            self.config,
            execution.run_id,
            execution.execution_id,
        )
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            record_g4_ramp_mapping_acceptance(
                loaded,
                accepted_artifact_id=report_record["artifact_id"],
                accepted_sha256="0" * 64,
                accepted_by="user",
                review_notes="Accepted the exact clean G4 report.",
            )

        with self.assertRaisesRegex(ValueError, "did not satisfy readiness"):
            record_g4_ramp_mapping_acceptance(
                loaded,
                accepted_artifact_id=report_record["artifact_id"],
                accepted_sha256=report_record["sha256"],
                accepted_by="user",
                review_notes="Accepted the exact clean G4 report.",
            )
        result = record_g4_ramp_mapping_acceptance(
            loaded,
            accepted_artifact_id=report_record["artifact_id"],
            accepted_sha256=report_record["sha256"],
            accepted_by="user",
            review_notes="Accepted the exact clean G4 report.",
        )
        self.assertEqual(result["report"], accepted)
        updated_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        review_record = updated_manifest["artifacts"]["ramp_mapping_review"]
        acceptance_record = updated_manifest["artifacts"]["ramp_mapping_acceptance"]
        self.assertEqual(
            acceptance_record["inputs"],
            [report_record["artifact_id"], review_record["artifact_id"]],
        )
        review = json.loads(
            (execution.run_root / review_record["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(review["finding_signature"], finding_signature)
        self.assertEqual(review["reviewed_input_sha256"], input_sha256)
        controller = json.loads(
            (execution.run_root / "agents" / "workflow_controller.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(controller["status"], "RUNNING")
        self.assertEqual(controller["resumptions"][0]["after_gate"], "G4")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_exact_g5_acceptance_is_registered_before_resuming_controller(
        self, readiness
    ):
        execution = create_execution(self.root, self.config, "i4-smoke")
        prerequisite_report = _readiness_report(
            **{
                "G0": "PASS",
                "G1": "PASS",
                "G2": "PASS",
                "G3": "PASS",
                "G4": "PASS",
            }
        )

        def g5_report(missing_evidence):
            report = _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "CONDITIONAL_PASS",
                }
            )
            gate = report["gates"][5]
            gate["blockers"] = []
            gate["missing_evidence"] = missing_evidence
            gate["conditions"] = ["OD shortfalls are within configured limits."]
            return report

        awaiting_acceptance = g5_report(
            ["An accepted workflow_baseline decision referencing this evidence is required."]
        )
        accepted = g5_report([])
        readiness.side_effect = [
            prerequisite_report,
            awaiting_acceptance,
            awaiting_acceptance,
            accepted,
        ]

        def produce_od_summary(stage_root):
            path = stage_root / "od_summary.json"
            path.write_text('{"status":"CONDITIONAL_PASS"}\n', encoding="utf-8")
            return {
                "od_summary": ArtifactOutput(
                    path,
                    "OD Agent",
                    "application/json",
                    artifact_id="od-summary-artifact",
                )
            }

        with self.assertRaises(WorkflowGateFailedError):
            run_gated_stage(
                execution,
                "G5",
                "OD Agent",
                produce_od_summary,
            )

        artifact_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        od_artifact = artifact_manifest["artifacts"]["od_summary"]
        loaded = load_execution(
            self.root,
            self.config,
            execution.run_id,
            execution.execution_id,
        )
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            record_g5_od_acceptance(
                loaded,
                accepted_artifact_id=od_artifact["artifact_id"],
                accepted_sha256="0" * 64,
                accepted_by="user",
                review_notes="Accepted the exact OD result.",
            )

        result = record_g5_od_acceptance(
            loaded,
            accepted_artifact_id=od_artifact["artifact_id"],
            accepted_sha256=od_artifact["sha256"],
            accepted_by="user",
            review_notes="Accepted the exact OD result.",
        )
        self.assertEqual(result["report"], accepted)

        updated_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        acceptance_artifact = updated_manifest["artifacts"][
            "workflow_baseline_acceptance_g5"
        ]
        self.assertEqual(
            acceptance_artifact["inputs"], [od_artifact["artifact_id"]]
        )
        acceptance_data = json.loads(
            (execution.run_root / acceptance_artifact["path"]).read_text(
                encoding="utf-8"
            )
        )
        decision = acceptance_data["decisions"][0]
        self.assertEqual(
            decision["subject"],
            {
                "artifact_id": od_artifact["artifact_id"],
                "sha256": od_artifact["sha256"],
            },
        )
        controller = json.loads(
            (execution.run_root / "agents" / "workflow_controller.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(controller["status"], "RUNNING")
        self.assertEqual(
            controller["resumptions"][0]["acceptance_artifact_id"],
            acceptance_artifact["artifact_id"],
        )

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_exact_g6_acceptance_is_registered_for_route_summary(self, readiness):
        execution = create_execution(self.root, self.config, "i4-smoke")
        prerequisite_report = _readiness_report(
            **{
                "G0": "PASS",
                "G1": "PASS",
                "G2": "PASS",
                "G3": "PASS",
                "G4": "PASS",
                "G5": "PASS",
            }
        )

        def g6_report(missing_evidence):
            report = _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "PASS",
                    "G6": "CONDITIONAL_PASS",
                }
            )
            gate = report["gates"][6]
            gate["blockers"] = []
            gate["missing_evidence"] = missing_evidence
            gate["conditions"] = ["Route shortfalls are within configured limits."]
            return report

        awaiting_acceptance = g6_report(
            ["An accepted workflow_baseline decision referencing this evidence is required."]
        )
        accepted = g6_report([])
        readiness.side_effect = [
            prerequisite_report,
            awaiting_acceptance,
            awaiting_acceptance,
            accepted,
        ]

        def produce_route_summary(stage_root):
            path = stage_root / "route_summary.json"
            path.write_text('{"EB":{"status":"CONDITIONAL_PASS"}}\n', encoding="utf-8")
            return {
                "route_summary": ArtifactOutput(
                    path,
                    "Route Agent",
                    "application/json",
                    artifact_id="route-summary-artifact",
                )
            }

        with self.assertRaises(WorkflowGateFailedError):
            run_gated_stage(
                execution,
                "G6",
                "Route Agent",
                produce_route_summary,
            )

        artifact_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        route_artifact = artifact_manifest["artifacts"]["route_summary"]
        loaded = load_execution(
            self.root,
            self.config,
            execution.run_id,
            execution.execution_id,
        )
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            record_g6_route_acceptance(
                loaded,
                accepted_artifact_id=route_artifact["artifact_id"],
                accepted_sha256="0" * 64,
                accepted_by="user",
                review_notes="Accepted the exact route result.",
            )

        result = record_g6_route_acceptance(
            loaded,
            accepted_artifact_id=route_artifact["artifact_id"],
            accepted_sha256=route_artifact["sha256"],
            accepted_by="user",
            review_notes="Accepted the exact route result.",
        )
        self.assertEqual(result["report"], accepted)

        updated_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        acceptance_artifact = updated_manifest["artifacts"][
            "workflow_baseline_acceptance_g6"
        ]
        self.assertEqual(
            acceptance_artifact["inputs"], [route_artifact["artifact_id"]]
        )
        acceptance_data = json.loads(
            (execution.run_root / acceptance_artifact["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            acceptance_data["decisions"][0]["subject"],
            {
                "artifact_id": route_artifact["artifact_id"],
                "sha256": route_artifact["sha256"],
            },
        )
        controller = json.loads(
            (execution.run_root / "agents" / "workflow_controller.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(controller["status"], "RUNNING")
        self.assertEqual(controller["resumptions"][-1]["after_gate"], "G6")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_exact_g8_acceptance_is_registered_for_validation_report(
        self, readiness
    ):
        execution = create_execution(self.root, self.config, "i4-smoke")
        prerequisite_report = _readiness_report(
            **{
                f"G{index}": "PASS"
                for index in range(8)
            }
        )

        def g8_report(missing_evidence):
            report = _readiness_report(
                **{
                    **{f"G{index}": "PASS" for index in range(8)},
                    "G8": "CONDITIONAL_PASS",
                }
            )
            gate = report["gates"][8]
            gate["blockers"] = []
            gate["missing_evidence"] = missing_evidence
            gate["conditions"] = ["Validation reports accepted shortfalls."]
            return report

        awaiting_acceptance = g8_report(
            ["An accepted workflow_baseline decision referencing this evidence is required."]
        )
        accepted = g8_report([])
        readiness.side_effect = [
            prerequisite_report,
            awaiting_acceptance,
            awaiting_acceptance,
            accepted,
        ]

        def produce_validation_report(stage_root):
            path = stage_root / "validation_report.json"
            path.write_text(
                '{"status":"CONDITIONAL_PASS"}\n',
                encoding="utf-8",
            )
            return {
                "validation_report": ArtifactOutput(
                    path,
                    "Validation Agent",
                    "application/json",
                    artifact_id="validation-report-artifact",
                )
            }

        with self.assertRaises(WorkflowGateFailedError):
            run_gated_stage(
                execution,
                "G8",
                "Validation Agent",
                produce_validation_report,
            )

        artifact_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        validation_artifact = artifact_manifest["artifacts"]["validation_report"]
        loaded = load_execution(
            self.root,
            self.config,
            execution.run_id,
            execution.execution_id,
        )
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            record_g8_validation_acceptance(
                loaded,
                accepted_artifact_id=validation_artifact["artifact_id"],
                accepted_sha256="0" * 64,
                accepted_by="user",
                review_notes="Accepted the exact validation result.",
            )

        result = record_g8_validation_acceptance(
            loaded,
            accepted_artifact_id=validation_artifact["artifact_id"],
            accepted_sha256=validation_artifact["sha256"],
            accepted_by="user",
            review_notes="Accepted the exact validation result.",
        )
        self.assertEqual(result["report"], accepted)

        updated_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        acceptance_artifact = updated_manifest["artifacts"][
            "workflow_baseline_acceptance_g8"
        ]
        self.assertEqual(
            acceptance_artifact["inputs"],
            [validation_artifact["artifact_id"]],
        )
        acceptance_data = json.loads(
            (execution.run_root / acceptance_artifact["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            acceptance_data["decisions"][0]["subject"],
            {
                "artifact_id": validation_artifact["artifact_id"],
                "sha256": validation_artifact["sha256"],
            },
        )
        controller = json.loads(
            (execution.run_root / "agents" / "workflow_controller.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(controller["status"], "RUNNING")
        self.assertEqual(controller["resumptions"][-1]["after_gate"], "G8")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_exact_g10_acceptances_bind_each_conditional_report(self, readiness):
        execution = create_execution(self.root, self.config, "i4-smoke")
        prerequisite_report = _readiness_report(
            **{f"G{index}": "PASS" for index in range(10)}
        )

        def g10_report(missing_evidence):
            report = _readiness_report(
                **{
                    **{f"G{index}": "PASS" for index in range(10)},
                    "G10": "CONDITIONAL_PASS",
                }
            )
            gate = report["gates"][10]
            gate["blockers"] = []
            gate["missing_evidence"] = missing_evidence
            gate["conditions"] = [
                "Traffic-analysis limitations.",
                "One or more scenario results are conditional.",
            ]
            return report

        missing_acceptances = [
            "An accepted workflow_baseline decision referencing this evidence is required.",
            "An accepted scenario_result decision referencing this evidence is required.",
        ]
        awaiting_acceptance = g10_report(missing_acceptances)
        accepted = _readiness_report(
            **{
                **{f"G{index}": "PASS" for index in range(11)},
                "G10": "PASS",
            }
        )
        readiness.side_effect = [
            prerequisite_report,
            awaiting_acceptance,
            awaiting_acceptance,
            accepted,
        ]

        def produce_g10_reports(stage_root):
            traffic_path = stage_root / "traffic_analysis_summary.json"
            traffic_path.write_text(
                json.dumps(
                    {
                        "status": "PASS_WITH_REPORTED_LIMITATIONS",
                        "limitations": ["Accepted route shortfalls."],
                    }
                ),
                encoding="utf-8",
            )
            scenario_path = stage_root / "scenario_comparison.json"
            scenario_path.write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "scenarios": [
                            {"status": "CONDITIONAL_PASS"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return {
                "traffic_analysis_summary": ArtifactOutput(
                    traffic_path,
                    "Traffic Analysis Agent",
                    "application/json",
                    artifact_id="traffic-summary-artifact",
                ),
                "scenario_comparison": ArtifactOutput(
                    scenario_path,
                    "Scenario Analysis Agent",
                    "application/json",
                    artifact_id="scenario-comparison-artifact",
                ),
            }

        with self.assertRaises(WorkflowGateFailedError):
            run_gated_stage(
                execution,
                "G10",
                "Traffic and Scenario Analysis Agent G10",
                produce_g10_reports,
            )

        artifact_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        traffic_artifact = artifact_manifest["artifacts"]["traffic_analysis_summary"]
        scenario_artifact = artifact_manifest["artifacts"]["scenario_comparison"]
        loaded = load_execution(
            self.root,
            self.config,
            execution.run_id,
            execution.execution_id,
        )
        result = record_g10_analysis_acceptance(
            loaded,
            accepted_traffic_artifact_id=traffic_artifact["artifact_id"],
            accepted_traffic_sha256=traffic_artifact["sha256"],
            accepted_scenario_artifact_id=scenario_artifact["artifact_id"],
            accepted_scenario_sha256=scenario_artifact["sha256"],
            accepted_by="user",
            review_notes="Accepted these exact G10 results and their stated limitations.",
        )
        self.assertEqual(result["report"], accepted)

        updated_manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        acceptance_artifact = updated_manifest["artifacts"]["workflow_acceptance_g10"]
        self.assertEqual(
            acceptance_artifact["inputs"],
            [
                traffic_artifact["artifact_id"],
                scenario_artifact["artifact_id"],
            ],
        )
        acceptance_data = json.loads(
            (execution.run_root / acceptance_artifact["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            [decision["scope"] for decision in acceptance_data["decisions"]],
            ["workflow_baseline", "scenario_result"],
        )
        self.assertEqual(
            acceptance_data["decisions"][0]["subject"]["artifact_id"],
            traffic_artifact["artifact_id"],
        )
        self.assertEqual(
            acceptance_data["decisions"][1]["subject"]["artifact_id"],
            scenario_artifact["artifact_id"],
        )
        controller = json.loads(
            (execution.run_root / "agents" / "workflow_controller.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(controller["status"], "RUNNING")
        self.assertEqual(controller["resumptions"][-1]["after_gate"], "G10")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_stage_records_checksums_and_same_execution_input_ids(self, readiness):
        execution = create_execution(self.root, self.config, "i4-smoke")
        config_path = self.root / "configs" / "corridor.yaml"
        config_path.parent.mkdir()
        config_path.write_text("test: true\n", encoding="utf-8")
        readiness.side_effect = [
            _readiness_report(**{"G0": "PASS"}),
            _readiness_report(**{"G0": "PASS", "G1": "PASS"}),
            _readiness_report(**{"G0": "PASS", "G1": "PASS"}),
            _readiness_report(**{"G0": "PASS", "G1": "PASS", "G2": "PASS"}),
        ]

        def produce_corridor_report(run_root):
            path = run_root / "reports" / "corridor.json"
            path.parent.mkdir(parents=True)
            path.write_text('{"status":"PASS"}\n', encoding="utf-8")
            return {
                "corridor_definition_report": ArtifactOutput(
                    path.relative_to(run_root),
                    "Corridor Definition Agent",
                    "application/json",
                )
            }

        run_gated_stage(
            execution,
            "G1",
            "Corridor Definition Agent",
            produce_corridor_report,
            input_references=(
                {
                    "kind": "project_input",
                    "path": "configs/corridor.yaml",
                    "required": True,
                },
            ),
        )
        corridor_manifest = json.loads(
            (execution.run_root / "agents" / "g1_corridor_definition_agent.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(
            corridor_manifest["inputs"],
            [
                {
                    "kind": "project_input",
                    "path": "configs/corridor.yaml",
                    "required": True,
                }
            ],
        )
        self.assertEqual(
            corridor_manifest["input_files"], ["configs/corridor.yaml"]
        )

        def produce_data_summary(run_root):
            path = run_root / "reports" / "data.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"status":"PASS"}\n', encoding="utf-8")
            return {
                "data_summary": ArtifactOutput(
                    path,
                    "Data Agent",
                    "application/json",
                    inputs=("corridor_definition_report",),
                )
            }

        run_gated_stage(execution, "G2", "Data Agent", produce_data_summary)

        manifest = json.loads(
            (execution.run_root / "artifacts.json").read_text(encoding="utf-8")
        )
        normalized = normalize_artifact_manifest(
            manifest,
            expected_run_id=execution.run_id,
            project_root=self.root,
            runs_root=execution.runs_root,
            indexed_run_root=execution.run_root,
        )
        corridor_artifact = manifest["artifacts"]["corridor_definition_report"]
        data_artifact = manifest["artifacts"]["data_summary"]
        self.assertIn("data_summary", normalized.artifacts)
        self.assertEqual(
            data_artifact["inputs"], [corridor_artifact["artifact_id"]]
        )
        stored_data = execution.run_root / data_artifact["path"]
        self.assertEqual(
            data_artifact["sha256"],
            hashlib.sha256(stored_data.read_bytes()).hexdigest(),
        )
        self.assertNotEqual(
            corridor_artifact["artifact_id"], data_artifact["artifact_id"]
        )
        agent_manifest = json.loads(
            (
                execution.run_root
                / "agents"
                / "g2_data_agent.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            agent_manifest["inputs"][0]["artifact_id"],
            corridor_artifact["artifact_id"],
        )
        self.assertEqual(
            agent_manifest["outputs"],
            [{"artifact_id": data_artifact["artifact_id"], "name": "data_summary"}],
        )

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_failed_prerequisite_records_block_and_does_not_run_stage(self, readiness):
        execution = create_execution(self.root, self.config, "i4-smoke")
        readiness.return_value = _readiness_report(**{"G0": "BLOCKED"})
        operation_called = False

        def operation(_):
            nonlocal operation_called
            operation_called = True
            return {}

        with self.assertRaises(WorkflowStageBlockedError):
            run_gated_stage(execution, "G1", "Corridor Definition Agent", operation)

        self.assertFalse(operation_called)
        connection = open_registry(self.root / "runs" / "runs.db")
        try:
            row = connection.execute(
                """
                SELECT status FROM runs
                WHERE run_id=? AND execution_id=? AND agent=?
                """,
                ("i4-smoke", execution.execution_id, "Corridor Definition Agent"),
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row["status"], "BLOCKED")
        controller = json.loads(
            (
                execution.run_root
                / "agents"
                / "workflow_controller.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(controller["status"], "BLOCKED")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_accepted_conditional_gates_allow_stage_progression(self, readiness):
        execution = create_execution(self.root, self.config, "i4-smoke")
        readiness.side_effect = [
            _readiness_report(**{"G0": "CONDITIONAL_PASS"}),
            _readiness_report(
                **{"G0": "CONDITIONAL_PASS", "G1": "CONDITIONAL_PASS"}
            ),
        ]

        def operation(stage_root):
            path = stage_root / "corridor.json"
            path.write_text('{"status":"CONDITIONAL_PASS"}\n', encoding="utf-8")
            return {
                "corridor_definition_report": ArtifactOutput(
                    path, "Corridor Definition Agent", "application/json"
                )
            }

        report = run_gated_stage(
            execution, "G1", "Corridor Definition Agent", operation
        )
        self.assertEqual(report["gates"][1]["status"], "CONDITIONAL_PASS")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_unaccepted_conditional_gate_blocks_stage_progression(self, readiness):
        execution = create_execution(self.root, self.config, "i4-smoke")
        report = _readiness_report(**{"G0": "CONDITIONAL_PASS"})
        report["gates"][0]["missing_evidence"] = [
            "An accepted decision referencing this evidence is required."
        ]
        readiness.return_value = report
        operation_called = False

        def operation(_):
            nonlocal operation_called
            operation_called = True
            return {}

        with self.assertRaises(WorkflowStageBlockedError):
            run_gated_stage(execution, "G1", "Corridor Definition Agent", operation)
        self.assertFalse(operation_called)

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_artifacts_outside_execution_root_fail_the_stage(self, readiness):
        execution = create_execution(self.root, self.config, "i4-smoke")
        readiness.return_value = _readiness_report(**{"G0": "PASS"})
        outside = self.root / "outside.json"
        outside.write_text('{"status":"PASS"}\n', encoding="utf-8")

        def operation(_):
            return {
                "corridor_definition_report": ArtifactOutput(
                    outside, "Corridor Definition Agent", "application/json"
                )
            }

        with self.assertRaisesRegex(ValueError, "must be inside this stage output root"):
            run_gated_stage(execution, "G1", "Corridor Definition Agent", operation)

        connection = open_registry(self.root / "runs" / "runs.db")
        try:
            row = connection.execute(
                """
                SELECT status FROM runs
                WHERE run_id=? AND execution_id=? AND agent=?
                """,
                ("i4-smoke", execution.execution_id, "Corridor Definition Agent"),
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row["status"], "FAIL")
        controller = json.loads(
            (
                execution.run_root
                / "agents"
                / "workflow_controller.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(controller["status"], "FAIL")

    def test_i4_routes_do_not_use_the_shortest_distance_default(self):
        config = load_corridor_config(PROJECT_ROOT / "configs" / "corridor.yaml")
        self.assertEqual(config["route"]["path_method"], "directed_breadth_first")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_nonpassing_stage_gate_stops_with_readiness_report(self, readiness):
        execution = create_execution(self.root, self.config, "i4-smoke")
        readiness.side_effect = [
            _readiness_report(**{"G0": "PASS"}),
            _readiness_report(**{"G0": "PASS", "G1": "NOT_RUN"}),
        ]

        def operation(run_root):
            path = run_root / "corridor.json"
            path.write_text("ok", encoding="utf-8")
            return {
                "corridor_definition_report": ArtifactOutput(
                    path, "Corridor Definition Agent", "application/json"
                )
            }

        with self.assertRaises(WorkflowGateFailedError) as raised:
            run_gated_stage(execution, "G1", "Corridor Definition Agent", operation)

        self.assertEqual(raised.exception.gate_id, "G1")
        self.assertEqual(raised.exception.report["gates"][1]["status"], "NOT_RUN")


if __name__ == "__main__":
    unittest.main()
