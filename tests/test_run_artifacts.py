import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from run_artifacts import load_run_artifacts, register_run_artifacts


class RunArtifactTests(unittest.TestCase):
    def test_artifacts_are_registered_and_resolved_within_the_run(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            report = root / "runs" / "run-1" / "production.json"
            report.parent.mkdir(parents=True)
            report.write_text("{}", encoding="utf-8")

            manifest_path = register_run_artifacts(
                root,
                "runs",
                "run-1",
                "Simulation Agent",
                {"production_simulation_report": report},
            )
            artifacts = load_run_artifacts(
                root,
                "runs",
                "run-1",
                required=("production_simulation_report",),
            )

            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        self.assertEqual(
            artifacts["production_simulation_report"],
            report.resolve(),
        )
        self.assertEqual(
            manifest["artifacts"]["production_simulation_report"]["producer"],
            "Simulation Agent",
        )

    def test_missing_required_artifact_fails_instead_of_falling_back(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            report = root / "runs" / "run-1" / "report.json"
            report.parent.mkdir(parents=True)
            report.write_text("{}", encoding="utf-8")
            register_run_artifacts(
                root,
                "runs",
                "run-1",
                "Simulation Agent",
                {"production_simulation_report": report},
            )

            with self.assertRaisesRegex(
                FileNotFoundError,
                "Run artifact manifest not found",
            ):
                load_run_artifacts(
                    root,
                    "runs",
                    "run-2",
                    required=("production_simulation_report",),
                )

    def test_missing_registered_input_is_reported_explicitly(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            report = root / "runs" / "run-1" / "report.json"
            report.parent.mkdir(parents=True)
            report.write_text("{}", encoding="utf-8")
            register_run_artifacts(
                root,
                "runs",
                "run-1",
                "Simulation Agent",
                {"production_simulation_report": report},
            )

            with self.assertRaisesRegex(
                ValueError,
                "missing required artifacts: validation_report",
            ):
                load_run_artifacts(
                    root,
                    "runs",
                    "run-1",
                    required=("validation_report",),
                )

    def test_registration_rejects_artifacts_from_another_run(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            report = root / "runs" / "old-run" / "production.json"
            report.parent.mkdir(parents=True)
            report.write_text("{}", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "outside run directory"):
                register_run_artifacts(
                    root,
                    "runs",
                    "new-run",
                    "Simulation Agent",
                    {"production_simulation_report": report},
                )

    def test_run_scoped_manifest_rejects_paths_into_another_run(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            report = root / "runs" / "run-1" / "production.json"
            report.parent.mkdir(parents=True)
            report.write_text("{}", encoding="utf-8")
            manifest_path = register_run_artifacts(
                root,
                "runs",
                "run-1",
                "Simulation Agent",
                {"production_simulation_report": report},
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["artifacts"]["production_simulation_report"]["path"] = (
                "runs/old-run/production.json"
            )
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            old_report = root / "runs" / "old-run" / "production.json"
            old_report.parent.mkdir(parents=True)
            old_report.write_text("{}", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "outside run directory"):
                load_run_artifacts(
                    root,
                    "runs",
                    "run-1",
                    required=("production_simulation_report",),
                )

    def test_legacy_manifest_cannot_resolve_artifacts_outside_its_run(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            report = root / "runs" / "run-1" / "production.json"
            report.parent.mkdir(parents=True)
            report.write_text("{}", encoding="utf-8")
            manifest_path = register_run_artifacts(
                root,
                "runs",
                "run-1",
                "Simulation Agent",
                {"production_simulation_report": report},
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            entry = manifest["artifacts"]["production_simulation_report"]
            entry.pop("run_id")
            entry.pop("scope")
            entry["path"] = "runs/old-run/production.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            old_report = root / "runs" / "old-run" / "production.json"
            old_report.parent.mkdir(parents=True)
            old_report.write_text("{}", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "outside run directory"):
                load_run_artifacts(
                    root,
                    "runs",
                    "run-1",
                    required=("production_simulation_report",),
                )

    def test_scoped_artifact_metadata_must_match_manifest_run_id(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            report = root / "runs" / "run-1" / "production.json"
            report.parent.mkdir(parents=True)
            report.write_text("{}", encoding="utf-8")
            manifest_path = register_run_artifacts(
                root,
                "runs",
                "run-1",
                "Simulation Agent",
                {"production_simulation_report": report},
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["artifacts"]["production_simulation_report"]["run_id"] = (
                "old-run"
            )
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "invalid run scope"):
                load_run_artifacts(
                    root,
                    "runs",
                    "run-1",
                    required=("production_simulation_report",),
                )


if __name__ == "__main__":
    unittest.main()
