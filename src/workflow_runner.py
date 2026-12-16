"""Run the execution-scoped corridor workflow through smoke simulation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from corridor_config import load_corridor_config
from simulation_readiness import evaluate_full_pipeline_readiness
from workflow_adapters import (
    run_corridor_definition_stage,
    run_data_preparation_stage,
    run_network_baseline_stage,
    run_od_generation_stage,
    run_ramp_mapping_stage,
    run_route_generation_stage,
    run_analysis_and_scenarios_stage,
    run_production_simulation_stage,
    run_report_and_registry_stage,
    run_smoke_simulation_stage,
    run_validation_stage,
)
from workflow_execution import (
    WorkflowGateFailedError,
    create_execution,
    load_execution,
    record_g4_ramp_mapping_acceptance,
    record_g5_od_acceptance,
    record_g6_route_acceptance,
    record_g8_validation_acceptance,
    record_g10_analysis_acceptance,
)


def main() -> int:
    default_project_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description=(
            "Run gated corridor stages with execution-scoped acceptance options."
        )
    )
    parser.add_argument("--project-root", type=Path, default=default_project_root)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("configs") / "corridor.yaml",
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--execution-id")
    parser.add_argument("--run-g7-smoke", action="store_true")
    parser.add_argument("--run-g8-validation", action="store_true")
    parser.add_argument("--run-g9-production", action="store_true")
    parser.add_argument("--run-g10-analysis", action="store_true")
    parser.add_argument("--run-g11-report", action="store_true")
    parser.add_argument("--resume-g4-acceptance", action="store_true")
    parser.add_argument("--resume-g5-acceptance", action="store_true")
    parser.add_argument("--resume-g6-acceptance", action="store_true")
    parser.add_argument("--resume-g8-acceptance", action="store_true")
    parser.add_argument("--resume-g10-acceptance", action="store_true")
    parser.add_argument("--accepted-artifact-id")
    parser.add_argument("--accepted-sha256")
    parser.add_argument("--accepted-traffic-artifact-id")
    parser.add_argument("--accepted-traffic-sha256")
    parser.add_argument("--accepted-scenario-artifact-id")
    parser.add_argument("--accepted-scenario-sha256")
    parser.add_argument("--accepted-by")
    parser.add_argument("--acceptance-notes")
    args = parser.parse_args()

    project_root = args.project_root.expanduser().resolve()
    config_path = args.config.expanduser()
    if not config_path.is_absolute():
        config_path = project_root / config_path
    config_path = config_path.resolve(strict=True)
    config = load_corridor_config(config_path)
    acceptance_options = (
        args.resume_g4_acceptance,
        args.resume_g5_acceptance,
        args.resume_g6_acceptance,
        args.resume_g8_acceptance,
        args.resume_g10_acceptance,
    )
    stage_options = (
        args.run_g7_smoke,
        args.run_g8_validation,
        args.run_g9_production,
        args.run_g10_analysis,
        args.run_g11_report,
    )
    if any(stage_options) and any(acceptance_options):
        parser.error("Stage execution cannot be combined with acceptance options.")
    if sum(stage_options) > 1:
        parser.error("Choose only one workflow stage to run.")
    if sum(acceptance_options) > 1:
        parser.error("Choose only one workflow acceptance gate to resume.")
    if args.run_g7_smoke:
        if not args.execution_id:
            parser.error("--execution-id is required with --run-g7-smoke.")
        if any(
            (
                args.accepted_artifact_id,
                args.accepted_sha256,
                args.accepted_by,
                args.acceptance_notes,
            )
        ):
            parser.error("--run-g7-smoke cannot be combined with acceptance arguments.")
        execution = load_execution(
            project_root,
            config,
            args.run_id,
            args.execution_id,
        )
        try:
            run_smoke_simulation_stage(execution, config_path)
        except WorkflowGateFailedError as exc:
            print(f"{exc.gate_id} did not pass; downstream stages are blocked.")
            print(json.dumps(exc.report, indent=2))
            return 1
        report = evaluate_full_pipeline_readiness(
            config,
            project_root=project_root,
            target="workflow_complete",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
        print(json.dumps(report, indent=2))
        return 0
    if args.run_g8_validation:
        if not args.execution_id:
            parser.error("--execution-id is required with --run-g8-validation.")
        if any(
            (
                args.accepted_artifact_id,
                args.accepted_sha256,
                args.accepted_by,
                args.acceptance_notes,
            )
        ):
            parser.error(
                "--run-g8-validation cannot be combined with acceptance arguments."
            )
        execution = load_execution(
            project_root,
            config,
            args.run_id,
            args.execution_id,
        )
        try:
            run_validation_stage(execution, config_path)
        except WorkflowGateFailedError as exc:
            print(f"{exc.gate_id} did not pass; downstream stages are blocked.")
            print(json.dumps(exc.report, indent=2))
            return 1
        report = evaluate_full_pipeline_readiness(
            config,
            project_root=project_root,
            target="production",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
        print(json.dumps(report, indent=2))
        return 0
    if args.run_g10_analysis:
        if not args.execution_id:
            parser.error("--execution-id is required with --run-g10-analysis.")
        if any(
            (
                args.accepted_artifact_id,
                args.accepted_sha256,
                args.accepted_traffic_artifact_id,
                args.accepted_traffic_sha256,
                args.accepted_scenario_artifact_id,
                args.accepted_scenario_sha256,
                args.accepted_by,
                args.acceptance_notes,
            )
        ):
            parser.error(
                "--run-g10-analysis cannot be combined with acceptance arguments."
            )
        execution = load_execution(
            project_root,
            config,
            args.run_id,
            args.execution_id,
        )
        try:
            run_analysis_and_scenarios_stage(execution, config_path)
        except WorkflowGateFailedError as exc:
            print(f"{exc.gate_id} did not pass; downstream stages are blocked.")
            print(json.dumps(exc.report, indent=2))
            return 1
        report = evaluate_full_pipeline_readiness(
            config,
            project_root=project_root,
            target="workflow_complete",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
        print(json.dumps(report, indent=2))
        return 0
    if args.run_g11_report:
        if not args.execution_id:
            parser.error("--execution-id is required with --run-g11-report.")
        if any(
            (
                args.accepted_artifact_id,
                args.accepted_sha256,
                args.accepted_traffic_artifact_id,
                args.accepted_traffic_sha256,
                args.accepted_scenario_artifact_id,
                args.accepted_scenario_sha256,
                args.accepted_by,
                args.acceptance_notes,
            )
        ):
            parser.error("--run-g11-report cannot be combined with acceptance arguments.")
        execution = load_execution(
            project_root,
            config,
            args.run_id,
            args.execution_id,
        )
        try:
            run_report_and_registry_stage(execution, config_path)
        except WorkflowGateFailedError as exc:
            print(f"{exc.gate_id} did not pass; downstream stages are blocked.")
            print(json.dumps(exc.report, indent=2))
            return 1
        report = evaluate_full_pipeline_readiness(
            config,
            project_root=project_root,
            target="workflow_complete",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
        print(json.dumps(report, indent=2))
        return 0
    if args.run_g9_production:
        if not args.execution_id:
            parser.error("--execution-id is required with --run-g9-production.")
        if any(
            (
                args.accepted_artifact_id,
                args.accepted_sha256,
                args.accepted_by,
                args.acceptance_notes,
            )
        ):
            parser.error(
                "--run-g9-production cannot be combined with acceptance arguments."
            )
        execution = load_execution(
            project_root,
            config,
            args.run_id,
            args.execution_id,
        )
        try:
            run_production_simulation_stage(execution, config_path)
        except WorkflowGateFailedError as exc:
            print(f"{exc.gate_id} did not pass; downstream stages are blocked.")
            print(json.dumps(exc.report, indent=2))
            return 1
        report = evaluate_full_pipeline_readiness(
            config,
            project_root=project_root,
            target="workflow_complete",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
        print(json.dumps(report, indent=2))
        return 0
    if args.resume_g8_acceptance:
        if not args.execution_id:
            parser.error("--execution-id is required with --resume-g8-acceptance.")
        if not all(
            (
                args.accepted_artifact_id,
                args.accepted_sha256,
                args.accepted_by,
                args.acceptance_notes,
            )
        ):
            parser.error(
                "--resume-g8-acceptance requires the accepted artifact ID, "
                "SHA-256, reviewer, and acceptance notes."
            )
        execution = load_execution(
            project_root,
            config,
            args.run_id,
            args.execution_id,
        )
        acceptance = record_g8_validation_acceptance(
            execution,
            accepted_artifact_id=args.accepted_artifact_id,
            accepted_sha256=args.accepted_sha256,
            accepted_by=args.accepted_by,
            review_notes=args.acceptance_notes,
        )
        report = evaluate_full_pipeline_readiness(
            config,
            project_root=project_root,
            target="production",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
        print(
            json.dumps(
                {
                    "acceptance_artifact_id": acceptance["acceptance_artifact_id"],
                    "readiness": report,
                },
                indent=2,
            )
        )
        return 0
    if args.resume_g10_acceptance:
        if not args.execution_id:
            parser.error("--execution-id is required with --resume-g10-acceptance.")
        if not all((args.accepted_by, args.acceptance_notes)):
            parser.error(
                "--resume-g10-acceptance requires reviewer and acceptance notes."
            )
        if any((args.accepted_artifact_id, args.accepted_sha256)):
            parser.error(
                "--resume-g10-acceptance uses the traffic/scenario artifact arguments."
            )
        execution = load_execution(
            project_root,
            config,
            args.run_id,
            args.execution_id,
        )
        acceptance = record_g10_analysis_acceptance(
            execution,
            accepted_traffic_artifact_id=args.accepted_traffic_artifact_id,
            accepted_traffic_sha256=args.accepted_traffic_sha256,
            accepted_scenario_artifact_id=args.accepted_scenario_artifact_id,
            accepted_scenario_sha256=args.accepted_scenario_sha256,
            accepted_by=args.accepted_by,
            review_notes=args.acceptance_notes,
        )
        print(
            json.dumps(
                {
                    "acceptance_artifact_id": acceptance["acceptance_artifact_id"],
                    "readiness": acceptance["report"],
                },
                indent=2,
            )
        )
        return 0
    if args.resume_g4_acceptance:
        if not args.execution_id:
            parser.error("--execution-id is required with --resume-g4-acceptance.")
        if not all(
            (
                args.accepted_artifact_id,
                args.accepted_sha256,
                args.accepted_by,
                args.acceptance_notes,
            )
        ):
            parser.error(
                "--resume-g4-acceptance requires the report artifact ID, "
                "SHA-256, reviewer, and acceptance notes."
            )
        execution = load_execution(
            project_root,
            config,
            args.run_id,
            args.execution_id,
        )
        acceptance = record_g4_ramp_mapping_acceptance(
            execution,
            accepted_artifact_id=args.accepted_artifact_id,
            accepted_sha256=args.accepted_sha256,
            accepted_by=args.accepted_by,
            review_notes=args.acceptance_notes,
        )
        try:
            run_od_generation_stage(execution, config_path)
            run_route_generation_stage(execution, config_path)
        except WorkflowGateFailedError as exc:
            print(f"{exc.gate_id} did not pass; downstream stages are blocked.")
            print(
                json.dumps(
                    {
                        "acceptance_artifact_id": acceptance[
                            "acceptance_artifact_id"
                        ],
                        "readiness": exc.report,
                    },
                    indent=2,
                )
            )
            return 1
        report = evaluate_full_pipeline_readiness(
            config,
            project_root=project_root,
            target="smoke",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
        print(
            json.dumps(
                {
                    "acceptance_artifact_id": acceptance["acceptance_artifact_id"],
                    "readiness": report,
                },
                indent=2,
            )
        )
        return 0
    if args.resume_g6_acceptance:
        if not args.execution_id:
            parser.error("--execution-id is required with --resume-g6-acceptance.")
        if not all(
            (
                args.accepted_artifact_id,
                args.accepted_sha256,
                args.accepted_by,
                args.acceptance_notes,
            )
        ):
            parser.error(
                "--resume-g6-acceptance requires the accepted artifact ID, "
                "SHA-256, reviewer, and acceptance notes."
            )
        execution = load_execution(
            project_root,
            config,
            args.run_id,
            args.execution_id,
        )
        acceptance = record_g6_route_acceptance(
            execution,
            accepted_artifact_id=args.accepted_artifact_id,
            accepted_sha256=args.accepted_sha256,
            accepted_by=args.accepted_by,
            review_notes=args.acceptance_notes,
        )
        report = evaluate_full_pipeline_readiness(
            config,
            project_root=project_root,
            target="smoke",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
        print(
            json.dumps(
                {
                    "acceptance_artifact_id": acceptance["acceptance_artifact_id"],
                    "readiness": report,
                },
                indent=2,
            )
        )
        return 0
    if args.resume_g5_acceptance:
        if not args.execution_id:
            parser.error("--execution-id is required with --resume-g5-acceptance.")
        if not all(
            (
                args.accepted_artifact_id,
                args.accepted_sha256,
                args.accepted_by,
                args.acceptance_notes,
            )
        ):
            parser.error(
                "--resume-g5-acceptance requires the accepted artifact ID, "
                "SHA-256, reviewer, and acceptance notes."
            )
        execution = load_execution(
            project_root,
            config,
            args.run_id,
            args.execution_id,
        )
        acceptance = record_g5_od_acceptance(
            execution,
            accepted_artifact_id=args.accepted_artifact_id,
            accepted_sha256=args.accepted_sha256,
            accepted_by=args.accepted_by,
            review_notes=args.acceptance_notes,
        )
        try:
            run_route_generation_stage(execution, config_path)
        except WorkflowGateFailedError as exc:
            print(f"{exc.gate_id} did not pass; downstream stages are blocked.")
            print(
                json.dumps(
                    {
                        "acceptance_artifact_id": acceptance[
                            "acceptance_artifact_id"
                        ],
                        "readiness": exc.report,
                    },
                    indent=2,
                )
            )
            return 1
        report = evaluate_full_pipeline_readiness(
            config,
            project_root=project_root,
            target="workflow_complete",
            run_id=execution.run_id,
            execution_id=execution.execution_id,
        )
        print(
            json.dumps(
                {
                    "acceptance_artifact_id": acceptance["acceptance_artifact_id"],
                    "readiness": report,
                },
                indent=2,
            )
        )
        return 0
    if any(
        (
            args.accepted_artifact_id,
            args.accepted_sha256,
            args.accepted_traffic_artifact_id,
            args.accepted_traffic_sha256,
            args.accepted_scenario_artifact_id,
            args.accepted_scenario_sha256,
            args.accepted_by,
            args.acceptance_notes,
        )
    ):
        parser.error(
            "Acceptance arguments require --resume-g4-acceptance, "
            "--resume-g5-acceptance or "
            "--resume-g6-acceptance, --resume-g8-acceptance, or "
            "--resume-g10-acceptance."
        )
    execution = create_execution(
        project_root,
        config,
        args.run_id,
        execution_id=args.execution_id,
    )
    print(
        json.dumps(
            {
                "run_id": execution.run_id,
                "execution_id": execution.execution_id,
                "run_root": execution.run_root.relative_to(project_root).as_posix(),
            },
            indent=2,
        )
    )

    try:
        run_corridor_definition_stage(execution, config_path)
        run_data_preparation_stage(execution, config_path)
        run_network_baseline_stage(execution, config_path)
        run_ramp_mapping_stage(execution, config_path)
        run_od_generation_stage(execution, config_path)
        run_route_generation_stage(execution, config_path)
    except WorkflowGateFailedError as exc:
        print(f"{exc.gate_id} failed; downstream stages are blocked.")
        print(json.dumps(exc.report, indent=2))
        return 1
    report = evaluate_full_pipeline_readiness(
        config,
        project_root=project_root,
        target="smoke",
        run_id=execution.run_id,
        execution_id=execution.execution_id,
    )
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
