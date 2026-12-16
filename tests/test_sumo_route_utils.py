import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from sumo_route_utils import combine_direction_routes


class SumoRouteUtilsTests(unittest.TestCase):
    def test_combine_routes_deduplicates_vehicle_types_and_keeps_directions(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            for direction in ("eb", "wb"):
                folder = root / direction
                folder.mkdir()
                (folder / "routes.rou.xml").write_text(
                    f"""<routes>
                      <vType id="passenger" vClass="passenger"/>
                      <route id="{direction}" edges="{direction}_edge"/>
                    </routes>""",
                    encoding="utf-8",
                )
            output = root / "combined.rou.xml"

            count = combine_direction_routes(root, output, ["EB", "WB"])
            combined = ET.parse(output).getroot()

        self.assertEqual(count, 3)
        self.assertEqual(
            [element.attrib["id"] for element in combined.findall("vType")],
            ["passenger"],
        )
        self.assertEqual(
            [element.attrib["id"] for element in combined.findall("route")],
            ["eb", "wb"],
        )


if __name__ == "__main__":
    unittest.main()
