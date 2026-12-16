import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from contract_normalization import (
    ArtifactChecksumError,
    ArtifactPathError,
    ContractNormalizationError,
    normalize_artifact_manifest,
    verify_normalized_artifact,
)


class ArtifactContractNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temporary_directory.name)
        self.runs_root = self.project_root / "runs"
        self.run_root = self.runs_root / "20261127_physical_run"
        self.run_root.mkdir(parents=True)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_legacy_manifest_maps_logical_id_to_indexed_physical_run_root(self):
        artifact_path = self.run_root / "outputs" / "report.json"
        artifact_path.parent.mkdir()
        artifact_path.write_text("{}", encoding="utf-8")
        manifest = {
            "schema_version": 1,
            "run_id": "logical-run-id",
            "artifacts": {
                "report": {
                    "path": "runs/20261127_physical_run/outputs/report.json",
                    "producer": "Validation Agent",
                }
            },
        }

        normalized = normalize_artifact_manifest(
            manifest,
            expected_run_id="logical-run-id",
            project_root=self.project_root,
            runs_root=self.runs_root,
            indexed_run_root=self.run_root,
            indexed_corridor_id="i75",
        )

        self.assertEqual(normalized.run_id, "logical-run-id")
        self.assertEqual(normalized.run_root, self.run_root.resolve())
        self.assertEqual(normalized.corridor_id, "i75")
        self.assertIsNone(normalized.workflow_id)
        self.assertIsNone(normalized.execution_id)
        self.assertTrue(normalized.artifacts["report"].scope_inferred)
        self.assertEqual(
            verify_normalized_artifact(normalized, normalized.artifacts["report"]),
            artifact_path.resolve(),
        )

    def test_legacy_scope_is_inferred_only_after_containment_validation(self):
        outside = self.project_root / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        manifest = {
            "schema_version": 1,
            "run_id": "logical-run-id",
            "artifacts": {"report": {"path": "outside.json"}},
        }

        with self.assertRaisesRegex(ArtifactPathError, "outside run directory"):
            normalize_artifact_manifest(
                manifest,
                expected_run_id="logical-run-id",
                project_root=self.project_root,
                runs_root=self.runs_root,
                indexed_run_root=self.run_root,
            )

    def test_unsupported_future_schema_is_rejected(self):
        with self.assertRaisesRegex(
            ContractNormalizationError,
            "Unsupported.*schema_version",
        ):
            normalize_artifact_manifest(
                {
                    "schema_version": 3,
                    "run_id": "logical-run-id",
                    "artifacts": {},
                },
                expected_run_id="logical-run-id",
                project_root=self.project_root,
                runs_root=self.runs_root,
                indexed_run_root=self.run_root,
            )

    def test_v2_artifact_path_and_checksum_are_verified(self):
        artifact_path = self.run_root / "report.json"
        artifact_bytes = b'{"status":"PASS"}'
        artifact_path.write_bytes(artifact_bytes)
        manifest = {
            "schema_version": 2,
            "workflow_id": "freeway-workflow",
            "execution_id": "execution-1",
            "run_id": "logical-run-id",
            "corridor_id": "i75",
            "run_root": "runs/20261127_physical_run",
            "artifacts": {
                "report": {
                    "artifact_id": "artifact-1",
                    "path": "report.json",
                    "producer": "Validation Agent",
                    "media_type": "application/json",
                    "sha256": hashlib.sha256(artifact_bytes).hexdigest(),
                    "scope": "run",
                    "inputs": ["upstream-artifact-1"],
                }
            },
        }

        normalized = normalize_artifact_manifest(
            manifest,
            expected_run_id="logical-run-id",
            project_root=self.project_root,
            runs_root=self.runs_root,
            indexed_run_root=self.run_root,
            indexed_corridor_id="i75",
        )
        self.assertEqual(normalized.source_schema_version, 2)
        self.assertEqual(
            normalized.artifacts["report"].inputs,
            ("upstream-artifact-1",),
        )
        self.assertEqual(
            verify_normalized_artifact(normalized, normalized.artifacts["report"]),
            artifact_path.resolve(),
        )

        artifact_path.write_bytes(b'{"status":"FAIL"}')
        with self.assertRaisesRegex(ArtifactChecksumError, "checksum"):
            verify_normalized_artifact(normalized, normalized.artifacts["report"])

    def test_v2_input_artifact_ids_must_be_non_empty_strings(self):
        artifact_bytes = b"{}"
        with self.assertRaisesRegex(
            ContractNormalizationError,
            "invalid v2 input artifact IDs",
        ):
            normalize_artifact_manifest(
                {
                    "schema_version": 2,
                    "workflow_id": "freeway-workflow",
                    "execution_id": "execution-1",
                    "run_id": "logical-run-id",
                    "corridor_id": "i75",
                    "run_root": "runs/20261127_physical_run",
                    "artifacts": {
                        "report": {
                            "artifact_id": "artifact-1",
                            "path": "report.json",
                            "producer": "Validation Agent",
                            "media_type": "application/json",
                            "sha256": hashlib.sha256(artifact_bytes).hexdigest(),
                            "scope": "run",
                            "inputs": ["upstream-artifact-1", 42],
                        }
                    },
                },
                expected_run_id="logical-run-id",
                project_root=self.project_root,
                runs_root=self.runs_root,
                indexed_run_root=self.run_root,
            )

    def test_v2_declared_run_root_must_match_indexed_directory(self):
        with self.assertRaisesRegex(ArtifactPathError, "does not match"):
            normalize_artifact_manifest(
                {
                    "schema_version": 2,
                    "workflow_id": "freeway-workflow",
                    "execution_id": "execution-1",
                    "run_id": "logical-run-id",
                    "corridor_id": "i75",
                    "run_root": "runs/other-run",
                    "artifacts": {},
                },
                expected_run_id="logical-run-id",
                project_root=self.project_root,
                runs_root=self.runs_root,
                indexed_run_root=self.run_root,
                indexed_corridor_id="i75",
            )


if __name__ == "__main__":
    unittest.main()
