import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from corridor_config import (
    UnsupportedCorridorSchemaError,
    assess_corridor_readiness,
    load_corridor_config,
    load_corridor_config_document,
    normalize_corridor_config,
    resolve_sumo_executable,
)


def valid_legacy_config():
    return {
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
        "inputs": {"source_network": "inputs/source.net.xml"},
        "simulation": {
            "smoke_duration": 600,
            "production_duration": 3600,
            "step_length": 1,
            "truck_share": 0.1,
        },
        "outputs": {"runs": "runs"},
        "extensions": {"profile": {"policy": "corridor-specific"}},
    }


class CorridorConfigNormalizationTests(unittest.TestCase):
    def test_legacy_config_is_normalized_without_mutating_source(self):
        source = valid_legacy_config()
        original = copy.deepcopy(source)

        normalized = normalize_corridor_config(source)

        self.assertTrue(normalized.legacy_unversioned)
        self.assertIsNone(normalized.source_schema_version)
        self.assertEqual(normalized.config["schema_version"], 1)
        self.assertEqual(
            normalized.config["extensions"],
            {"profile": {"policy": "corridor-specific"}},
        )
        self.assertEqual(source, original)
        self.assertNotIn("schema_version", source)

    def test_explicit_v1_is_supported_but_future_or_invalid_versions_are_rejected(self):
        explicit_v1 = valid_legacy_config()
        explicit_v1["schema_version"] = 1
        self.assertFalse(normalize_corridor_config(explicit_v1).legacy_unversioned)

        for version in (2, 0, True, "1"):
            with self.subTest(version=version):
                config = valid_legacy_config()
                config["schema_version"] = version
                with self.assertRaises(UnsupportedCorridorSchemaError):
                    normalize_corridor_config(config)

    def test_existing_i4_and_i75_configs_load_as_legacy_v1_in_memory(self):
        config_directory = PROJECT_ROOT / "configs"
        for config_name in ("corridor.yaml", "i75_corridor.yaml"):
            with self.subTest(config_name=config_name):
                config_path = config_directory / config_name
                source_text = config_path.read_text(encoding="utf-8")
                document = load_corridor_config_document(
                    config_path
                )
                self.assertTrue(document.legacy_unversioned)
                self.assertEqual(document.config["schema_version"], 1)
                self.assertEqual(config_path.read_text(encoding="utf-8"), source_text)
                self.assertEqual(
                    load_corridor_config(config_path)["schema_version"],
                    1,
                )

    def test_corridor_template_loads_as_explicit_v1(self):
        template_path = PROJECT_ROOT / "configs" / "corridor.template.yaml"

        document = load_corridor_config_document(template_path)

        self.assertFalse(document.legacy_unversioned)
        self.assertEqual(document.source_schema_version, 1)
        self.assertEqual(document.config["schema_version"], 1)

class CorridorReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temporary_directory.name)
        self.network_path = self.project_root / "inputs" / "source.net.xml"
        self.network_path.parent.mkdir(parents=True)
        self.network_path.write_text("<net/>", encoding="utf-8")

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_ready_report_checks_workflow_required_files(self):
        source = valid_legacy_config()
        document = normalize_corridor_config(source)

        report = assess_corridor_readiness(
            document,
            project_root=self.project_root,
            required_path_inputs=("source_network",),
        )

        self.assertEqual(report["status"], "READY")
        self.assertTrue(report["ready"])
        self.assertEqual(report["corridor_id"], "test-corridor")
        self.assertTrue(report["legacy_unversioned"])
        self.assertIsNone(report["source_schema_version"])
        self.assertEqual(report["blockers"], [])
        self.assertEqual(
            [warning["code"] for warning in report["warnings"]],
            ["legacy_unversioned_config"],
        )
        self.assertNotIn("schema_version", source)

    def test_missing_required_input_blocks_readiness(self):
        config = valid_legacy_config()
        config["inputs"].pop("source_network")

        report = assess_corridor_readiness(
            config,
            project_root=self.project_root,
            required_path_inputs=("source_network",),
        )

        self.assertEqual(report["status"], "BLOCKED")
        self.assertFalse(report["ready"])
        self.assertEqual(
            report["blockers"][0]["code"],
            "required_input_missing",
        )

    def test_validation_collects_multiple_blockers(self):
        config = valid_legacy_config()
        config["directions"]["NB"]["origin_boundary"] = "east"
        config["simulation"]["truck_share"] = 1.5

        report = assess_corridor_readiness(
            config,
            project_root=self.project_root,
            required_path_inputs=(),
        )

        self.assertEqual(report["status"], "BLOCKED")
        self.assertGreaterEqual(len(report["blockers"]), 2)
        self.assertIn(
            "inactive_direction_boundary",
            {blocker["code"] for blocker in report["blockers"]},
        )
        self.assertIn(
            "invalid_truck_share",
            {blocker["code"] for blocker in report["blockers"]},
        )

    def test_agent_script_overrides_must_be_known_project_relative_paths(self):
        config = valid_legacy_config()
        config["agents"] = {
            "od_generation": "../outside/od_agent.py",
            "unknown_agent": "agents/agent.py",
        }

        report = assess_corridor_readiness(
            config,
            project_root=self.project_root,
            required_path_inputs=(),
        )

        blocker_codes = {item["code"] for item in report["blockers"]}
        self.assertIn("invalid_agent_script", blocker_codes)
        self.assertIn("unknown_agent_script", blocker_codes)

    def test_readiness_blocks_unavailable_configured_agent_script(self):
        config = valid_legacy_config()
        config["agents"] = {"od_generation": "agents/od_agent.py"}

        report = assess_corridor_readiness(
            config,
            project_root=self.project_root,
            required_path_inputs=(),
        )

        self.assertIn(
            "configured_agent_unavailable",
            {item["code"] for item in report["blockers"]},
        )

    def test_readiness_is_incomplete_when_workflow_requirements_are_unknown(self):
        report = assess_corridor_readiness(
            valid_legacy_config(),
            project_root=self.project_root,
        )

        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertFalse(report["ready"])
        self.assertIn(
            "input_requirements_not_supplied",
            {warning["code"] for warning in report["warnings"]},
        )

    def test_future_config_version_is_reported_as_blocker(self):
        config = valid_legacy_config()
        config["schema_version"] = 2

        report = assess_corridor_readiness(
            config,
            project_root=self.project_root,
            required_path_inputs=(),
        )

        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(
            report["blockers"][0]["code"],
            "unsupported_schema_version",
        )

    def test_relative_required_input_cannot_escape_project_root(self):
        outside = self.project_root.parent / "outside-network.xml"
        outside.write_text("<net/>", encoding="utf-8")
        config = valid_legacy_config()
        config["inputs"]["source_network"] = "../outside-network.xml"

        report = assess_corridor_readiness(
            config,
            project_root=self.project_root,
            required_path_inputs=("source_network",),
        )

        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn(
            "required_input_outside_project",
            {blocker["code"] for blocker in report["blockers"]},
        )

    def test_sumo_command_resolves_from_path(self):
        executable = self.project_root / "sumo.exe"
        executable.write_text("test executable", encoding="utf-8")

        with patch("corridor_config.shutil.which", return_value=str(executable)):
            resolved = resolve_sumo_executable("sumo", self.project_root)

        self.assertEqual(resolved, executable.resolve())

    def test_sumo_project_relative_path_resolves_from_project_root(self):
        executable = self.project_root / "tools" / "sumo.exe"
        executable.parent.mkdir()
        executable.write_text("test executable", encoding="utf-8")

        resolved = resolve_sumo_executable("tools/sumo.exe", self.project_root)

        self.assertEqual(resolved, executable.resolve())

    def test_missing_sumo_command_blocks_readiness(self):
        config = valid_legacy_config()
        config["simulation"]["sumo_executable"] = "missing-sumo-command"

        with patch("corridor_config.shutil.which", return_value=None):
            report = assess_corridor_readiness(
                config,
                project_root=self.project_root,
                required_path_inputs=("source_network",),
            )

        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn(
            "sumo_executable_unavailable",
            {item["code"] for item in report["blockers"]},
        )


if __name__ == "__main__":
    unittest.main()
