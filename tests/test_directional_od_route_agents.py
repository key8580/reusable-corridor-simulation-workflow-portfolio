import json
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(
    0, str(PROJECT_ROOT / "experiments" / "i4_corridor" / "od_agent_v1")
)
sys.path.insert(
    0, str(PROJECT_ROOT / "experiments" / "i4_corridor" / "route_agent_v1")
)

import od_agent
import route_agent


class FakeEdge:
    def __init__(self, edge_id, edge_type="highway.motorway", length=10.0):
        self.edge_id = edge_id
        self.edge_type = edge_type
        self.length = length
        self.outgoing = []

    def getID(self):
        return self.edge_id

    def getType(self):
        return self.edge_type

    def getLength(self):
        return self.length

    def getOutgoing(self):
        return self.outgoing


class FakeNetwork:
    def __init__(self, edges):
        self.edges = {edge.getID(): edge for edge in edges}

    def getEdge(self, edge_id):
        return self.edges.get(edge_id)

    def getEdges(self):
        return list(self.edges.values())


class DirectionalAgentTests(unittest.TestCase):
    def test_load_zones_defaults_missing_along_corridor_position(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            mapping = Path(temporary_directory) / "mapping.csv"
            pd.DataFrame(
                [
                    {
                        "direction": "EB",
                        "ramp_role": "on",
                        "roadway_id": "west-gore",
                        "sumo_edge_ids": "27090004",
                        "demand_veh_per_hour": 218.2815,
                    }
                ]
            ).to_csv(mapping, index=False)

            zones = od_agent._load_zones(
                mapping,
                {"27090004"},
                None,
            )

        self.assertEqual(zones.iloc[0]["along_corridor_m"], 0.0)
        self.assertEqual(zones.iloc[0]["demand_veh_h"], 218.2815)

    def test_downstream_allocation_requires_corridor_positions(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            mapping = Path(temporary_directory) / "mapping.csv"
            pd.DataFrame(
                [
                    {
                        "direction": "EB",
                        "ramp_role": "on",
                        "roadway_id": "on-ramp",
                        "sumo_edge_ids": "on-edge",
                        "demand_veh_h": 10.0,
                    }
                ]
            ).to_csv(mapping, index=False)

            with self.assertRaisesRegex(
                ValueError,
                "requires along_corridor_m for downstream allocation",
            ):
                od_agent._load_zones(
                    mapping,
                    {"on-edge"},
                    require_positions=True,
                )

    def test_load_zones_fills_blank_corridor_positions_from_attachments(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            mapping = Path(temporary_directory) / "mapping.csv"
            attachments = Path(temporary_directory) / "attachments.csv"
            pd.DataFrame(
                [
                    {
                        "direction": "NB",
                        "ramp_role": "on",
                        "gis_fid": "101",
                        "roadway_id": "ramp-1",
                        "along_corridor_m": 10.0,
                        "sumo_edge_id": "on-edge-1",
                        "demand_veh_h": 100.0,
                    },
                    {
                        "direction": "NB",
                        "ramp_role": "off",
                        "gis_fid": "102",
                        "roadway_id": "ramp-2",
                        "along_corridor_m": None,
                        "sumo_edge_id": "off-edge-1",
                        "demand_veh_h": 50.0,
                    },
                ]
            ).to_csv(mapping, index=False)
            pd.DataFrame(
                [
                    {
                        "direction": "NB",
                        "gis_fid": "101",
                        "sequence_position_m": 15.0,
                        "mainline_attachment_edge_id": "main-edge-1",
                    },
                    {
                        "direction": "NB",
                        "gis_fid": "102",
                        "sequence_position_m": 25.0,
                        "mainline_attachment_edge_id": "main-edge-2",
                    },
                ]
            ).to_csv(attachments, index=False)

            zones = od_agent._load_zones(
                mapping,
                {"on-edge-1", "off-edge-1", "main-edge-1", "main-edge-2"},
                attachments,
                require_positions=True,
            )

        self.assertEqual(zones["along_corridor_m"].tolist(), [10.0, 25.0])

    def test_boundary_demand_loader_accepts_csv_input(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "boundary_demand.csv"
            path.write_text(
                "direction,sumo_edge_id,demand_veh_per_hour\n"
                "NB,nb-origin,12.5\n",
                encoding="utf-8",
            )

            demands = od_agent._read_boundary_demands(path)

        self.assertEqual(demands, {"nb-origin": 12.5})

    def test_i4_event_sweep_still_allocates_off_ramp_before_terminal_demand(self):
        mapped = pd.DataFrame(
            [
                {
                    "direction": "EB",
                    "ramp_role": "ON_RAMP",
                    "roadway_id": "on-road",
                    "sumo_edge_id": "eb-on",
                    "along_corridor_m": 5.0,
                    "demand_veh_h": 5.0,
                },
                {
                    "direction": "EB",
                    "ramp_role": "OFF_RAMP",
                    "roadway_id": "off-road",
                    "sumo_edge_id": "eb-off",
                    "along_corridor_m": 10.0,
                    "demand_veh_h": 4.0,
                },
            ]
        )

        with tempfile.TemporaryDirectory() as temporary_directory:
            summary = od_agent._build_direction(
                "EB",
                mapped,
                {"eb-origin", "eb-destination", "eb-on", "eb-off"},
                {"eb-origin": 10.0, "eb-destination": 11.0},
                Path(temporary_directory),
                boundary_groups={
                    "origin": ["eb-origin"],
                    "destination": ["eb-destination"],
                },
                corridor_order="ascending",
            )
            pairs = pd.read_csv(
                Path(temporary_directory) / "eb" / "od_pairs.csv"
            )

        off_ramp_flow = pairs.loc[
            pairs["destination_sumo_edge"] == "eb-off", "od_demand_veh_h"
        ].sum()
        terminal_flow = pairs.loc[
            pairs["destination_sumo_edge"] == "eb-destination",
            "od_demand_veh_h",
        ].sum()
        self.assertEqual(summary["allocation_method"], "event_sweep")
        self.assertAlmostEqual(off_ramp_flow, 4.0)
        self.assertAlmostEqual(terminal_flow, 11.0)
        self.assertAlmostEqual(summary["unallocated_origin_demand_veh_h"], 0.0)

    def test_nb_od_supports_descending_station_and_single_destination_boundary(self):
        mapped = pd.DataFrame(
            [
                {
                    "direction": "NB",
                    "ramp_role": "ON_RAMP",
                    "roadway_id": "on-road",
                    "sumo_edge_id": "nb-on",
                    "along_corridor_m": 20.0,
                    "demand_veh_h": 10.0,
                },
                {
                    "direction": "NB",
                    "ramp_role": "OFF_RAMP",
                    "roadway_id": "off-road",
                    "sumo_edge_id": "nb-off",
                    "along_corridor_m": 80.0,
                    "demand_veh_h": 3.0,
                },
            ]
        )
        boundary_groups = {
            "origin": ["nb-origin"],
            "destination": ["nb-destination"],
        }

        with tempfile.TemporaryDirectory() as temporary_directory:
            summary = od_agent._build_direction(
                "NB",
                mapped,
                {"nb-origin", "nb-destination", "nb-on", "nb-off"},
                {"nb-origin": 5.0, "nb-destination": 20.0},
                Path(temporary_directory),
                boundary_groups=boundary_groups,
                corridor_order="descending",
                allocation_method="capped_proportional_downstream",
                source_demand_field="demand_veh_h",
            )
            pairs = pd.read_csv(
                Path(temporary_directory) / "nb" / "od_pairs.csv"
            )

        self.assertEqual(summary["status"], "PASS")
        self.assertEqual(summary["allocation_method"], "capped_proportional_downstream")
        self.assertAlmostEqual(summary["unallocated_origin_demand_veh_h"], 0.0)
        self.assertAlmostEqual(summary["unserved_destination_demand_veh_h"], 8.0)
        self.assertAlmostEqual(pairs["od_demand_veh_h"].sum(), 15.0)
        self.assertTrue((pairs["destination_sumo_edge"] != "nb-origin").all())

    def test_route_agent_loads_arbitrary_directions_and_uses_configured_boundaries(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            mapping = root / "mapping.csv"
            mapping.write_text(
                "direction,ramp_role,sumo_edge_id\n"
                "NB,on,nb-ramp\n"
                "SB,off,sb-ramp\n",
                encoding="utf-8",
            )
            access_edges = route_agent._read_access_edges(mapping)

            nb_origin = FakeEdge("nb-origin")
            nb_mainline = FakeEdge("nb-mainline")
            nb_destination = FakeEdge("nb-destination")
            nb_origin.outgoing = [nb_mainline]
            nb_mainline.outgoing = [nb_destination]
            network = FakeNetwork(
                [nb_origin, nb_mainline, nb_destination]
            )
            pairs = pd.DataFrame(
                [
                    {
                        "od_id": "nb-od-1",
                        "direction": "NB",
                        "origin_sumo_edge": "nb-origin",
                        "destination_sumo_edge": "nb-destination",
                        "od_demand_veh_h": 12.0,
                    }
                ]
            )
            groups = {
                "NB": {
                    "origins": {"nb-origin"},
                    "destinations": {"nb-destination"},
                },
                "SB": {
                    "origins": {"sb-origin"},
                    "destinations": {"sb-destination"},
                },
            }
            summary = route_agent.build_direction(
                "NB",
                pairs,
                network,
                root / "routes",
                {"nb-mainline"},
                access_edges["NB"],
                0.1,
                groups["NB"],
                groups,
            )

            report = pd.read_csv(
                root / "routes" / "nb" / "route_validation_report.csv"
            )

        self.assertEqual(access_edges, {"NB": {"nb-ramp"}, "SB": {"sb-ramp"}})
        self.assertEqual(summary["status"], "PASS")
        self.assertEqual(
            summary["blocked_opposite_boundary_edges"],
            ["sb-destination", "sb-origin"],
        )
        self.assertEqual(report.loc[0, "route_status"], "PASS")
        self.assertEqual(report.loc[0, "route_edges"], "nb-origin nb-mainline nb-destination")

    def test_route_agent_reconstructs_mapped_multiedge_ramp_paths(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            mapping = root / "ramps.csv"
            mapping.write_text(
                "direction,ramp_role,gis_fid,sumo_edge_ids\n"
                "NB,on,1,nb-on;nb-on-link\n"
                "NB,off,2,nb-off-link;nb-off\n",
                encoding="utf-8",
            )
            attachments = root / "attachments.csv"
            attachments.write_text(
                "direction,gis_fid,mainline_attachment_edge_id\n"
                "NB,1,nb-on-attachment\n"
                "NB,2,nb-off-attachment\n",
                encoding="utf-8",
            )
            nb_on = FakeEdge("nb-on", "highway.motorway_link")
            nb_on_link = FakeEdge("nb-on-link", "highway.motorway_link")
            nb_on_attachment = FakeEdge("nb-on-attachment")
            nb_off_attachment = FakeEdge("nb-off-attachment")
            nb_off_link = FakeEdge("nb-off-link", "highway.motorway_link")
            nb_off = FakeEdge("nb-off", "highway.motorway_link")
            nb_on.outgoing = [nb_on_link]
            nb_on_link.outgoing = [nb_on_attachment]
            nb_off_attachment.outgoing = [nb_off_link]
            nb_off_link.outgoing = [nb_off]
            network = FakeNetwork(
                [
                    nb_on,
                    nb_on_link,
                    nb_on_attachment,
                    nb_off_attachment,
                    nb_off_link,
                    nb_off,
                ]
            )

            records = route_agent._read_ramp_records(mapping, attachments)
            ramp_paths = route_agent._build_ramp_paths(network, records)

        self.assertEqual(
            ramp_paths["NB"]["origins"]["nb-on"],
            ["nb-on", "nb-on-link", "nb-on-attachment"],
        )
        self.assertEqual(
            ramp_paths["NB"]["destinations"]["nb-off"],
            ["nb-off-attachment", "nb-off-link", "nb-off"],
        )

    def test_route_agent_uses_direction_specific_mainline_allowlist(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            eb_origin = FakeEdge("eb-origin")
            eb_mainline = FakeEdge("eb-mainline")
            eb_destination = FakeEdge("eb-destination")
            wb_mainline = FakeEdge("wb-mainline")
            eb_origin.outgoing = [wb_mainline, eb_mainline]
            wb_mainline.outgoing = [eb_destination]
            eb_mainline.outgoing = [eb_destination]
            network = FakeNetwork(
                [eb_origin, eb_mainline, eb_destination, wb_mainline]
            )
            constraints_path = root / "directional_route_constraints.json"
            constraints_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "artifact_id": "constraints-id",
                        "corridor_id": "test-corridor",
                        "network_artifact_id": "network-id",
                        "ramp_mapping_artifact_id": "mapping-id",
                        "corridor_sequence_artifact_id": "sequence-id",
                        "enabled_directions": ["EB", "WB"],
                        "directions": {
                            "EB": {
                                "allowed_edges": [
                                    "eb-origin",
                                    "eb-mainline",
                                    "eb-destination",
                                ],
                                "mainline_edges": ["eb-mainline"],
                            },
                            "WB": {
                                "allowed_edges": [
                                    "wb-mainline",
                                    "eb-destination",
                                ],
                                "mainline_edges": ["wb-mainline"],
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            artifact_id, directional_constraints = (
                route_agent._read_directional_route_constraints(
                    constraints_path,
                    network,
                    ["EB", "WB"],
                    "test-corridor",
                )
            )
            groups = {
                "EB": {
                    "origins": {"eb-origin"},
                    "destinations": {"eb-destination"},
                },
                "WB": {
                    "origins": {"wb-origin"},
                    "destinations": {"wb-destination"},
                },
            }
            summary = route_agent.build_direction(
                "EB",
                pd.DataFrame(
                    [
                        {
                            "od_id": "eb-pair",
                            "direction": "EB",
                            "origin_sumo_edge": "eb-origin",
                            "destination_sumo_edge": "eb-destination",
                            "od_demand_veh_h": 12.0,
                        }
                    ]
                ),
                network,
                root / "routes",
                {"eb-mainline", "wb-mainline"},
                set(),
                0.1,
                groups["EB"],
                groups,
                all_boundary_edges={
                    "eb-origin",
                    "eb-destination",
                    "wb-origin",
                    "wb-destination",
                },
                allowed_edges=directional_constraints["EB"]["allowed_edges"],
                path_method="directed_breadth_first",
                directional_mainline_edges=directional_constraints["EB"][
                    "mainline_edges"
                ],
            )
            route_report = pd.read_csv(
                root / "routes" / "eb" / "route_validation_report.csv"
            )

        self.assertEqual(artifact_id, "constraints-id")
        self.assertEqual(summary["status"], "PASS")
        self.assertEqual(
            route_report.loc[0, "route_edges"],
            "eb-origin eb-mainline eb-destination",
        )


if __name__ == "__main__":
    unittest.main()
