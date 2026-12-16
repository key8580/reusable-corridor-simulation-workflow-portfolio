import csv
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from workflow_adapters import (
    _configured_agent_script,
    _preparation_review_references,
    run_corridor_definition_stage,
    run_data_preparation_stage,
    run_network_baseline_stage,
    run_od_generation_stage,
    run_production_simulation_stage,
    run_ramp_mapping_stage,
    run_report_and_registry_stage,
    run_route_generation_stage,
    run_analysis_and_scenarios_stage,
    run_smoke_simulation_stage,
    run_validation_stage,
)
from workflow_execution import WorkflowGateFailedError, create_execution


def _readiness_report(**statuses):
    return {
        "status": "INCOMPLETE",
        "gates": [
            {"id": f"G{index}", "status": statuses.get(f"G{index}", "NOT_RUN")}
            for index in range(12)
        ],
    }


class WorkflowAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.config_path = self.root / "configs" / "corridor.yaml"
        self.config_path.parent.mkdir(parents=True)
        self.config_path.write_text("test: true\n", encoding="utf-8")
        for input_name in (
            "aadt.shp",
            "truck_volume.shp",
            "boundary_demand.json",
        ):
            (self.root / input_name).write_text("placeholder\n", encoding="utf-8")
        (self.root / "corridor_sequence.geojson").write_text(
            json.dumps(
                {
                    "type": "LineString",
                    "coordinates": [[0, 0], [30, 0]],
                }
            ),
            encoding="utf-8",
        )
        for script in (
            "experiments/i4_corridor/corridor_definition/corridor_definition_agent.py",
            "experiments/i4_corridor/data_agent_v2/data_agent.py",
            "experiments/i4_corridor/od_agent_v1/od_agent.py",
            "experiments/i4_corridor/route_agent_v1/route_agent.py",
            "experiments/i4_corridor/simulation_v1/simulation_agent.py",
            "experiments/i4_corridor/simulation_v1/validation_agent.py",
            "experiments/i4_corridor/traffic_analysis_agent_v1/traffic_analysis_agent.py",
            "experiments/i4_corridor/scenario_analysis_agent_v1/scenario_analysis_agent.py",
            "experiments/i4_corridor/report_agent_v1/report_agent.py",
        ):
            path = self.root / Path(script)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# test stub\n", encoding="utf-8")
        self.config = {
            "project": {"id": "i4", "name": "I-4"},
            "directions": {
                "EB": {
                    "enabled": True,
                    "origin_edges": ["eb-origin"],
                    "destination_edges": ["eb-destination"],
                    "corridor_order": "ascending",
                },
                "WB": {
                    "enabled": True,
                    "origin_edges": ["wb-origin"],
                    "destination_edges": ["wb-destination"],
                    "corridor_order": "descending",
                },
                "NB": {"enabled": False},
                "SB": {"enabled": False},
            },
            "inputs": {
                "gis_aadt": "aadt.shp",
                "gis_truck_volume": "truck_volume.shp",
                "corridor_sequence": "corridor_sequence.geojson",
                "boundary_demand": "boundary_demand.json",
            },
            "outputs": {"runs": "runs", "data_agent": "legacy_data"},
            "accepted_shortfalls": {
                "EB_OD_unallocated_veh_h": 1.0,
                "WB_destination_shortfall_veh_h": 1.0,
            },
            "route": {
                "path_method": "directed_breadth_first",
                "mainline_corridor_buffer_m": 50,
            },
            "agents": {
                "corridor_definition": (
                    "experiments/i4_corridor/corridor_definition/"
                    "corridor_definition_agent.py"
                ),
                "data_preparation": "experiments/i4_corridor/data_agent_v2/data_agent.py",
                "od_generation": "experiments/i4_corridor/od_agent_v1/od_agent.py",
                "route_generation": "experiments/i4_corridor/route_agent_v1/route_agent.py",
                "simulation": "experiments/i4_corridor/simulation_v1/simulation_agent.py",
                "validation": "experiments/i4_corridor/simulation_v1/validation_agent.py",
                "traffic_analysis": (
                    "experiments/i4_corridor/traffic_analysis_agent_v1/"
                    "traffic_analysis_agent.py"
                ),
                "scenario_analysis": (
                    "experiments/i4_corridor/scenario_analysis_agent_v1/"
                    "scenario_analysis_agent.py"
                ),
                "report": "experiments/i4_corridor/report_agent_v1/report_agent.py",
            },
        }
        self.execution = create_execution(
            self.root,
            self.config,
            "i4-adapter-test",
        )

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_agent_script_override_resolves_from_corridor_config(self):
        script = self.root / "custom_agents" / "od_agent.py"
        script.parent.mkdir()
        script.write_text("# custom agent\n", encoding="utf-8")
        self.config["agents"] = {"od_generation": "custom_agents/od_agent.py"}

        self.assertEqual(
            _configured_agent_script(self.execution, "od_generation"),
            script.resolve(),
        )

    def test_g0_review_binds_all_raw_and_generated_input_checksums(self):
        import hashlib

        raw_paths = {
            "gis_aadt": "aadt.shp",
            "gis_truck_volume": "truck_volume.shp",
            "gis_ramp_function": "ramp_function.shp",
            "gis_interchanges": "interchanges.shp",
            "source_network": "source.net.xml",
        }
        for value in raw_paths.values():
            path = self.root / value
            path.write_text(f"raw {value}\n", encoding="utf-8")
        generated_paths = {
            "corridor_sequence": "generated/sequence.geojson",
            "corridor_network": "generated/network.net.xml",
            "boundary_demand": "generated/boundary_demand.csv",
            "ramp_inventory": "generated/ramp_inventory.csv",
            "ramp_mapping": "generated/ramp_mapping.csv",
            "interchange_inventory": "generated/interchanges.csv",
            "ramp_review_candidates": "generated/ramp_review_candidates.csv",
        }
        for value in generated_paths.values():
            path = self.root / value
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"candidate {value}\n", encoding="utf-8")
        self.config["inputs"].update(raw_paths)
        self.config["inputs"].update(
            {
                key: value
                for key, value in generated_paths.items()
                if key != "ramp_review_candidates"
            }
        )
        self.config["preparation"] = {"required": True, "run_id": "g0-test"}

        def checksum(relative_path):
            return hashlib.sha256(
                (self.root / relative_path).read_bytes()
            ).hexdigest()

        manifest_path = self.root / "generated" / "preparation_manifest.json"
        acceptance_path = self.root / "generated" / "preparation_acceptance.json"
        network_acceptance_path = (
            self.root / "generated" / "network_baseline_acceptance.json"
        )
        self.config["inputs"]["preparation_manifest"] = "generated/preparation_manifest.json"
        self.config["inputs"]["preparation_acceptance"] = "generated/preparation_acceptance.json"
        manifest = {
            "schema_version": 1,
            "status": "PENDING_REVIEW",
            "corridor_id": "i4",
            "run_id": "g0-test",
            "raw_inputs": {
                key: {"path": value, "sha256": checksum(value)}
                for key, value in raw_paths.items()
            },
            "generated_outputs": {
                key: {"path": value, "sha256": checksum(value)}
                for key, value in generated_paths.items()
            },
        }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        acceptance_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "corridor_id": "i4",
                    "run_id": "g0-test",
                    "review_scope": "G0_corridor_inputs",
                    "decision": "accept",
                    "reviewer": "reviewer",
                    "review_notes": "Reviewed source and generated candidates.",
                    "raw_input_sha256": {
                        key: record["sha256"]
                        for key, record in manifest["raw_inputs"].items()
                    },
                    "generated_output_sha256": {
                        key: checksum(value)
                        for key, value in generated_paths.items()
                    },
                }
            ),
            encoding="utf-8",
        )
        network_acceptance_path.write_text(
            json.dumps(
                {
                    "run_id": "g0-test",
                    "project_id": "i4",
                    "acceptance_status": "accepted",
                    "accepted_by_user": True,
                    "acceptance_scope": "network baseline only",
                    "baseline_network": generated_paths["corridor_network"],
                    "baseline_network_sha256": checksum(
                        generated_paths["corridor_network"]
                    ),
                    "preparation_review": "generated/preparation_acceptance.json",
                }
            ),
            encoding="utf-8",
        )
        self.config["baseline_acceptance"] = {
            "run_id": "g0-test",
            "status": "ACCEPTED",
            "acceptance_record": "generated/network_baseline_acceptance.json",
        }
        execution = create_execution(self.root, self.config, "g0-review-test")

        references = _preparation_review_references(execution)

        self.assertEqual(len(references), 2)
        self.assertEqual(references[0]["path"], "generated/preparation_manifest.json")
        self.assertEqual(references[1]["path"], "generated/preparation_acceptance.json")
        (self.root / generated_paths["ramp_mapping"]).write_text(
            "changed after acceptance\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "changed after acceptance"):
            _preparation_review_references(execution)

    def test_g3_rejects_g0_network_without_explicit_acceptance(self):
        network_path = self.root / "candidate.net.xml"
        network_path.write_text("<net />\n", encoding="utf-8")
        sumo_path = self.root / "sumo.exe"
        sumo_path.write_text("test stub\n", encoding="utf-8")
        self.config["inputs"]["corridor_network"] = network_path.name
        self.config["simulation"] = {"sumo_executable": str(sumo_path)}
        self.config["preparation"] = {"required": True, "run_id": "g0-test"}
        self.execution = create_execution(
            self.root,
            self.config,
            "g0-network-rejection-test",
        )

        with self.assertRaisesRegex(ValueError, "requires explicit network acceptance"):
            run_network_baseline_stage(self.execution, self.config_path)

    def test_od_generation_does_not_fall_back_to_i4_boundary_demand(self):
        self.config["inputs"].pop("boundary_demand")

        with self.assertRaisesRegex(ValueError, "boundary_demand.*missing"):
            run_od_generation_stage(self.execution, self.config_path)

    def _seed_g11_artifacts(self):
        names = (
            "corridor_definition_report",
            "data_summary",
            "network_summary",
            "network",
            "baseline_acceptance",
            "ramp_mapping_report",
            "ramp_mapping_reconciliation",
            "ramp_mapping_review",
            "ramp_mapping_acceptance",
            "ramp_mapping_input",
            "ramp_inventory_input",
            "od_summary",
            "od_execution_config",
            "od_pairs_eb",
            "od_pairs_wb",
            "route_corridor_sequence_input",
            "route_direction_constraints",
            "route_execution_config",
            "route_summary",
            "route_validation_report",
            "combined_route_file",
            "smoke_simulation_report",
            "validation_report",
            "production_simulation_report",
            "production_simulation_statistics",
            "workflow_baseline_acceptance_g5",
            "workflow_baseline_acceptance_g6",
            "workflow_baseline_acceptance_g8",
            "analysis_execution_config",
            "traffic_analysis_summary",
            "scenario_analysis_summary",
            "scenario_comparison",
            "workflow_acceptance_g10",
        )
        artifacts = {}
        upstream_root = self.execution.run_root / "upstream"
        upstream_root.mkdir()
        g10_run_root = (
            self.execution.run_root
            / "stages"
            / "g10"
            / "legacy-agent-runs"
            / self.execution.run_id
        )
        scenario_root = g10_run_root / "scenario"
        scenario_root.mkdir(parents=True)
        for name in names:
            path = (
                scenario_root / "scenario_comparison.json"
                if name == "scenario_comparison"
                else upstream_root / f"{name}.json"
            )
            if name == "scenario_comparison":
                payload = {
                    "status": "PASS",
                    "scenarios": [
                        {
                            "scenario": "demand_10pct",
                            "demand_multiplier": 1.1,
                            "duration_seconds": 3600,
                            "status": "CONDITIONAL_PASS",
                        }
                    ],
                }
            elif name == "traffic_analysis_summary":
                payload = {
                    "status": "PASS_WITH_REPORTED_LIMITATIONS",
                    "limitations": ["Accepted endpoint imbalance remains."],
                }
            elif name == "baseline_acceptance":
                payload = {
                    "decisions": [
                        {
                            "scope": "network_baseline",
                            "status": "accepted",
                            "subject": {
                                "artifact_id": "artifact-network",
                                "sha256": "c" * 64,
                            },
                        }
                    ]
                }
            elif name in {
                "workflow_baseline_acceptance_g5",
                "workflow_baseline_acceptance_g6",
                "workflow_baseline_acceptance_g8",
            }:
                gate_id = name[-2:].upper()
                payload = {
                    "decisions": [
                        {
                            "scope": "workflow_baseline",
                            "status": "accepted",
                            "gate_id": gate_id,
                            "subject": {
                                "artifact_id": f"artifact-{gate_id.lower()}",
                                "sha256": "d" * 64,
                            },
                        }
                    ]
                }
            elif name == "workflow_acceptance_g10":
                payload = {
                    "decisions": [
                        {
                            "scope": "workflow_baseline",
                            "status": "accepted",
                            "subject": {
                                "artifact_id": "traffic-artifact",
                                "sha256": "a" * 64,
                            },
                        },
                        {
                            "scope": "scenario_result",
                            "status": "accepted",
                            "subject": {
                                "artifact_id": "scenario-artifact",
                                "sha256": "b" * 64,
                            },
                        },
                    ]
                }
            else:
                payload = {"status": "PASS"}
            content = json.dumps(payload).encode("utf-8")
            path.write_bytes(content)
            artifacts[name] = {
                "artifact_id": f"artifact-{name}",
                "path": path.relative_to(self.execution.run_root).as_posix(),
                "producer": "test fixture",
                "media_type": "application/json",
                "sha256": hashlib.sha256(content).hexdigest(),
                "scope": "run",
            }

        scenario_manifest = {
            "run_id": self.execution.run_id,
            "corridor_id": self.execution.corridor_id,
            "agent": "Scenario Analysis Agent",
            "status": "CONDITIONAL_PASS",
            "warnings": ["demand_10pct has route shortfalls"],
            "input_files": [],
            "output_files": [],
        }
        (g10_run_root / "scenario_agent.json").write_text(
            json.dumps(scenario_manifest), encoding="utf-8"
        )
        artifact_manifest_path = self.execution.run_root / "artifacts.json"
        artifact_manifest = json.loads(
            artifact_manifest_path.read_text(encoding="utf-8")
        )
        artifact_manifest["artifacts"] = artifacts
        artifact_manifest_path.write_text(
            json.dumps(artifact_manifest), encoding="utf-8"
        )

    def _seed_g4_artifacts(self, network_xml):
        network_path = self.execution.run_root / "stages" / "g3" / "network.net.xml"
        data_summary_path = (
            self.execution.run_root / "stages" / "g2" / "data_summary.json"
        )
        network_path.parent.mkdir(parents=True)
        data_summary_path.parent.mkdir(parents=True)
        network_path.write_text(network_xml, encoding="utf-8")
        data_summary_path.write_text(
            json.dumps(
                {
                    "status": "PASS",
                    "corridor_id": self.execution.corridor_id,
                    "enabled_directions": [
                        direction
                        for direction, settings in self.execution.config[
                            "directions"
                        ].items()
                        if settings.get("enabled") is True
                    ],
                }
            ),
            encoding="utf-8",
        )
        manifest_path = self.execution.run_root / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["artifacts"].update(
            {
                "network": {
                    "artifact_id": "test-network",
                    "path": network_path.relative_to(
                        self.execution.run_root
                    ).as_posix(),
                    "producer": "Accepted Network Baseline",
                    "media_type": "application/xml",
                    "sha256": hashlib.sha256(network_path.read_bytes()).hexdigest(),
                    "scope": "run",
                },
                "data_summary": {
                    "artifact_id": "test-data-summary",
                    "path": data_summary_path.relative_to(
                        self.execution.run_root
                    ).as_posix(),
                    "producer": "Data Agent",
                    "media_type": "application/json",
                    "sha256": hashlib.sha256(
                        data_summary_path.read_bytes()
                    ).hexdigest(),
                    "scope": "run",
                },
            }
        )
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def _seed_g5_artifacts(self, network_xml, mapping_rows):
        self._seed_g4_artifacts(network_xml)
        mapping_source = self.root / "ramp_mapping.csv"
        self._write_ramp_csv(mapping_source, mapping_rows)
        mapping_path = (
            self.execution.run_root / "stages" / "g4" / "ramp_mapping.csv"
        )
        mapping_path.parent.mkdir(parents=True, exist_ok=True)
        mapping_path.write_bytes(mapping_source.read_bytes())
        network_record = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )["artifacts"]["network"]
        report_path = (
            self.execution.run_root / "stages" / "g4" / "ramp_mapping_report.json"
        )
        mapping_hash = hashlib.sha256(mapping_path.read_bytes()).hexdigest()
        report_path.write_text(
            json.dumps(
                {
                    "status": "PASS",
                    "corridor_id": "i4",
                    "enabled_directions": ["EB", "WB"],
                    "network_artifact_id": network_record["artifact_id"],
                    "missing_sumo_edges": [],
                    "manual_review_status": "VALID",
                    "input_sha256": {
                        "network": network_record["sha256"],
                        "ramp_mapping": mapping_hash,
                    },
                }
            ),
            encoding="utf-8",
        )
        manifest_path = self.execution.run_root / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["artifacts"].update(
            {
                "ramp_mapping_input": {
                    "artifact_id": "test-ramp-mapping",
                    "path": mapping_path.relative_to(
                        self.execution.run_root
                    ).as_posix(),
                    "producer": "G4",
                    "media_type": "text/csv",
                    "sha256": mapping_hash,
                    "scope": "run",
                },
                "ramp_mapping_report": {
                    "artifact_id": "test-ramp-report",
                    "path": report_path.relative_to(
                        self.execution.run_root
                    ).as_posix(),
                    "producer": "G4",
                    "media_type": "application/json",
                    "sha256": hashlib.sha256(
                        report_path.read_bytes()
                    ).hexdigest(),
                    "scope": "run",
                },
            }
        )
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def _fake_od_agent(self, unallocated_eb, unserved_wb=0):
        def fake_run(command, **_kwargs):
            output_root = Path(command[command.index("--output") + 1])
            output_root.mkdir(parents=True)
            summaries = {
                "EB": {
                    "direction": "EB",
                    "status": "FAIL" if unallocated_eb else "PASS",
                    "unallocated_origin_demand_veh_h": unallocated_eb,
                    "unserved_destination_demand_veh_h": 0,
                },
                "WB": {
                    "direction": "WB",
                    "status": "PASS",
                    "unallocated_origin_demand_veh_h": 0,
                    "unserved_destination_demand_veh_h": unserved_wb,
                },
            }
            (output_root / "od_summary.json").write_text(
                json.dumps(summaries),
                encoding="utf-8",
            )
            for direction in ("eb", "wb"):
                direction_root = output_root / direction
                direction_root.mkdir()
                (direction_root / "od_pairs.csv").write_text(
                    "origin,destination,vehicles_per_hour\n"
                    "origin-edge,destination-edge,1\n",
                    encoding="utf-8",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        return fake_run

    def _seed_g6_artifacts(self, network_xml, eb_demand=10, wb_demand=10):
        network_root = ET.fromstring(network_xml)
        if network_root.find("location") is None:
            network_root.insert(0, ET.Element("location", {"netOffset": "0,0"}))
        default_shapes = {
            "eb-origin": "0,0 5,0",
            "eb-mainline": "5,0 15,0",
            "eb-destination": "15,0 20,0",
            "wb-origin": "20,0 15,0",
            "wb-mainline": "15,0 5,0",
            "wb-destination": "5,0 0,0",
        }
        for edge in network_root.findall("edge"):
            edge_id = edge.get("id")
            if edge_id in default_shapes and edge.get("shape") is None:
                edge.set("shape", default_shapes[edge_id])
        network_xml = ET.tostring(network_root, encoding="unicode")
        self._seed_g5_artifacts(network_xml, [])
        self.config["route"] = {
            "path_method": "directed_breadth_first",
            "mainline_corridor_buffer_m": 50,
        }
        self.config["simulation"] = {"truck_share": 0.1}
        g5_root = self.execution.run_root / "stages" / "g5"
        g5_root.mkdir(parents=True, exist_ok=True)
        od_summary_path = g5_root / "od_summary.json"
        od_summary_path.write_text(
            json.dumps(
                {
                    "EB": {
                        "direction": "EB",
                        "status": "PASS",
                        "unallocated_origin_demand_veh_h": 0,
                        "unserved_destination_demand_veh_h": 0,
                    },
                    "WB": {
                        "direction": "WB",
                        "status": "PASS",
                        "unallocated_origin_demand_veh_h": 0,
                        "unserved_destination_demand_veh_h": 0,
                    },
                }
            ),
            encoding="utf-8",
        )
        od_config_path = g5_root / "od_execution_config.yaml"
        od_config_path.write_text("test: true\n", encoding="utf-8")
        pair_paths = {}
        for direction in ("EB", "WB"):
            pair_path = g5_root / direction.lower() / "od_pairs.csv"
            pair_path.parent.mkdir(parents=True)
            pair_path.write_text(
                "od_id,direction,origin_sumo_edge,destination_sumo_edge,od_demand_veh_h\n"
                f"{direction}-pair,{direction},{direction.lower()}-origin,"
                f"{direction.lower()}-destination,"
                f"{eb_demand if direction == 'EB' else wb_demand}\n",
                encoding="utf-8",
            )
            pair_paths[direction] = pair_path

        manifest_path = self.execution.run_root / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for name, path, media_type in (
            ("od_summary", od_summary_path, "application/json"),
            ("od_execution_config", od_config_path, "application/yaml"),
            *(
                (
                    f"od_pairs_{direction.lower()}",
                    pair_paths[direction],
                    "text/csv",
                )
                for direction in ("EB", "WB")
            ),
        ):
            manifest["artifacts"][name] = {
                "artifact_id": f"test-{name}",
                "path": path.relative_to(self.execution.run_root).as_posix(),
                "producer": "G5",
                "media_type": media_type,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "scope": "run",
            }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g7_registers_smoke_evidence_for_execution_artifacts(
        self,
        run_command,
        readiness,
    ):
        network_path = self.execution.run_root / "stages" / "g3" / "network.net.xml"
        route_path = (
            self.execution.run_root
            / "stages"
            / "g6"
            / "combined_routes.rou.xml"
        )
        network_path.parent.mkdir(parents=True)
        route_path.parent.mkdir(parents=True)
        network_path.write_text("<net/>", encoding="utf-8")
        route_path.write_text("<routes/>", encoding="utf-8")
        network_id = "g7-test-network"
        route_id = "g7-test-routes"
        manifest_path = self.execution.run_root / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["artifacts"].update(
            {
                "network": {
                    "artifact_id": network_id,
                    "path": network_path.relative_to(
                        self.execution.run_root
                    ).as_posix(),
                    "producer": "Network Agent",
                    "media_type": "application/xml",
                    "sha256": hashlib.sha256(network_path.read_bytes()).hexdigest(),
                    "scope": "run",
                },
                "combined_route_file": {
                    "artifact_id": route_id,
                    "path": route_path.relative_to(
                        self.execution.run_root
                    ).as_posix(),
                    "producer": "Route Agent",
                    "media_type": "application/xml",
                    "sha256": hashlib.sha256(route_path.read_bytes()).hexdigest(),
                    "scope": "run",
                },
            }
        )
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        readiness.side_effect = [
            _readiness_report(
                **{
                    f"G{index}": "PASS"
                    for index in range(7)
                }
            ),
            _readiness_report(
                **{
                    f"G{index}": "PASS"
                    for index in range(8)
                }
            ),
        ]

        def fake_simulation(command, **_kwargs):
            output_root = Path(
                command[command.index("--execution-output") + 1]
            )
            (output_root / "smoke.sumocfg").write_text(
                "<configuration/>", encoding="utf-8"
            )
            (output_root / "statistics.xml").write_text(
                "<statistics/>", encoding="utf-8"
            )
            (output_root / "smoke_simulation_report.json").write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "duration_s": 600,
                        "network_artifact_id": network_id,
                        "route_artifact_id": route_id,
                        "metrics": {
                            "loaded": 4,
                            "inserted": 4,
                            "completed_trips": 4,
                            "collisions": 0,
                            "teleports": 0,
                        },
                    }
                ),
                encoding="utf-8",
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        run_command.side_effect = fake_simulation

        run_smoke_simulation_stage(self.execution, self.config_path)

        command = run_command.call_args.args[0]
        self.assertIn(str(network_path), command)
        self.assertIn(str(route_path), command)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        report_record = manifest["artifacts"]["smoke_simulation_report"]
        self.assertEqual(
            report_record["inputs"],
            [network_id, route_id],
        )
        report = json.loads(
            (self.execution.run_root / report_record["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(report["network_artifact_id"], network_id)
        self.assertEqual(report["route_artifact_id"], route_id)

    @patch("workflow_adapters.subprocess.run")
    @patch("workflow_adapters.run_gated_stage")
    def test_g8_validation_uses_registered_run_artifacts(
        self, run_stage, run_command
    ):
        artifact_values = {
            "network": ("stages/g3/network.net.xml", b"<net/>"),
            "od_summary": ("stages/g5/od_summary.json", b"{}"),
            "route_summary": ("stages/g6/route_summary.json", b"{}"),
            "combined_route_file": ("stages/g6/combined.rou.xml", b"<routes/>"),
            "smoke_simulation_report": (
                "stages/g7/smoke_report.json",
                b"{}",
            ),
        }
        manifest_path = self.execution.run_root / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for name, (relative_path, content) in artifact_values.items():
            path = self.execution.run_root / Path(relative_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            manifest["artifacts"][name] = {
                "artifact_id": f"test-{name}",
                "path": relative_path,
                "producer": "Test",
                "media_type": "application/json",
                "sha256": hashlib.sha256(content).hexdigest(),
                "scope": "run",
            }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        def fake_validation(command, **_kwargs):
            output_root = Path(
                command[command.index("--execution-output") + 1]
            )
            lineage = {}
            for flag, key in (
                ("--network-artifact-id", "network_artifact_id"),
                ("--od-artifact-id", "od_artifact_id"),
                ("--route-summary-artifact-id", "route_summary_artifact_id"),
                ("--route-artifact-id", "route_artifact_id"),
                ("--smoke-artifact-id", "smoke_artifact_id"),
            ):
                lineage[key] = command[command.index(flag) + 1]
            (output_root / "validation_report.json").write_text(
                json.dumps({"status": "CONDITIONAL_PASS", **lineage}),
                encoding="utf-8",
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_gated_stage(execution, gate_id, _agent, operation, **_kwargs):
            self.assertEqual(gate_id, "G8")
            stage_root = execution.run_root / "stages" / "g8"
            stage_root.mkdir(parents=True)
            return operation(stage_root)

        run_command.side_effect = fake_validation
        run_stage.side_effect = fake_gated_stage

        outputs = run_validation_stage(self.execution, self.config_path)

        command = run_command.call_args.args[0]
        self.assertIn(
            str(self.execution.run_root / "stages/g6/route_summary.json"),
            command,
        )
        self.assertEqual(
            outputs["validation_report"].inputs,
            (
                "network",
                "od_summary",
                "route_summary",
                "combined_route_file",
                "smoke_simulation_report",
            ),
        )
        report = json.loads(
            Path(outputs["validation_report"].path).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            report["route_summary_artifact_id"],
            "test-route_summary",
        )

    @patch("workflow_adapters.subprocess.run")
    @patch("workflow_adapters.run_gated_stage")
    def test_g9_production_uses_accepted_execution_artifacts(
        self, run_stage, run_command
    ):
        self.config["simulation"] = {"production_duration": 3600}
        artifact_values = {
            "network": ("stages/g3/network.net.xml", b"<net/>"),
            "combined_route_file": (
                "stages/g6/combined.rou.xml",
                b"<routes/>",
            ),
            "validation_report": (
                "stages/g8/validation_report.json",
                json.dumps(
                    {
                        "status": "CONDITIONAL_PASS",
                        "network_loaded": True,
                        "network_artifact_id": "test-network",
                        "route_artifact_id": "test-combined_route_file",
                    }
                ).encode("utf-8"),
            ),
        }
        manifest_path = self.execution.run_root / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for name, (relative_path, content) in artifact_values.items():
            path = self.execution.run_root / Path(relative_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            manifest["artifacts"][name] = {
                "artifact_id": f"test-{name}",
                "path": relative_path,
                "producer": "Test",
                "media_type": "application/json",
                "sha256": hashlib.sha256(content).hexdigest(),
                "scope": "run",
            }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        def fake_production(command, **_kwargs):
            output_root = Path(
                command[command.index("--execution-output") + 1]
            )
            (output_root / "production.sumocfg").write_text(
                "<configuration/>",
                encoding="utf-8",
            )
            (output_root / "statistics.xml").write_text(
                "<statistics/>",
                encoding="utf-8",
            )
            (output_root / "production_simulation_report.json").write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "duration_s": 3600,
                        "network_artifact_id": "test-network",
                        "route_artifact_id": "test-combined_route_file",
                        "validation_artifact_id": "test-validation_report",
                        "metrics": {},
                    }
                ),
                encoding="utf-8",
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_gated_stage(execution, gate_id, _agent, operation, **_kwargs):
            self.assertEqual(gate_id, "G9")
            stage_root = execution.run_root / "stages" / "g9"
            stage_root.mkdir(parents=True)
            return operation(stage_root)

        run_command.side_effect = fake_production
        run_stage.side_effect = fake_gated_stage

        outputs = run_production_simulation_stage(
            self.execution,
            self.config_path,
        )

        command = run_command.call_args.args[0]
        self.assertIn("production", command)
        self.assertEqual(
            command[command.index("--validation-artifact-id") + 1],
            "test-validation_report",
        )
        self.assertEqual(
            outputs["production_simulation_report"].inputs,
            ("network", "combined_route_file", "validation_report"),
        )
        self.assertTrue(
            (self.execution.run_root / "stages/g9/production.sumocfg").is_file()
        )

    def _seed_g10_artifacts(self):
        self.config["simulation"] = {"production_duration": 3600}
        self.config["scenario"] = {"multipliers": [1.0, 1.1, 1.2]}
        artifact_values = {
            "network": ("stages/g3/network.net.xml", b"<net/>"),
            "ramp_mapping_input": (
                "stages/g4/ramp_mapping.csv",
                b"roadway_id,roadway_name\n",
            ),
            "route_direction_constraints": (
                "stages/g6/route_direction_constraints.json",
                json.dumps(
                    {
                        "schema_version": 1,
                        "artifact_id": "test-route_direction_constraints",
                    }
                ).encode("utf-8"),
            ),
            "route_corridor_sequence_input": (
                "stages/g6/corridor_sequence.geojson",
                b'{"type":"LineString","coordinates":[[0,0],[30,0]]}',
            ),
            "combined_route_file": (
                "stages/g6/combined.rou.xml",
                b"<routes/>",
            ),
            "validation_report": (
                "stages/g8/validation_report.json",
                json.dumps(
                    {
                        "status": "CONDITIONAL_PASS",
                        "network_loaded": True,
                        "network_artifact_id": "test-network",
                        "route_artifact_id": "test-combined_route_file",
                    }
                ).encode("utf-8"),
            ),
            "production_simulation_report": (
                "stages/g9/production_simulation_report.json",
                json.dumps(
                    {
                        "status": "PASS",
                        "duration_s": 3600,
                        "network_artifact_id": "test-network",
                        "route_artifact_id": "test-combined_route_file",
                        "validation_artifact_id": "test-validation_report",
                    }
                ).encode("utf-8"),
            ),
            "production_simulation_statistics": (
                "stages/g9/statistics.xml",
                b"<statistics/>",
            ),
            "od_pairs_eb": (
                "stages/g5/od_pairs_eb.csv",
                b"od_id,direction,origin_sumo_edge,destination_sumo_edge,od_demand_veh_h\n",
            ),
            "od_pairs_wb": (
                "stages/g5/od_pairs_wb.csv",
                b"od_id,direction,origin_sumo_edge,destination_sumo_edge,od_demand_veh_h\n",
            ),
        }
        manifest_path = self.execution.run_root / "artifacts.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for name, (relative_path, content) in artifact_values.items():
            path = self.execution.run_root / Path(relative_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            manifest["artifacts"][name] = {
                "artifact_id": f"test-{name}",
                "path": relative_path,
                "producer": "Test",
                "media_type": "application/json",
                "sha256": hashlib.sha256(content).hexdigest(),
                "scope": "run",
            }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    @patch("workflow_adapters.subprocess.run")
    @patch("workflow_adapters.run_gated_stage")
    def test_g10_isolates_agents_and_preserves_execution_lineage(
        self, run_stage, run_command
    ):
        self._seed_g10_artifacts()
        constraint_id = "test-route_direction_constraints"

        def fake_agent(command, **_kwargs):
            execution_config = yaml.safe_load(
                Path(command[command.index("--config") + 1]).read_text(
                    encoding="utf-8"
                )
            )
            local_run = (
                self.root
                / execution_config["outputs"]["runs"]
                / self.execution.run_id
            )
            if Path(command[1]).name == "traffic_analysis_agent.py":
                output = local_run / "traffic_analysis"
                output.mkdir(parents=True)
                (output / "corridor_performance_summary.json").write_text(
                    json.dumps(
                        {
                            "status": "PASS_WITH_REPORTED_LIMITATIONS",
                            "corridor_performance": {"simulation_end_s": 3600},
                            "limitations": ["Accepted route shortfalls."],
                        }
                    ),
                    encoding="utf-8",
                )
                (output / "traffic_analysis_report.csv").write_text(
                    "simulation_end_s\n3600\n",
                    encoding="utf-8",
                )
                (output / "corridor_flow_balance.csv").write_text(
                    "direction\nEB\n",
                    encoding="utf-8",
                )
            else:
                output = local_run / "scenario"
                output.mkdir(parents=True)
                scenario_results = []
                comparison_rows = []
                for label, multiplier in (
                    ("demand_10pct", 1.1),
                    ("demand_20pct", 1.2),
                ):
                    route_summary = {
                        direction: {
                            "status": "CONDITIONAL_PASS",
                            "directional_route_constraints_artifact_id": constraint_id,
                        }
                        for direction in ("EB", "WB")
                    }
                    scenario_results.append(
                        {
                            "scenario": label,
                            "demand_multiplier": multiplier,
                            "duration_seconds": 3600,
                            "status": "CONDITIONAL_PASS",
                            "route_summary": route_summary,
                        }
                    )
                    comparison_rows.append(
                        {
                            "scenario": label,
                            "demand_multiplier": multiplier,
                            "duration_seconds": 3600,
                            "status": "CONDITIONAL_PASS",
                        }
                    )
                (output / "scenario_summary.json").write_text(
                    json.dumps(
                        {
                            "status": "CONDITIONAL_PASS",
                            "scenarios": scenario_results,
                        }
                    ),
                    encoding="utf-8",
                )
                (output / "scenario_comparison.json").write_text(
                    json.dumps({"scenarios": comparison_rows}),
                    encoding="utf-8",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_gated_stage(execution, gate_id, _agent, operation, **_kwargs):
            self.assertEqual(gate_id, "G10")
            stage_root = execution.run_root / "stages" / "g10"
            stage_root.mkdir(parents=True)
            return operation(stage_root)

        run_command.side_effect = fake_agent
        run_stage.side_effect = fake_gated_stage

        outputs = run_analysis_and_scenarios_stage(
            self.execution,
            self.config_path,
        )

        self.assertEqual(run_command.call_count, 2)
        config_path = self.execution.run_root / "stages/g10/execution_config.yaml"
        execution_config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.assertEqual(execution_config["scenario"]["multipliers"], [1.0, 1.1, 1.2])
        self.assertEqual(
            execution_config["inputs"]["directional_route_constraints"],
            "runs/"
            + self.execution.run_root.name
            + "/stages/g6/route_direction_constraints.json",
        )
        self.assertTrue(
            (self.root / execution_config["outputs"]["runs"]).resolve().is_relative_to(
                self.execution.run_root
            )
        )
        traffic_report = json.loads(
            Path(outputs["traffic_analysis_summary"].path).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(traffic_report["simulation_end_s"], 3600)
        self.assertEqual(
            traffic_report["production_artifact_id"],
            "test-production_simulation_report",
        )
        self.assertEqual(
            traffic_report["validation_artifact_id"],
            "test-validation_report",
        )
        comparison = json.loads(
            Path(outputs["scenario_comparison"].path).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(comparison["status"], "PASS")
        self.assertEqual(comparison["production_artifact_id"], "test-production_simulation_report")
        self.assertEqual(comparison["validation_artifact_id"], "test-validation_report")
        self.assertEqual(
            comparison["route_direction_constraints_artifact_id"],
            constraint_id,
        )
        self.assertIn("route_direction_constraints", outputs["scenario_comparison"].inputs)

    @patch("workflow_adapters.subprocess.run")
    @patch("workflow_adapters.run_gated_stage")
    def test_g10_rejects_shortest_path_scenario_configuration(
        self, run_stage, run_command
    ):
        self._seed_g10_artifacts()
        self.config["route"]["path_method"] = "shortest_distance"
        with self.assertRaisesRegex(ValueError, "directed_breadth_first"):
            run_analysis_and_scenarios_stage(
                self.execution,
                self.config_path,
            )
        run_stage.assert_not_called()
        run_command.assert_not_called()

    def _fake_route_agent(self, eb_unrouted=0):
        def fake_run(command, **_kwargs):
            output_root = Path(command[command.index("--output") + 1])
            output_root.mkdir(parents=True)
            execution_config = yaml.safe_load(
                Path(command[command.index("--config") + 1]).read_text(
                    encoding="utf-8"
                )
            )
            constraints_path = Path(
                execution_config["inputs"]["directional_route_constraints"]
            )
            constraints = json.loads(
                constraints_path.read_text(encoding="utf-8")
            )
            od_root = Path(command[command.index("--od-root") + 1])
            summaries = {}
            for direction in ("EB", "WB"):
                name = direction.lower()
                with (od_root / name / "od_pairs.csv").open(
                    encoding="utf-8",
                    newline="",
                ) as stream:
                    pair = next(csv.DictReader(stream))
                demand = float(pair["od_demand_veh_h"])
                unrouted = eb_unrouted if direction == "EB" else 0
                valid_demand = demand - unrouted
                route_id = f"route_{direction}-pair"
                route_edges = (
                    f"{name}-origin {name}-mainline {name}-destination"
                )
                route_lines = [
                    '<?xml version="1.0" encoding="UTF-8"?>',
                    "<routes>",
                    '  <vType id="passenger" vClass="passenger" />',
                    '  <vType id="truck" vClass="truck" />',
                ]
                validation_lines = [
                    "od_id,direction,origin_sumo_edge,destination_sumo_edge,"
                    "route_status,route_edges,od_demand_veh_h,failure_reason"
                ]
                has_route = valid_demand > 0 or (
                    demand == 0 and unrouted == 0
                )
                if has_route:
                    route_lines.extend(
                        [
                            f'  <route id="{route_id}" edges="{route_edges}" />',
                        ]
                    )
                    if valid_demand > 0:
                        route_lines.extend(
                            [
                                f'  <flow id="flow_{direction}_p" type="passenger" '
                                f'route="{route_id}" vehsPerHour="{valid_demand * 0.9}" />',
                                f'  <flow id="flow_{direction}_t" type="truck" '
                                f'route="{route_id}" vehsPerHour="{valid_demand * 0.1}" />',
                            ]
                        )
                    validation_lines.append(
                        f"{direction}-pair,{direction},{name}-origin,"
                        f"{name}-destination,PASS,\"{route_edges}\","
                        f"{demand},"
                    )
                if unrouted > 0:
                    validation_lines.append(
                        f"{direction}-pair,{direction},{name}-origin,"
                        f"{name}-destination,FAIL,,{unrouted},"
                        "route not found"
                    )
                route_lines.append("</routes>")
                direction_root = output_root / name
                direction_root.mkdir()
                (direction_root / "routes.rou.xml").write_text(
                    "\n".join(route_lines) + "\n",
                    encoding="utf-8",
                )
                (direction_root / "route_validation_report.csv").write_text(
                    "\n".join(validation_lines) + "\n",
                    encoding="utf-8",
                )
                summaries[direction] = {
                    "status": "PASS" if unrouted == 0 else "FAIL",
                    "direction": direction,
                    "od_pair_count": 1,
                    "valid_route_count": int(has_route),
                    "failed_route_count": int(unrouted > 0),
                    "od_demand_veh_h": demand,
                    "routed_demand_veh_h": valid_demand,
                    "demand_difference_veh_h": unrouted,
                    "path_method": "directed_breadth_first",
                    "directional_route_constraints_artifact_id": (
                        constraints["artifact_id"]
                    ),
                }
            (output_root / "route_summary.json").write_text(
                json.dumps(summaries),
                encoding="utf-8",
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        return fake_run

    def _write_ramp_csv(self, path, rows):
        fields = (
            "direction",
            "ramp_role",
            "roadway_id",
            "sumo_edge_id",
            "mapping_status",
        )
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)

    def _configure_g4_inputs(self, inventory_rows, mapping_rows):
        inventory_path = self.root / "ramp_inventory.csv"
        mapping_path = self.root / "ramp_mapping.csv"
        self._write_ramp_csv(inventory_path, inventory_rows)
        self._write_ramp_csv(mapping_path, mapping_rows)
        self.config["inputs"]["ramp_inventory"] = inventory_path.name
        self.config["inputs"]["ramp_mapping"] = mapping_path.name
        self.config["inputs"]["ramp_mapping_review"] = "ramp_mapping_review.json"

    def _write_g4_review(self, findings, conditions, decision):
        network_path = self.execution.run_root / "stages" / "g3" / "network.net.xml"
        input_sha256 = {
            "network": hashlib.sha256(network_path.read_bytes()).hexdigest(),
            "ramp_mapping": hashlib.sha256(
                (self.root / "ramp_mapping.csv").read_bytes()
            ).hexdigest(),
            "ramp_inventory": hashlib.sha256(
                (self.root / "ramp_inventory.csv").read_bytes()
            ).hexdigest(),
        }
        finding_signature = hashlib.sha256(
            json.dumps(
                findings,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        review_path = self.root / "ramp_mapping_review.json"
        review_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "corridor_id": "i4",
                    "review_scope": "G4_ramp_mapping",
                    "reviewer": "Test reviewer",
                    "reviewed_at": "2026-01-01T00:00:00Z",
                    "decision": decision,
                    "reviewed_input_sha256": input_sha256,
                    "finding_signature": finding_signature,
                    "conditions": conditions,
                    "review_notes": "Test-reviewed against this exact G4 audit.",
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g1_and_g2_run_in_isolated_stage_roots_with_lineage(
        self,
        run_command,
        readiness,
    ):
        readiness.side_effect = [
            _readiness_report(**{"G0": "PASS"}),
            _readiness_report(**{"G0": "PASS", "G1": "PASS"}),
            _readiness_report(**{"G0": "PASS", "G1": "PASS"}),
            _readiness_report(**{"G0": "PASS", "G1": "PASS", "G2": "PASS"}),
        ]

        def fake_run(command, **_kwargs):
            if "corridor_definition_agent.py" in command[1]:
                report_path = Path(command[command.index("--output") + 1])
                report_path.write_text(
                    json.dumps(
                        {
                            "status": "validated",
                            "project": {"id": "i4"},
                            "enabled_directions": ["EB", "WB"],
                            "directions": {"EB": {}, "WB": {}},
                        }
                    ),
                    encoding="utf-8",
                )
            else:
                execution_config = Path(command[command.index("--config") + 1])
                agent_config = yaml.safe_load(
                    execution_config.read_text(encoding="utf-8")
                )
                output = self.root / agent_config["outputs"]["data_agent"]
                output.mkdir(parents=True)
                (output / "data_agent_summary.json").write_text(
                    json.dumps(
                        {
                            "EB": {"status": "PASS"},
                            "WB": {"status": "PASS"},
                        }
                    ),
                    encoding="utf-8",
                )
                for direction in ("eb", "wb"):
                    direction_output = output / direction
                    direction_output.mkdir()
                    (direction_output / "corridor_demand.csv").write_text(
                        "demand\n100\n",
                        encoding="utf-8",
                    )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        run_command.side_effect = fake_run
        run_corridor_definition_stage(self.execution, self.config_path)
        run_data_preparation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        corridor = manifest["artifacts"]["corridor_definition_report"]
        data = manifest["artifacts"]["data_summary"]
        self.assertEqual(
            data["inputs"],
            [
                corridor["artifact_id"],
                manifest["artifacts"]["g2_execution_config"]["artifact_id"],
            ],
        )
        self.assertIn("data_eb_corridor_demand", manifest["artifacts"])
        self.assertIn("data_wb_corridor_demand", manifest["artifacts"])
        corridor_report = json.loads(
            (self.execution.run_root / corridor["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(corridor_report["status"], "PASS")
        self.assertEqual(corridor_report["corridor_id"], "i4")
        self.assertEqual(corridor_report["definition_status"], "validated")
        data_summary = json.loads(
            (self.execution.run_root / data["path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(data_summary["status"], "PASS")
        self.assertEqual(data_summary["enabled_directions"], ["EB", "WB"])
        self.assertTrue(data["path"].startswith("stages/g2/"))
        data_agent = json.loads(
            (self.execution.run_root / "agents" / "g2_data_agent.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertIn(
            {"artifact_id": data["artifact_id"], "name": "data_summary"},
            data_agent["outputs"],
        )
        self.assertNotIn(
            {
                "artifact_id": manifest["artifacts"]["g2_execution_config"][
                    "artifact_id"
                ],
                "name": "g2_execution_config",
            },
            data_agent["outputs"],
        )
        self.assertEqual(run_command.call_count, 2)

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g1_direction_mismatch_fails_without_registering_report(
        self,
        run_command,
        readiness,
    ):
        readiness.return_value = _readiness_report(**{"G0": "PASS"})

        def fake_run(command, **_kwargs):
            report_path = Path(command[command.index("--output") + 1])
            report_path.write_text(
                json.dumps(
                    {
                        "status": "validated",
                        "project": {"id": "i4"},
                        "enabled_directions": ["EB"],
                        "directions": {"EB": {}},
                    }
                ),
                encoding="utf-8",
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        run_command.side_effect = fake_run
        with self.assertRaisesRegex(ValueError, "does not match"):
            run_corridor_definition_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotIn("corridor_definition_report", manifest["artifacts"])

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g3_registers_accepted_network_copy_and_acceptance_lineage(
        self,
        run_command,
        readiness,
    ):
        network_path = self.root / "accepted.net.xml"
        boundary_edges = sorted(
            {
                edge
                for direction in ("EB", "WB")
                for key in ("origin_edges", "destination_edges")
                for edge in self.config["directions"][direction][key]
            }
        )
        network_path.write_text(
            "<net>"
            + "".join(f'<edge id="{edge}"/>' for edge in boundary_edges)
            + "</net>\n",
            encoding="utf-8",
        )
        sumo_path = self.root / "sumo.exe"
        sumo_path.write_text("test stub\n", encoding="utf-8")
        self.config["inputs"]["corridor_network"] = network_path.name
        self.config["simulation"] = {"sumo_executable": str(sumo_path)}
        readiness.side_effect = [
            _readiness_report(**{"G0": "PASS", "G1": "PASS", "G2": "PASS"}),
            _readiness_report(
                **{"G0": "PASS", "G1": "PASS", "G2": "PASS", "G3": "PASS"}
            ),
        ]
        run_command.return_value = SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="Warning: accepted baseline warning\n",
        )

        run_network_baseline_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        network = manifest["artifacts"]["network"]
        summary = manifest["artifacts"]["network_summary"]
        acceptance = manifest["artifacts"]["baseline_acceptance"]
        copied_network = self.execution.run_root / network["path"]
        self.assertEqual(copied_network.read_bytes(), network_path.read_bytes())
        expected_hash = hashlib.sha256(network_path.read_bytes()).hexdigest()
        self.assertEqual(network["sha256"], expected_hash)
        summary_payload = json.loads(
            (self.execution.run_root / summary["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(summary_payload["status"], "PASS")
        self.assertEqual(
            summary_payload["network_artifact_id"], network["artifact_id"]
        )
        self.assertEqual(summary_payload["edge_count"], len(boundary_edges))
        self.assertEqual(
            summary_payload["sumo_warnings"],
            ["Warning: accepted baseline warning"],
        )
        acceptance_payload = json.loads(
            (self.execution.run_root / acceptance["path"]).read_text(
                encoding="utf-8"
            )
        )
        decision = acceptance_payload["decisions"][0]
        self.assertEqual(decision["status"], "accepted")
        self.assertEqual(
            decision["subject"]["artifact_id"], network["artifact_id"]
        )
        self.assertIn("network_baseline", decision["scope"])
        self.assertEqual(
            summary["inputs"], [network["artifact_id"]]
        )
        self.assertEqual(
            acceptance["inputs"], [network["artifact_id"]]
        )
        self.assertEqual(run_command.call_count, 1)

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g3_verifies_profiled_prior_network_acceptance(
        self,
        run_command,
        readiness,
    ):
        network_path = self.root / "accepted.net.xml"
        boundary_edges = sorted(
            {
                edge
                for direction in ("EB", "WB")
                for key in ("origin_edges", "destination_edges")
                for edge in self.config["directions"][direction][key]
            }
        )
        network_path.write_text(
            "<net>"
            + "".join(f'<edge id="{edge}"/>' for edge in boundary_edges)
            + "</net>\n",
            encoding="utf-8",
        )
        network_sha256 = hashlib.sha256(network_path.read_bytes()).hexdigest()
        acceptance_run_id = "accepted-baseline"
        acceptance_path = self.root / "runs" / acceptance_run_id / "acceptance.json"
        acceptance_path.parent.mkdir(parents=True)
        acceptance_payload = {
            "run_id": acceptance_run_id,
            "project_id": "i75",
            "acceptance_status": "accepted",
            "accepted_by_user": True,
            "acceptance_scope": "network baseline only",
            "baseline_network": network_path.name,
            "baseline_network_sha256": network_sha256,
            "accepted_at": "2026-11-27T17:17:52.823-05:00",
        }
        acceptance_path.write_text(
            json.dumps(acceptance_payload),
            encoding="utf-8",
        )
        sumo_path = self.root / "sumo.exe"
        sumo_path.write_text("test stub\n", encoding="utf-8")
        self.config["project"] = {"id": "i75", "name": "I-75 Corridor"}
        self.config["inputs"]["corridor_network"] = network_path.name
        self.config["simulation"] = {"sumo_executable": str(sumo_path)}
        self.config["baseline_acceptance"] = {
            "status": "ACCEPTED_BY_USER",
            "run_id": acceptance_run_id,
            "acceptance_record": "runs/accepted-baseline/acceptance.json",
        }
        self.execution = create_execution(
            self.root,
            self.config,
            "i75-acceptance-test",
        )
        readiness.side_effect = [
            _readiness_report(**{"G0": "PASS", "G1": "PASS", "G2": "PASS"}),
            _readiness_report(
                **{"G0": "PASS", "G1": "PASS", "G2": "PASS", "G3": "PASS"}
            ),
        ]
        run_command.return_value = SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="",
        )

        run_network_baseline_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        acceptance_artifact = manifest["artifacts"]["baseline_acceptance"]
        recorded = json.loads(
            (self.execution.run_root / acceptance_artifact["path"]).read_text(
                encoding="utf-8"
            )
        )
        evidence = recorded["decisions"][0]["evidence"]
        self.assertEqual(evidence["kind"], "prior_user_acceptance_record")
        self.assertEqual(evidence["source_run_id"], acceptance_run_id)
        self.assertEqual(
            evidence["source_acceptance_sha256"],
            hashlib.sha256(acceptance_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(evidence["accepted_at"], acceptance_payload["accepted_at"])
        self.assertNotIn("I-4", json.dumps(recorded))

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g6_accepts_zero_demand_route_without_flows(
        self,
        run_command,
        readiness,
    ):
        network_xml = (
            '<net><edge id="eb-origin" type="highway.motorway"/>'
            '<edge id="eb-mainline" type="highway.motorway"/>'
            '<edge id="eb-destination" type="highway.motorway"/>'
            '<edge id="wb-origin" type="highway.motorway"/>'
            '<edge id="wb-mainline" type="highway.motorway"/>'
            '<edge id="wb-destination" type="highway.motorway"/>'
            '<connection from="eb-origin" to="eb-mainline"/>'
            '<connection from="eb-mainline" to="eb-destination"/>'
            '<connection from="wb-origin" to="wb-mainline"/>'
            '<connection from="wb-mainline" to="wb-destination"/>'
            '</net>\n'
        )
        self._seed_g6_artifacts(network_xml, wb_demand=0)
        readiness.side_effect = [
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "PASS",
                }
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "PASS",
                    "G6": "PASS",
                }
            ),
        ]
        run_command.side_effect = self._fake_route_agent()

        run_route_generation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        validation = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["route_validation_report"]["path"]
            ).read_text(encoding="utf-8")
        )
        route_xml = ET.parse(
            self.execution.run_root
            / manifest["artifacts"]["combined_route_file"]["path"]
        ).getroot()
        self.assertEqual(validation["status"], "PASS")
        self.assertEqual(
            validation["constraints_verified"]["invalid_routes"],
            0,
        )
        self.assertEqual(validation["directions"]["WB"]["valid_route_count"], 1)
        self.assertFalse(
            any(
                flow.get("route") == "route_WB-pair"
                for flow in route_xml.findall("flow")
            )
        )

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g3_rejects_network_missing_configured_boundary_edges(
        self,
        run_command,
        readiness,
    ):
        network_path = self.root / "accepted.net.xml"
        network_path.write_text(
            "<net><edge id=\"unrelated\"/></net>\n",
            encoding="utf-8",
        )
        sumo_path = self.root / "sumo.exe"
        sumo_path.write_text("test stub\n", encoding="utf-8")
        self.config["inputs"]["corridor_network"] = network_path.name
        self.config["simulation"] = {"sumo_executable": str(sumo_path)}
        readiness.return_value = _readiness_report(
            **{"G0": "PASS", "G1": "PASS", "G2": "PASS"}
        )

        with self.assertRaisesRegex(
            ValueError,
            "missing configured boundary edges",
        ):
            run_network_baseline_stage(self.execution, self.config_path)

        run_command.assert_not_called()
        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotIn("network", manifest["artifacts"])

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_g4_registers_valid_mapping_with_network_and_inventory_lineage(
        self,
        readiness,
    ):
        inventory_rows = [
            {
                "direction": "EB",
                "ramp_role": "ON_RAMP",
                "roadway_id": "road-1",
                "sumo_edge_id": "",
                "mapping_status": "",
            },
            {
                "direction": "EB",
                "ramp_role": "ON_RAMP",
                "roadway_id": "boundary-road",
                "sumo_edge_id": "",
                "mapping_status": "",
            },
        ]
        mapping_rows = [
            {
                "direction": "EB",
                "ramp_role": "ON_RAMP",
                "roadway_id": "road-1",
                "sumo_edge_id": "edge-1",
                "mapping_status": "mapped_manual",
            }
        ]
        self.config["directions"]["EB"]["origin_roadways"] = ["boundary-road"]
        self._configure_g4_inputs(inventory_rows, mapping_rows)
        network_xml = "<net><edge id=\"edge-1\"/></net>\n"
        self._seed_g4_artifacts(network_xml)
        self._write_g4_review(
            {
                "missing_sumo_edges": [],
                "unmapped_movements": 0,
                "inventory_movements_missing_mapping": [],
                "mapping_movements_not_in_inventory": [],
                "invalid_inventory_rows": [],
                "invalid_mapping_rows": [],
                "duplicate_inventory_movements": [],
                "duplicate_mapping_movements": [],
            },
            [],
            "accept",
        )
        readiness.return_value = _readiness_report(
            **{
                "G0": "PASS",
                "G1": "PASS",
                "G2": "PASS",
                "G3": "PASS",
                "G4": "PASS",
            }
        )

        run_ramp_mapping_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        report_record = manifest["artifacts"]["ramp_mapping_report"]
        report = json.loads(
            (self.execution.run_root / report_record["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["manual_review_status"], "VALID")
        self.assertEqual(report["missing_sumo_edges"], [])
        self.assertEqual(report["unmapped_movements"], 0)
        self.assertEqual(report["required_inventory_movement_count"], 1)
        self.assertEqual(len(report["boundary_excluded_movements"]), 1)
        self.assertEqual(
            report_record["inputs"],
            [
                manifest["artifacts"][name]["artifact_id"]
                for name in (
                    "network",
                    "data_summary",
                    "ramp_mapping_input",
                    "ramp_inventory_input",
                )
            ],
        )
        self.assertIn("ramp_mapping_reconciliation", manifest["artifacts"])
        self.assertIn("ramp_mapping_review", manifest["artifacts"])
        self.assertIn("ramp_mapping_acceptance", manifest["artifacts"])

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_g4_normalizes_json_mapping_and_rejects_bad_edges_and_network(
        self,
        readiness,
    ):
        network_path = self.root / "i75-network.net.xml"
        network_path.write_text(
            "<net>"
            '<edge id="nb-on-1"/>'
            '<edge id="sb-off-1"/>'
            '<edge id="sb-off-2"/>'
            "</net>\n",
            encoding="utf-8",
        )
        inventory_rows = [
            {
                "direction": "NB",
                "ramp_role": "on",
                "roadway_id": "nb-on",
                "along_corridor_m": "10",
                "demand_veh_per_hour": "100",
            },
            {
                "direction": "SB",
                "ramp_role": "off",
                "roadway_id": "sb-off",
                "along_corridor_m": "20",
                "demand_veh_per_hour": "200",
            },
        ]
        inventory_path = self.root / "i75-ramp-inventory.csv"
        with inventory_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(
                stream,
                fieldnames=(
                    "direction",
                    "ramp_role",
                    "roadway_id",
                    "along_corridor_m",
                    "demand_veh_per_hour",
                ),
            )
            writer.writeheader()
            writer.writerows(inventory_rows)
        mapping_payload = {
            "network_file": str(network_path),
            "validation": {
                "boundary_scope_resolution_status": "user_confirmed",
            },
            "ramps": [
                {
                    "direction": "NB",
                    "ramp_role": "on",
                    "gis_fid": 101,
                    "roadway_id": "nb-on",
                    "sumo_edge_ids": ["nb-on-1", "nb-on-2"],
                    "mapping_status": "PASS",
                },
                {
                    "direction": "SB",
                    "ramp_role": "off",
                    "gis_fid": 202,
                    "roadway_id": "sb-off",
                    "sumo_edge_ids": ["sb-off-1", "sb-off-2"],
                    "mapping_status": "USER_CONFIRMED",
                },
            ],
        }
        mapping_path = self.root / "i75-ramp-mapping.json"
        mapping_path.write_text(
            json.dumps(mapping_payload),
            encoding="utf-8",
        )
        self.config["project"] = {"id": "i75", "name": "I-75 Corridor"}
        self.config["directions"] = {
            "NB": {"enabled": True, "origin_roadways": [], "destination_roadways": []},
            "SB": {"enabled": True, "origin_roadways": [], "destination_roadways": []},
        }
        self.config["inputs"]["ramp_inventory"] = inventory_path.name
        self.config["inputs"]["ramp_mapping"] = mapping_path.name
        self.config["inputs"]["corridor_network"] = network_path.name
        self.execution = create_execution(
            self.root,
            self.config,
            "i75-json-mapping-test",
        )
        self._seed_g4_artifacts(network_path.read_text(encoding="utf-8"))
        readiness.side_effect = [
            _readiness_report(
                **{"G0": "PASS", "G1": "PASS", "G2": "PASS", "G3": "PASS"}
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                }
            ),
        ]

        run_ramp_mapping_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        mapping_record = manifest["artifacts"]["ramp_mapping_input"]
        report_record = manifest["artifacts"]["ramp_mapping_report"]
        report = json.loads(
            (self.execution.run_root / report_record["path"]).read_text(
                encoding="utf-8"
            )
        )
        with (
            self.execution.run_root / mapping_record["path"]
        ).open(encoding="utf-8", newline="") as stream:
            normalized_rows = list(csv.DictReader(stream))

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["missing_sumo_edges"], ["nb-on-2"])
        self.assertEqual(report["inventory_movement_count"], 2)
        self.assertEqual(report["required_inventory_movement_count"], 2)
        self.assertEqual(
            report["input_sha256"]["ramp_mapping"],
            mapping_record["sha256"],
        )
        self.assertEqual(
            [row["mapping_status"] for row in normalized_rows],
            ["mapped", "mapped_manual"],
        )
        self.assertEqual(
            normalized_rows[0]["sumo_edge_ids"],
            "nb-on-1;nb-on-2",
        )
        self.assertEqual(normalized_rows[0]["demand_veh_h"], "100")
        self.assertEqual(normalized_rows[1]["demand_veh_h"], "200")
        self.assertEqual(normalized_rows[0]["along_corridor_m"], "10")
        self.assertEqual(normalized_rows[1]["along_corridor_m"], "20")
        self.assertEqual(normalized_rows[1]["sumo_edge_id"], "sb-off-2")
        self.assertIn("ramp_mapping_source", manifest["artifacts"])
        self.assertIn(
            manifest["artifacts"]["ramp_mapping_source"]["artifact_id"],
            report_record["inputs"],
        )

        mismatched_network_path = self.root / "different-network.net.xml"
        mismatched_network_path.write_text("<net/>\n", encoding="utf-8")
        mismatched_payload = dict(mapping_payload)
        mismatched_payload["network_file"] = str(mismatched_network_path)
        mapping_path.write_text(json.dumps(mismatched_payload), encoding="utf-8")
        self.execution = create_execution(
            self.root,
            self.config,
            "i75-json-mapping-network-mismatch",
        )
        self._seed_g4_artifacts(network_path.read_text(encoding="utf-8"))
        readiness.side_effect = None
        readiness.return_value = _readiness_report(
            **{"G0": "PASS", "G1": "PASS", "G2": "PASS", "G3": "PASS"}
        )
        with self.assertRaisesRegex(ValueError, "different network"):
            run_ramp_mapping_stage(self.execution, self.config_path)

        malformed_payload = dict(mapping_payload)
        malformed_payload["ramps"] = [
            dict(mapping_payload["ramps"][0], sumo_edge_ids=["nb-on-1", 42]),
            mapping_payload["ramps"][1],
        ]
        mapping_path.write_text(json.dumps(malformed_payload), encoding="utf-8")
        self.execution = create_execution(
            self.root,
            self.config,
            "i75-json-mapping-malformed-path",
        )
        self._seed_g4_artifacts(network_path.read_text(encoding="utf-8"))
        readiness.side_effect = [
            _readiness_report(
                **{"G0": "PASS", "G1": "PASS", "G2": "PASS", "G3": "PASS"}
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                }
            ),
        ]
        run_ramp_mapping_stage(self.execution, self.config_path)
        malformed_manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        malformed_report_record = malformed_manifest["artifacts"][
            "ramp_mapping_report"
        ]
        malformed_report = json.loads(
            (self.execution.run_root / malformed_report_record["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(malformed_report["status"], "CONDITIONAL_PASS")
        self.assertTrue(malformed_report["invalid_mapping_rows"])

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_g4_accepts_hashed_manual_review_for_reviewable_gaps(self, readiness):
        inventory_rows = [
            {
                "direction": "EB",
                "ramp_role": "ON_RAMP",
                "roadway_id": "road-1",
                "sumo_edge_id": "",
                "mapping_status": "",
            },
        ]
        mapping_rows = []
        self._configure_g4_inputs(inventory_rows, mapping_rows)
        self._seed_g4_artifacts("<net><edge id=\"edge-1\"/></net>\n")
        conditions = [
            "1 required inventory movements lack a valid mapping."
        ]
        self._write_g4_review(
            {
                "missing_sumo_edges": [],
                "unmapped_movements": 1,
                "inventory_movements_missing_mapping": [
                    {
                        "direction": "EB",
                        "ramp_role": "ON_RAMP",
                        "roadway_id": "road-1",
                    }
                ],
                "mapping_movements_not_in_inventory": [],
                "invalid_inventory_rows": [],
                "invalid_mapping_rows": [],
                "duplicate_inventory_movements": [],
                "duplicate_mapping_movements": [],
            },
            conditions,
            "accept_conditional_pass",
        )
        readiness.return_value = _readiness_report(
            **{
                "G0": "PASS",
                "G1": "PASS",
                "G2": "PASS",
                "G3": "PASS",
                "G4": "CONDITIONAL_PASS",
            }
        )

        run_ramp_mapping_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        report = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["ramp_mapping_report"]["path"]
            ).read_text(encoding="utf-8")
        )
        acceptance = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["ramp_mapping_acceptance"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(report["status"], "CONDITIONAL_PASS")
        self.assertEqual(report["manual_review_status"], "VALID")
        self.assertEqual(report["conditions"], conditions)
        self.assertEqual(
            acceptance["decisions"][0]["status"],
            "accepted",
        )

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    def test_g4_blocks_missing_inventory_mappings_and_invalid_network_edges(
        self,
        readiness,
    ):
        inventory_rows = [
            {
                "direction": "EB",
                "ramp_role": "ON_RAMP",
                "roadway_id": "road-1",
                "sumo_edge_id": "",
                "mapping_status": "",
            },
            {
                "direction": "EB",
                "ramp_role": "OFF_RAMP",
                "roadway_id": "road-2",
                "sumo_edge_id": "",
                "mapping_status": "",
            },
        ]
        mapping_rows = [
            {
                "direction": "EB",
                "ramp_role": "ON_RAMP",
                "roadway_id": "road-1",
                "sumo_edge_id": "edge-1",
                "mapping_status": "mapped_manual",
            },
            {
                "direction": "EB",
                "ramp_role": "OFF_RAMP",
                "roadway_id": "road-extra",
                "sumo_edge_id": "missing-edge",
                "mapping_status": "mapped_manual",
            },
        ]
        self._configure_g4_inputs(inventory_rows, mapping_rows)
        self._seed_g4_artifacts("<net><edge id=\"edge-1\"/></net>\n")
        readiness.side_effect = [
            _readiness_report(
                **{"G0": "PASS", "G1": "PASS", "G2": "PASS", "G3": "PASS"}
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "BLOCKED",
                }
            ),
        ]

        with self.assertRaises(WorkflowGateFailedError):
            run_ramp_mapping_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        report_record = manifest["artifacts"]["ramp_mapping_report"]
        report = json.loads(
            (self.execution.run_root / report_record["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["missing_sumo_edges"], ["missing-edge"])
        self.assertEqual(report["unmapped_movements"], 1)
        self.assertEqual(
            report["inventory_movements_missing_mapping"][0]["roadway_id"],
            "road-2",
        )
        self.assertEqual(
            report["mapping_movements_not_in_inventory"][0]["roadway_id"],
            "road-extra",
        )

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g5_registers_clean_od_outputs_and_execution_lineage(
        self,
        run_command,
        readiness,
    ):
        self._seed_g5_artifacts("<net><edge id=\"edge-1\"/></net>\n", [])
        readiness.side_effect = [
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                }
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "PASS",
                }
            ),
        ]
        run_command.side_effect = self._fake_od_agent(0)

        run_od_generation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        artifacts = manifest["artifacts"]
        summary = json.loads(
            (self.execution.run_root / artifacts["od_summary"]["path"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(summary["EB"]["status"], "PASS")
        self.assertEqual(summary["WB"]["status"], "PASS")
        self.assertEqual(
            artifacts["od_summary"]["inputs"],
            [
                artifacts[name]["artifact_id"]
                for name in (
                    "network",
                    "data_summary",
                    "ramp_mapping_report",
                    "ramp_mapping_input",
                    "od_execution_config",
                )
            ],
        )
        self.assertIn("od_pairs_eb", artifacts)
        self.assertIn("od_pairs_wb", artifacts)
        generated_config = yaml.safe_load(
            (
                self.execution.run_root
                / artifacts["od_execution_config"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            generated_config["inputs"]["corridor_network"],
            str(self.execution.run_root / artifacts["network"]["path"]),
        )
        self.assertEqual(
            generated_config["inputs"]["ramp_mapping"],
            str(
                self.execution.run_root
                / artifacts["ramp_mapping_input"]["path"]
            ),
        )
        self.assertEqual(run_command.call_count, 1)

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g5_marks_within_limit_od_shortfall_conditional(
        self,
        run_command,
        readiness,
    ):
        self._seed_g5_artifacts("<net><edge id=\"edge-1\"/></net>\n", [])
        readiness.side_effect = [
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                }
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "CONDITIONAL_PASS",
                }
            ),
        ]
        run_command.side_effect = self._fake_od_agent(0.5)

        run_od_generation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        summary = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["od_summary"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(summary["EB"]["status"], "CONDITIONAL_PASS")
        self.assertEqual(summary["EB"]["source_agent_status"], "FAIL")
        self.assertEqual(summary["EB"]["accepted_limit_veh_h"], 1.0)

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g5_marks_within_limit_destination_shortfall_conditional(
        self,
        run_command,
        readiness,
    ):
        self._seed_g5_artifacts("<net><edge id=\"edge-1\"/></net>\n", [])
        readiness.side_effect = [
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                }
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "CONDITIONAL_PASS",
                }
            ),
        ]
        run_command.side_effect = self._fake_od_agent(0, unserved_wb=0.5)

        run_od_generation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        summary = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["od_summary"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(summary["WB"]["status"], "CONDITIONAL_PASS")
        self.assertEqual(
            summary["WB"]["accepted_destination_limit_veh_h"],
            1.0,
        )

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters._run_agent")
    def test_g11_generates_report_and_indexes_execution_scenarios(
        self,
        run_agent,
        readiness,
    ):
        self._seed_g11_artifacts()
        self.config["scenario"] = {"multipliers": [1.0, 1.1]}
        readiness.side_effect = [
            _readiness_report(
                **{f"G{index}": "PASS" for index in range(11)}
            ),
            _readiness_report(
                **{f"G{index}": "PASS" for index in range(12)}
            ),
        ]

        def fake_report_agent(command, *_args, **_kwargs):
            output = Path(command[command.index("--output") + 1])
            output.mkdir(parents=True)
            report_path = output / "I4_Technical_Report.md"
            report_path.write_text("# I-4 Technical Report\n", encoding="utf-8")
            (output / "report_status.json").write_text(
                json.dumps(
                    {
                        "agent": "Report Agent",
                        "project_id": "i4",
                        "status": "PASS",
                        "output": str(report_path),
                        "publication_status": "LOCAL_ONLY",
                    }
                ),
                encoding="utf-8",
            )
            manifest_path = output.parent / "report_agent.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "run_id": self.execution.run_id,
                        "corridor_id": "i4",
                        "agent": "Report Agent",
                        "status": "PASS",
                        "input_files": [],
                        "output_files": [str(report_path)],
                    }
                ),
                encoding="utf-8",
            )

        run_agent.side_effect = fake_report_agent

        run_report_and_registry_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        report_status = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["report_status"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertIn(
            manifest["artifacts"]["technical_report"]["artifact_id"],
            report_status["artifact_ids"],
        )
        self.assertIn(
            manifest["artifacts"]["report_status"]["artifact_id"],
            report_status["artifact_ids"],
        )
        self.assertEqual(report_status["baseline_acceptance_status"], "ACCEPTED")
        self.assertIn(
            "baseline_acceptance",
            {
                reference["acceptance_name"]
                for reference in report_status["acceptance_references"]
            },
        )
        self.assertEqual(
            report_status["g11_stage_record"]["status"],
            "PASS",
        )
        self.assertIn(
            {
                "agent": "Report and Run Registry Agent G11",
                "status": "PASS",
            },
            report_status["registry_summary"]["agents"],
        )
        for name in ("technical_report", "report_status"):
            record = manifest["artifacts"][name]
            output_path = self.execution.run_root / record["path"]
            self.assertEqual(
                hashlib.sha256(output_path.read_bytes()).hexdigest(),
                record["sha256"],
            )
        technical_report = (
            self.execution.run_root
            / manifest["artifacts"]["technical_report"]["path"]
        ).read_text(encoding="utf-8")
        self.assertIn("exec-202", technical_report)
        self.assertIn("Recorded acceptance decisions", technical_report)
        self.assertIn(
            "Registered agent manifests after G11 finalization: "
            f"{len(report_status['registry_summary']['agents'])}",
            technical_report,
        )
        self.assertIn("demand_10pct has route shortfalls", technical_report)

        connection = sqlite3.connect(self.execution.runs_root / "runs.db")
        try:
            indexed_manifests = {
                row[0]: (Path(row[1]), json.loads(row[2]))
                for row in connection.execute(
                    """
                    SELECT agent, manifest_path, manifest_json
                    FROM runs WHERE run_id=? AND execution_id=?
                    """,
                    (self.execution.run_id, self.execution.execution_id),
                )
            }
            scenario_rows = connection.execute(
                """
                SELECT scenario_name, demand_multiplier, duration_seconds, status
                FROM scenarios WHERE run_id=? AND execution_id=?
                """,
                (self.execution.run_id, self.execution.execution_id),
            ).fetchall()
        finally:
            connection.close()
        for agent_name in ("Report Agent", "Scenario Analysis Agent"):
            manifest_path, indexed_manifest = indexed_manifests[agent_name]
            self.assertEqual(indexed_manifest["schema_version"], 1)
            self.assertEqual(indexed_manifest["run_id"], self.execution.run_id)
            self.assertEqual(
                indexed_manifest["corridor_id"],
                self.execution.corridor_id,
            )
            self.assertTrue(indexed_manifest["workflow_id"])
            self.assertEqual(
                indexed_manifest["execution_id"],
                self.execution.execution_id,
            )
            self.assertEqual(
                json.loads(manifest_path.read_text(encoding="utf-8")),
                indexed_manifest,
            )
        self.assertEqual(
            scenario_rows,
            [("demand_10pct", 1.1, 3600, "CONDITIONAL_PASS")],
        )

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g5_blocks_destination_shortfall_above_configured_limit(
        self,
        run_command,
        readiness,
    ):
        self.config["accepted_shortfalls"]["WB_destination_shortfall_veh_h"] = 0.1
        self._seed_g5_artifacts("<net><edge id=\"edge-1\"/></net>\n", [])
        readiness.side_effect = [
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                }
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "BLOCKED",
                }
            ),
        ]
        run_command.side_effect = self._fake_od_agent(0, unserved_wb=0.5)

        with self.assertRaises(WorkflowGateFailedError):
            run_od_generation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        summary = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["od_summary"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(summary["WB"]["status"], "FAIL")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g5_blocks_od_shortfall_above_configured_limit(
        self,
        run_command,
        readiness,
    ):
        self.config["accepted_shortfalls"]["EB_OD_unallocated_veh_h"] = 0.1
        self._seed_g5_artifacts("<net><edge id=\"edge-1\"/></net>\n", [])
        readiness.side_effect = [
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                }
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "BLOCKED",
                }
            ),
        ]
        run_command.side_effect = self._fake_od_agent(0.5)

        with self.assertRaises(WorkflowGateFailedError):
            run_od_generation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        summary = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["od_summary"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(summary["EB"]["status"], "FAIL")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g5_rejects_non_finite_agent_shortfall(
        self,
        run_command,
        readiness,
    ):
        self._seed_g5_artifacts("<net><edge id=\"edge-1\"/></net>\n", [])
        readiness.return_value = _readiness_report(
            **{
                "G0": "PASS",
                "G1": "PASS",
                "G2": "PASS",
                "G3": "PASS",
                "G4": "PASS",
            }
        )

        def fake_run(command, **_kwargs):
            output_root = Path(command[command.index("--output") + 1])
            output_root.mkdir(parents=True)
            (output_root / "od_summary.json").write_text(
                json.dumps(
                    {
                        "EB": {
                            "direction": "EB",
                            "status": "FAIL",
                            "unallocated_origin_demand_veh_h": float("nan"),
                            "unserved_destination_demand_veh_h": 0,
                        },
                        "WB": {
                            "direction": "WB",
                            "status": "PASS",
                            "unallocated_origin_demand_veh_h": 0,
                            "unserved_destination_demand_veh_h": 0,
                        },
                    }
                ),
                encoding="utf-8",
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        run_command.side_effect = fake_run

        with self.assertRaisesRegex(ValueError, "must be finite and non-negative"):
            run_od_generation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotIn("od_summary", manifest["artifacts"])

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g6_builds_directional_routes_with_verified_lineage(
        self,
        run_command,
        readiness,
    ):
        network_xml = (
            '<net><location netOffset="0,0"/>'
            '<junction id="wb-mainline-from" x="15" y="0"/>'
            '<junction id="wb-mainline-to" x="5" y="0"/>'
            '<edge id="eb-origin" type="highway.motorway" shape="0,0 5,0"/>'
            '<edge id="eb-mainline" type="highway.motorway" shape="5,0 15,0"/>'
            '<edge id="eb-destination" type="highway.motorway" shape="15,0 20,0"/>'
            '<edge id="wb-origin" type="highway.motorway" shape="20,0 15,0"/>'
            '<edge id="wb-mainline" type="highway.motorway" '
            'from="wb-mainline-from" to="wb-mainline-to"/>'
            '<edge id="wb-destination" type="highway.motorway" shape="5,0 0,0"/>'
            '<edge id="eb-wb-link" type="highway.motorway_link" shape="10,0 10,10"/>'
            '<edge id="wb-eb-link" type="highway.motorway_link" shape="10,10 10,0"/>'
            '<connection from="eb-origin" to="eb-mainline"/>'
            '<connection from="eb-mainline" to="eb-destination"/>'
            '<connection from="wb-origin" to="wb-mainline"/>'
            '<connection from="wb-mainline" to="wb-destination"/>'
            '<connection from="eb-mainline" to="eb-wb-link"/>'
            '<connection from="eb-wb-link" to="wb-mainline"/>'
            '<connection from="wb-mainline" to="wb-eb-link"/>'
            '<connection from="wb-eb-link" to="eb-mainline"/>'
            '</net>\n'
        )
        self._seed_g6_artifacts(network_xml)
        readiness.side_effect = [
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "PASS",
                }
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "PASS",
                    "G6": "PASS",
                }
            ),
        ]
        run_command.side_effect = self._fake_route_agent()

        run_route_generation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        artifacts = manifest["artifacts"]
        route_summary = json.loads(
            (
                self.execution.run_root
                / artifacts["route_summary"]["path"]
            ).read_text(encoding="utf-8")
        )
        validation = json.loads(
            (
                self.execution.run_root
                / artifacts["route_validation_report"]["path"]
            ).read_text(encoding="utf-8")
        )
        route_xml = ET.parse(
            self.execution.run_root / artifacts["combined_route_file"]["path"]
        ).getroot()
        self.assertEqual(route_summary["EB"]["status"], "PASS")
        self.assertEqual(route_summary["WB"]["status"], "PASS")
        self.assertEqual(validation["status"], "PASS")
        self.assertEqual(
            validation["constraints_verified"],
            {
                "local_road_routes": 0,
                "opposite_direction_contamination": 0,
                "invalid_routes": 0,
                "interchange_bypass_routes": 0,
            },
        )
        self.assertEqual(len(route_xml.findall("route")), 2)
        self.assertEqual(
            validation["route_artifact_id"],
            artifacts["combined_route_file"]["artifact_id"],
        )
        self.assertIn(
            artifacts["od_pairs_eb"]["artifact_id"],
            artifacts["route_summary"]["inputs"],
        )
        self.assertIn(
            artifacts["ramp_mapping_input"]["artifact_id"],
            artifacts["combined_route_file"]["inputs"],
        )
        self.assertIn(
            artifacts["route_direction_constraints"]["artifact_id"],
            artifacts["route_summary"]["inputs"],
        )
        self.assertIn(
            artifacts["route_corridor_sequence_input"]["artifact_id"],
            artifacts["route_direction_constraints"]["inputs"],
        )
        constraints = json.loads(
            (
                self.execution.run_root
                / artifacts["route_direction_constraints"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            constraints["directions"]["EB"]["mainline_edges"],
            ["eb-mainline"],
        )
        self.assertNotIn(
            "wb-mainline",
            constraints["directions"]["EB"]["mainline_edges"],
        )
        self.assertNotIn(
            "wb-mainline",
            constraints["directions"]["EB"]["allowed_edges"],
        )
        self.assertEqual(
            constraints["corridor_sequence_artifact_id"],
            artifacts["route_corridor_sequence_input"]["artifact_id"],
        )
        self.assertEqual(
            validation["route_direction_constraints_artifact_id"],
            artifacts["route_direction_constraints"]["artifact_id"],
        )
        execution_config = yaml.safe_load(
            (
                self.execution.run_root
                / artifacts["route_execution_config"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            execution_config["route"]["path_method"],
            "directed_breadth_first",
        )
        self.assertEqual(run_command.call_count, 1)

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g6_marks_within_limit_unrouted_demand_conditional(
        self,
        run_command,
        readiness,
    ):
        network_xml = (
            '<net><edge id="eb-origin" type="highway.motorway"/>'
            '<edge id="eb-mainline" type="highway.motorway"/>'
            '<edge id="eb-destination" type="highway.motorway"/>'
            '<edge id="wb-origin" type="highway.motorway"/>'
            '<edge id="wb-mainline" type="highway.motorway"/>'
            '<edge id="wb-destination" type="highway.motorway"/>'
            '<connection from="eb-origin" to="eb-mainline"/>'
            '<connection from="eb-mainline" to="eb-destination"/>'
            '<connection from="wb-origin" to="wb-mainline"/>'
            '<connection from="wb-mainline" to="wb-destination"/>'
            '</net>\n'
        )
        self.config["accepted_shortfalls"]["EB_route_veh_h"] = 0.5
        self._seed_g6_artifacts(network_xml, eb_demand=0.5)
        readiness.side_effect = [
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "PASS",
                }
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "PASS",
                    "G6": "CONDITIONAL_PASS",
                }
            ),
        ]
        run_command.side_effect = self._fake_route_agent(0.5)

        run_route_generation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        summary = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["route_summary"]["path"]
            ).read_text(encoding="utf-8")
        )
        validation = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["route_validation_report"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(summary["EB"]["status"], "CONDITIONAL_PASS")
        self.assertEqual(summary["EB"]["source_agent_status"], "FAIL")
        self.assertEqual(
            validation["directions"]["EB"]["unrouted_od_pair_count"],
            1,
        )
        self.assertEqual(validation["status"], "PASS")

    @patch("workflow_execution.evaluate_full_pipeline_readiness")
    @patch("workflow_adapters.subprocess.run")
    def test_g6_blocks_unrouted_demand_above_configured_limit(
        self,
        run_command,
        readiness,
    ):
        network_xml = (
            '<net><edge id="eb-origin" type="highway.motorway"/>'
            '<edge id="eb-mainline" type="highway.motorway"/>'
            '<edge id="eb-destination" type="highway.motorway"/>'
            '<edge id="wb-origin" type="highway.motorway"/>'
            '<edge id="wb-mainline" type="highway.motorway"/>'
            '<edge id="wb-destination" type="highway.motorway"/>'
            '<connection from="eb-origin" to="eb-mainline"/>'
            '<connection from="eb-mainline" to="eb-destination"/>'
            '<connection from="wb-origin" to="wb-mainline"/>'
            '<connection from="wb-mainline" to="wb-destination"/>'
            '</net>\n'
        )
        self.config["accepted_shortfalls"]["EB_route_veh_h"] = 0.1
        self._seed_g6_artifacts(network_xml, eb_demand=0.5)
        readiness.side_effect = [
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "PASS",
                }
            ),
            _readiness_report(
                **{
                    "G0": "PASS",
                    "G1": "PASS",
                    "G2": "PASS",
                    "G3": "PASS",
                    "G4": "PASS",
                    "G5": "PASS",
                    "G6": "BLOCKED",
                }
            ),
        ]
        run_command.side_effect = self._fake_route_agent(0.5)

        with self.assertRaises(WorkflowGateFailedError):
            run_route_generation_stage(self.execution, self.config_path)

        manifest = json.loads(
            (self.execution.run_root / "artifacts.json").read_text(
                encoding="utf-8"
            )
        )
        route_summary = json.loads(
            (
                self.execution.run_root
                / manifest["artifacts"]["route_summary"]["path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(route_summary["EB"]["status"], "FAIL")

    @patch("workflow_adapters.subprocess.run")
    def test_g6_rejects_shortest_path_configuration(self, run_command):
        self.config["route"] = {"path_method": "shortest_distance"}

        with self.assertRaisesRegex(
            ValueError,
            "directed_breadth_first",
        ):
            run_route_generation_stage(self.execution, self.config_path)

        run_command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
