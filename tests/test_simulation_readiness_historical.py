import sys
import unittest
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from simulation_readiness import evaluate_full_pipeline_readiness


HISTORICAL_RUNS = (
    ("configs/corridor.yaml", "20261127_v45_fresh_regression"),
    ("configs/corridor.yaml", "20261127_handoff_integrity_1833"),
    ("configs/i75_corridor.yaml", "i75_nb_mapped_20261127_1648"),
    ("configs/i75_corridor.yaml", "20261127_i75_od_route_portability"),
)
HISTORICAL_MANIFEST_PATHS = (
    "runs/20261127_v45_fresh_regression/artifacts.json",
    "runs/20261127_handoff_integrity_1833/artifacts.json",
    (
        "runs/20261127_i75_nb_mapped_1648/records/"
        "i75_nb_mapped_20261127_1648/artifacts.json"
    ),
    "runs/20261127_i75_od_route_portability/artifacts.json",
)
HISTORICAL_FILES_PRESENT = all(
    (PROJECT_ROOT / config_path).is_file()
    and (PROJECT_ROOT / "runs" / "runs.db").is_file()
    for config_path, _ in HISTORICAL_RUNS
) and all(
    (PROJECT_ROOT / manifest_path).is_file()
    for manifest_path in HISTORICAL_MANIFEST_PATHS
)


@unittest.skipUnless(
    HISTORICAL_FILES_PRESENT,
    "Historical corridor configurations and registry are not available.",
)
class HistoricalReadinessTests(unittest.TestCase):
    def test_legacy_historical_runs_are_incomplete_not_ready(self):
        for config_path, run_id in HISTORICAL_RUNS:
            with self.subTest(run_id=run_id):
                config = yaml.safe_load(
                    (PROJECT_ROOT / config_path).read_text(encoding="utf-8")
                )
                report = evaluate_full_pipeline_readiness(
                    config,
                    project_root=PROJECT_ROOT,
                    target="workflow_complete",
                    run_id=run_id,
                )

                self.assertEqual(report["status"], "INCOMPLETE")
                self.assertEqual(report["gates"][0]["status"], "NOT_RUN")
                self.assertTrue(
                    any(
                        "Legacy artifact manifests" in item
                        for item in report["gates"][0]["missing_evidence"]
                    )
                )


if __name__ == "__main__":
    unittest.main()
