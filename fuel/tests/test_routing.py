import io
import json
import ssl
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from fuel.geo import RouteProjector, route_station_access, waypoint_snap_offsets
from fuel.routing import (
    METERS_PER_MILE,
    GeoapifyAdapter,
    OpenRouteServiceAdapter,
    ProviderFailure,
    Route,
    _ors_road_class,
    _routing_tls_context,
)

START = (-95.00, 39.00)
STOP = (-94.98, 39.00)
FINISH = (-94.96, 39.00)


def geoapify_response():
    return {
        "features": [
            {
                "geometry": {
                    "type": "MultiLineString",
                    "coordinates": [[START, STOP], [STOP, FINISH]],
                },
                "properties": {
                    "distance": 7 * METERS_PER_MILE,
                    "country_code": ["us"],
                    "legs": [
                        {
                            "distance": 3 * METERS_PER_MILE,
                            "steps": [
                                {
                                    "from_index": 0,
                                    "to_index": 1,
                                    "distance": 3 * METERS_PER_MILE,
                                    "road_class": "service_other",
                                },
                                {"from_index": 1, "to_index": 1, "distance": 0},
                            ],
                        },
                        {
                            "distance": 4 * METERS_PER_MILE,
                            "steps": [
                                {
                                    "from_index": 0,
                                    "to_index": 1,
                                    "distance": 4 * METERS_PER_MILE,
                                    "road_class": "secondary",
                                }
                            ],
                        },
                    ],
                },
            }
        ]
    }


class RoutingTests(TestCase):
    def test_routing_tls_requires_a_trusted_certificate_and_hostname(self):
        context = _routing_tls_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    @patch("fuel.routing.SYSTEM_CA_BUNDLE")
    @patch("fuel.routing.ssl.get_default_verify_paths")
    @patch("fuel.routing.ssl.create_default_context")
    def test_routing_tls_loads_system_bundle_if_python_bundle_is_missing(
        self, create_context, default_paths, ca_bundle
    ):
        default_paths.return_value.cafile = None
        ca_bundle.is_file.return_value = True
        context = _routing_tls_context()

        create_context.assert_called_once_with()
        context.load_verify_locations.assert_called_once_with(cafile=ca_bundle)

    @patch("fuel.routing.urlopen")
    def test_geoapify_parses_legs_and_sends_waypoints_in_provider_order(self, network):
        network.return_value = io.BytesIO(json.dumps(geoapify_response()).encode())
        router = GeoapifyAdapter("test-key")

        route = router.route([START, STOP, FINISH])

        request = network.call_args.args[0]
        query = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(
            query["waypoints"], ["39.0000000,-95.0000000|39.0000000,-94.9800000|39.0000000,-94.9600000"]
        )
        self.assertEqual(query["intermediate_waypoint_mode"], ["through_stop"])
        self.assertIn("route_details", query["details"][0])
        self.assertEqual(route.leg_miles, [3, 4])
        self.assertEqual(route.distance_miles, 7)
        self.assertEqual(route.country_codes, ("us",))
        self.assertEqual(router.calls, 1)
        self.assertEqual(route_station_access(route, [STOP]), [True])

    @patch("fuel.routing.urlopen")
    def test_ors_uses_global_shape_indices_for_legs_and_road_classes(self, network):
        payload = {
            "features": [
                {
                    "geometry": {"type": "LineString", "coordinates": [START, STOP, FINISH]},
                    "properties": {
                        "summary": {"distance": 5000},
                        "way_points": [0, 1, 2],
                        "segments": [
                            {"distance": 2000, "steps": [{"distance": 2000, "way_points": [0, 1]}]},
                            {"distance": 3000, "steps": [{"distance": 3000, "way_points": [1, 2]}]},
                        ],
                        "extras": {
                            "waytype": {"values": [[0, 1, 1], [1, 2, 3]]},
                            "waycategory": {"values": [[0, 1, 3], [1, 2, 0]]},
                        },
                    },
                }
            ]
        }
        network.return_value = io.BytesIO(json.dumps(payload).encode())
        route = OpenRouteServiceAdapter("test-key").route([START, STOP, FINISH])

        request = network.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(urlsplit(request.full_url).netloc, "api.heigit.org")
        self.assertEqual(json.loads(request.data)["coordinates"], [list(START), list(STOP), list(FINISH)])
        self.assertEqual(route.geometry["coordinates"][1], [list(STOP), list(FINISH)])
        self.assertEqual(route.step_miles[1], [(0, 1, 3000 / METERS_PER_MILE)])
        self.assertEqual(route.leg_endpoint_classes, [("motorway", "motorway"), ("service_other", "service_other")])
        self.assertEqual(route_station_access(route, [STOP]), [False])

    @patch("fuel.routing.urlopen")
    def test_provider_errors_consume_budget_and_do_not_expose_key(self, network):
        def rate_limited(*args, **kwargs):
            raise HTTPError("https://example.com/?key=private", 429, "Too many", {}, io.BytesIO())

        network.side_effect = rate_limited
        router = GeoapifyAdapter("private")
        for attempt in range(1, 4):
            with self.assertRaises(ProviderFailure) as error:
                router.route([START, FINISH])
            self.assertEqual(error.exception.reason, "rate_limited")
            self.assertEqual(error.exception.calls, attempt)
            self.assertNotIn("private", str(error.exception))
        with self.assertRaises(ProviderFailure) as error:
            router.route([START, FINISH])
        self.assertEqual(error.exception.reason, "call_budget_exhausted")
        self.assertEqual(network.call_count, 3)

    @patch("fuel.routing.urlopen")
    def test_provider_rejects_response_with_wrong_leg_count(self, network):
        network.return_value = io.BytesIO(json.dumps(geoapify_response()).encode())
        with self.assertRaises(ProviderFailure) as error:
            GeoapifyAdapter("test-key").route([START, FINISH])
        self.assertEqual(error.exception.reason, "invalid_response")

    @patch("fuel.routing.urlopen")
    def test_provider_rejects_malformed_distances_geometry_and_metadata(self, network):
        properties = ("features", 0, "properties")
        leg = (*properties, "legs", 0)
        step = (*leg, "steps", 0)
        first_position = ("features", 0, "geometry", "coordinates", 0, 0)
        malformed_values = (
            ((*leg, "distance"), True),
            ((*leg, "distance"), "300.0"),
            ((*leg, "distance"), -1),
            ((*leg, "distance"), float("nan")),
            ((*leg, "distance"), 1e100),
            (first_position, ["-95", 39]),
            (first_position, [-95, True]),
            (first_position, "-9539"),
            (first_position, [-95, 100]),
            ((*step, "from_index"), 0.0),
            ((*step, "to_index"), 2),
            ((*step, "distance"), -1),
            ((*step, "road_class"), ["service_other"]),
        )
        for location, value in malformed_values:
            with self.subTest(location=location, value=value):
                payload = geoapify_response()
                target = payload
                for key in location[:-1]:
                    target = target[key]
                target[location[-1]] = value
                network.return_value = io.BytesIO(json.dumps(payload).encode())
                with self.assertRaises(ProviderFailure) as error:
                    GeoapifyAdapter("test-key").route([START, STOP, FINISH])
                self.assertEqual(error.exception.reason, "invalid_response")

    @patch("fuel.routing.urlopen")
    def test_provider_rejects_disconnected_legs_even_when_both_are_near_stop(self, network):
        payload = geoapify_response()
        payload["features"][0]["geometry"]["coordinates"][1][0] = [-94.9795, 39]
        network.return_value = io.BytesIO(json.dumps(payload).encode())
        with self.assertRaises(ProviderFailure) as error:
            GeoapifyAdapter("test-key").route([START, STOP, FINISH])
        self.assertEqual(error.exception.reason, "invalid_response")

    @patch("fuel.routing.urlopen")
    def test_provider_rejects_inconsistent_road_distance_and_shape(self, network):
        payload = geoapify_response()
        feature = payload["features"][0]
        feature["properties"]["legs"][0]["distance"] = 0
        feature["properties"]["distance"] = 4 * METERS_PER_MILE
        network.return_value = io.BytesIO(json.dumps(payload).encode())
        with self.assertRaises(ProviderFailure) as error:
            GeoapifyAdapter("test-key").route([START, STOP, FINISH])
        self.assertEqual(error.exception.reason, "invalid_response")

    @patch("fuel.routing.urlopen")
    def test_access_class_comes_from_real_terminal_edge(self, network):
        payload = geoapify_response()
        feature = payload["features"][0]
        feature["geometry"]["coordinates"][0].append(STOP)
        steps = feature["properties"]["legs"][0]["steps"]
        steps[0]["road_class"] = "motorway"
        steps[1].update({"to_index": 2, "road_class": "service_other"})
        network.return_value = io.BytesIO(json.dumps(payload).encode())
        route = GeoapifyAdapter("test-key").route([START, STOP, FINISH])
        self.assertEqual(route_station_access(route, [STOP]), [False])

    @patch("fuel.routing.urlopen")
    def test_zero_length_leg_can_represent_starting_at_station(self, network):
        payload = geoapify_response()
        feature = payload["features"][0]
        feature["geometry"]["coordinates"][0] = [STOP]
        feature["properties"]["legs"][0] = {"distance": 0, "steps": []}
        feature["properties"]["distance"] = 4 * METERS_PER_MILE
        network.return_value = io.BytesIO(json.dumps(payload).encode())

        route = GeoapifyAdapter("test-key").route([STOP, STOP, FINISH])

        self.assertEqual(route.leg_miles, [0, 4])
        self.assertEqual(route.geometry["coordinates"][0], [list(STOP), list(STOP)])
        self.assertEqual(route_station_access(route, [STOP]), [True])
        self.assertEqual(route_station_access(route, [(-94.98, 39.1)]), [False])
        motorway = replace(route, leg_endpoint_classes=[(None, None), ("motorway", "secondary")])
        self.assertEqual(route_station_access(motorway, [STOP]), [False])

        feature["properties"]["legs"][0]["distance"] = 1
        feature["properties"]["distance"] += 1
        network.return_value = io.BytesIO(json.dumps(payload).encode())
        with self.assertRaises(ProviderFailure) as error:
            GeoapifyAdapter("test-key").route([STOP, STOP, FINISH])
        self.assertEqual(error.exception.reason, "invalid_response")

    def test_ors_overlapping_ambiguous_and_ferry_roads_are_unverified(self):
        self.assertIsNone(_ors_road_class([], [(0, 2, 3), (1, 2, 1)], 1))
        self.assertEqual(_ors_road_class([(0, 2, 8)], [(0, 2, 3)], 1), "ferry")

    @patch("fuel.routing.MAX_RESPONSE_BYTES", 16)
    @patch("fuel.routing.urlopen")
    def test_provider_rejects_oversized_json(self, network):
        network.return_value = io.BytesIO(b'{"features":[],"padding":"oversized"}')
        with self.assertRaises(ProviderFailure) as error:
            GeoapifyAdapter("test-key").route([START, FINISH])
        self.assertEqual(error.exception.reason, "invalid_response")


class ProjectionTests(TestCase):
    def test_station_mile_uses_provider_step_distances_and_corridor_limit(self):
        route = Route(
            40,
            {"type": "MultiLineString", "coordinates": [[START, STOP, FINISH]]},
            [40],
            "test",
            [[(0, 1, 30), (1, 2, 10)]],
        )
        projector = RouteProjector(route, search_radius_miles=1)
        self.assertAlmostEqual(projector.project(*STOP).mile, 30)
        self.assertIsNone(projector.project(-94.98, 39.1))

    def test_verifies_both_incident_leg_endpoints_at_a_stop(self):
        route = Route(
            2,
            {
                "type": "MultiLineString",
                "coordinates": [[START, STOP], [[STOP[0], 39.003], FINISH]],
            },
            [1, 1],
            "test",
            leg_endpoint_classes=[("residential", "residential"), ("residential", "residential")],
        )
        offsets = waypoint_snap_offsets(route, [START, STOP, FINISH])
        self.assertGreater(offsets[1], 0.1)
        self.assertEqual(route_station_access(route, [STOP]), [False])
        unclassified = replace(route, leg_endpoint_classes=None)
        self.assertEqual(route_station_access(unclassified, [STOP], max_offset_miles=1), [False])

    def test_missing_road_class_is_rejected_after_departure(self):
        route = Route(
            2,
            {"type": "MultiLineString", "coordinates": [[START, STOP], [STOP, STOP], [STOP, FINISH]]},
            [1, 0, 1],
            "test",
            leg_endpoint_classes=[("residential", "residential"), (None, None), ("service", "service")],
        )
        self.assertEqual(route_station_access(route, [STOP, STOP]), [False, False])

    def test_projector_handles_antimeridian_and_duplicate_vertices(self):
        route = Route(
            200,
            {"type": "LineString", "coordinates": [[179, 51], [179, 51], [-179, 51]]},
            [200],
            "test",
        )
        projector = RouteProjector(route)
        self.assertAlmostEqual(projector.project(-180, 51).mile, 100)
        self.assertIsNone(projector.project(0, 51))

    def test_projector_bounds_sparse_high_latitude_edges(self):
        route = Route(
            850,
            {"type": "LineString", "coordinates": [[174, 65], [-173, 72]]},
            [850],
            "test",
        )
        projector = RouteProjector(route, search_radius_miles=1)
        self.assertLess(
            sum(map(len, projector.grid.values())) + sum(map(len, projector.sparse_grid.values())),
            100,
        )
        self.assertAlmostEqual(projector.project(-179.5, 68.5).mile, 425)
        self.assertIsNone(projector.project(-179.5, 70))

    def test_projector_chooses_first_pass_through_exact_overlap(self):
        route = Route(
            30,
            {"type": "LineString", "coordinates": [START, STOP, START, STOP]},
            [30],
            "test",
        )
        projector = RouteProjector(route)
        self.assertAlmostEqual(projector.project(-94.99, 39).mile, 5)

    def test_sparse_segment_finds_nearby_far_endpoint_across_wrap_threshold(self):
        route = Route(
            3000,
            {"type": "LineString", "coordinates": [[-179.99, 70], [0, 70]]},
            [3000],
            "test",
        )
        projector = RouteProjector(route, search_radius_miles=2)
        self.assertAlmostEqual(projector.project(0.025, 70).mile, 3000)
