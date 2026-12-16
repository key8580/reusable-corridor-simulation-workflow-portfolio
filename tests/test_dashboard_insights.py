import json
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dashboard_insights import create_dashboard_insights_router  # noqa: E402


NETWORK_XML = """<?xml version="1.0" encoding="UTF-8"?>
<net version="1.20">
    <location netOffset="-362000.00,-3347000.00" convBoundary="0,0,5000,2000"
        origBoundary="-82.5,30.2,-82.3,30.3"
        projParameter="+proj=utm +zone=17 +ellps=WGS84 +datum=WGS84 +units=m +no_defs"/>
    <edge id="origin_a" from="n1" to="n2" priority="1">
        <lane id="origin_a_0" index="0" speed="30" length="100" shape="371.08,826.65 858.43,773.52"/>
    </edge>
    <edge id="dest_b" from="n2" to="n3" priority="1" shape="1000.0,700.0 1500.0,650.0">
        <lane id="dest_b_0" index="0" speed="30" length="100" shape="1000.0,700.0 1500.0,650.0"/>
    </edge>
    <junction id="n1" type="priority" x="371.08" y="826.65"/>
</net>
"""

SEQUENCE = {
    "type": "FeatureCollection",
    "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::26917"}},
    "features": [
        {
            "type": "Feature",
            "properties": {},
            "geometry": {
                "type": "LineString",
                "coordinates": [[362371.08, 3347826.65], [362858.43, 3347773.52]],
            },
        }
    ],
}


def _config(**overrides):
    config = {
        "inputs": {
            "corridor_sequence": "data/sequence.geojson",
            "corridor_network": "data/network.net.xml",
        },
        "directions": {
            "EB": {
                "enabled": True,
                "origin_edges": ["origin_a"],
                "destination_edges": ["dest_b", "not_in_network"],
            },
            "WB": {"enabled": False, "origin_edges": ["ignored_edge"]},
        },
    }
    config.update(overrides)
    return config


class DashboardInsightsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "data").mkdir()
        (self.root / "data" / "network.net.xml").write_text(NETWORK_XML, encoding="utf-8")
        (self.root / "data" / "sequence.geojson").write_text(json.dumps(SEQUENCE), encoding="utf-8")
        app = FastAPI()
        app.include_router(create_dashboard_insights_router(self.root))
        self.client = TestClient(app)

    def tearDown(self):
        self.temporary.cleanup()

    def test_path_check_reports_each_status(self):
        outside = self.root.parent / "outside.txt"
        response = self.client.post(
            "/api/paths/check",
            json={
                "paths": {
                    "found": "data/network.net.xml",
                    "missing": "data/nope.shp",
                    "folder": "data",
                    "escape": "../outside.txt",
                    "empty": "  ",
                    "absolute_missing": str(outside),
                }
            },
        )
        self.assertEqual(response.status_code, 200)
        results = {key: value["status"] for key, value in response.json()["results"].items()}
        self.assertEqual(
            results,
            {
                "found": "found",
                "missing": "missing",
                "folder": "not_a_file",
                "escape": "outside_project",
                "empty": "empty",
                "absolute_missing": "missing",
            },
        )

    def test_path_check_rejects_oversized_requests(self):
        response = self.client.post(
            "/api/paths/check",
            json={"paths": {f"key{i}": "x" for i in range(65)}},
        )
        self.assertEqual(response.status_code, 422)

    def test_map_preview_draws_sequence_and_flags_missing_edges(self):
        response = self.client.post("/api/map-preview", json={"config": _config()})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        features = payload["features"]["features"]
        kinds = [feature["properties"]["kind"] for feature in features]
        self.assertEqual(kinds.count("corridor_sequence"), 1)
        self.assertEqual(kinds.count("boundary_edge"), 2)
        lon, lat = features[0]["geometry"]["coordinates"][0]
        self.assertAlmostEqual(lon, -82.4306, places=3)
        self.assertAlmostEqual(lat, 30.2543, places=3)
        edge_lon, edge_lat = next(
            feature for feature in features if feature["properties"].get("edge_id") == "origin_a"
        )["geometry"]["coordinates"][0]
        self.assertAlmostEqual(edge_lon, lon, places=3)
        self.assertAlmostEqual(edge_lat, lat, places=3)
        missing = [edge for edge in payload["edges"] if edge["status"] == "missing"]
        self.assertEqual([edge["edge_id"] for edge in missing], ["not_in_network"])
        self.assertTrue(any("not_in_network" in warning for warning in payload["warnings"]))
        self.assertFalse(any(edge["edge_id"] == "ignored_edge" for edge in payload["edges"]))
        self.assertEqual(payload["status"], "PARTIAL")

    def test_map_preview_explains_missing_inputs(self):
        response = self.client.post(
            "/api/map-preview",
            json={"config": _config(inputs={"corridor_sequence": "../escape.geojson"})},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "EMPTY")
        self.assertEqual(payload["features"]["features"], [])
        self.assertTrue(any("leaves the project folder" in warning for warning in payload["warnings"]))
        self.assertTrue(any("network" in warning for warning in payload["warnings"]))

    def test_map_preview_rejects_unprojectable_sequence(self):
        (self.root / "data" / "sequence.geojson").write_text(
            json.dumps({"type": "LineString", "coordinates": [[500000, 3000000], [500100, 3000100]]}),
            encoding="utf-8",
        )
        payload = self.client.post("/api/map-preview", json={"config": _config()}).json()
        self.assertTrue(any("no CRS" in warning for warning in payload["warnings"]))


if __name__ == "__main__":
    unittest.main()
