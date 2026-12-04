from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from fuel.locations import resolve_location
from fuel.routing import ProviderFailure, Route
from fuel.service import build_plan

PLAN_URL = "/api/v1/fuel-plans"
ENDPOINTS = {"start": "Chicago, IL", "finish": "Denver, CO"}


class ScriptedRouter:
    def __init__(self, responses):
        self.responses = responses
        self.requests = []

    @property
    def calls(self):
        return len(self.requests)

    def route(self, points):
        key = tuple(points)
        self.requests.append(key)
        return self.responses[key]


def road_route(lines, leg_miles, *, step_miles=None, road_class="residential"):
    return Route(
        distance_miles=sum(leg_miles),
        geometry={"type": "MultiLineString", "coordinates": lines},
        leg_miles=leg_miles,
        source="test-router",
        step_miles=step_miles,
        country_codes=("us",),
        leg_endpoint_classes=[(road_class, road_class)] * len(lines),
    )


class FuelPlanningTests(SimpleTestCase):
    def setUp(self):
        self.start = resolve_location(ENDPOINTS["start"]).point
        self.finish = resolve_location(ENDPOINTS["finish"]).point

    def station(self, opis_id, fraction, price):
        longitude, latitude = (
            start + fraction * (finish - start)
            for start, finish in zip(self.start, self.finish, strict=True)
        )
        return SimpleNamespace(
            opis_id=opis_id,
            name=f"Station {opis_id}",
            longitude=longitude,
            latitude=latitude,
            price=Decimal(price),
            coordinate_source="test",
            source_id=str(opis_id),
            price_conflict=False,
            point=(longitude, latitude),
        )

    def base_route(self, stations, step_distances):
        line = [self.start, *(station.point for station in stations), self.finish]
        steps = [(index, index + 1, miles) for index, miles in enumerate(step_distances)]
        return road_route([line], [sum(step_distances)], step_miles=[steps])

    def test_empty_start_can_buy_at_a_station_at_the_origin(self):
        origin = self.station(1, 0, '3')
        base = self.base_route([origin], [0, 250])
        actual = Route(
            250, {'type': 'MultiLineString', 'coordinates': [
                [self.start, self.start], [self.start, self.finish],
            ]}, [0, 250], 'test-router',
            leg_endpoint_classes=[(None, None), ('service', 'service')],
        )
        router = ScriptedRouter({
            (self.start, self.finish): base,
            (self.start, self.start, self.finish): actual,
        })
        result = build_plan({**ENDPOINTS, 'starting_fuel_gallons': 0}, router=router, stations=[origin])
        self.assertEqual(result['status'], 'planned')
        self.assertEqual(result['verification']['status'], 'road_verified')
        self.assertEqual(result['stops'][0]['arrival_gallons'], 0)
        self.assertEqual(result['stops'][0]['gallons_bought'], 25)
        self.assertEqual(result['totals']['estimated_spend'], 75)
        self.assertEqual([leg['road_miles'] for leg in result['legs']], [0, 250])

    def test_returns_verified_geometry_and_recalculates_purchases_from_road_legs(self):
        first = self.station(1, 0.4, "4")
        later = self.station(2, 0.55, "2")
        base = self.base_route([first, later], [400, 150, 450])
        verified = road_route(
            [[self.start, (-90.0, 42.3), first.point], [first.point, later.point],
             [later.point, self.finish]],
            [405, 150, 450],
        )
        waypoints = (self.start, first.point, later.point, self.finish)
        router = ScriptedRouter({(self.start, self.finish): base, waypoints: verified})

        result = build_plan(ENDPOINTS, router=router, stations=[first, later])

        self.assertEqual(result["status"], "planned")
        self.assertEqual(result["verification"]["status"], "road_verified")
        self.assertEqual(result["route"]["features"][0]["geometry"], verified.geometry)
        self.assertEqual([leg["road_miles"] for leg in result["legs"]], [405, 150, 450])
        self.assertEqual([leg["arrival_gallons"] for leg in result["legs"]], [9.5, 0, 0])
        self.assertEqual([stop["road_mile"] for stop in result["stops"]], [405, 555])
        self.assertEqual([stop["gallons_bought"] for stop in result["stops"]], [5.5, 45])
        self.assertEqual(result["totals"], {
            "road_miles": 1005, "gallons_consumed": 100.5, "gallons_purchased": 50.5,
            "estimated_spend": 112, "arrival_gallons": 0,
        })
        self.assertEqual(router.requests, [(self.start, self.finish), waypoints])
        self.assertEqual(result["upstream_request_count"], 2)

    def test_rejects_road_leg_that_exceeds_range_after_station_detour(self):
        first = self.station(1, 0.38, "2")
        later = self.station(2, 0.83, "2.5")
        base = self.base_route([first, later], [400, 485, 175])
        verified = road_route(
            [[self.start, first.point], [first.point, later.point], [later.point, self.finish]],
            [400, 505, 175],
        )
        router = ScriptedRouter({
            (self.start, self.finish): base,
            (self.start, first.point, later.point, self.finish): verified,
        })

        result = build_plan(ENDPOINTS, router=router, stations=[first, later])

        self.assertEqual(result["status"], "no_verified_fuel_plan")
        self.assertEqual(result["reason"], "road_leg_exceeds_available_fuel")
        self.assertEqual(result["verification"]["status"], "failed")
        self.assertEqual(result["upstream_request_count"], 2)
        self.assertEqual(result["stops"], [])
        self.assertIsNone(result["totals"])

    def test_stops_after_a_failed_alternate_access_check(self):
        cheapest = self.station(1, 0.5, "1")
        alternate = self.station(2, 0.56, "2")
        base = self.base_route([cheapest, alternate], [400, 50, 350])
        first_attempt = (self.start, cheapest.point, self.finish)
        second_attempt = (self.start, alternate.point, self.finish)
        router = ScriptedRouter({
            (self.start, self.finish): base,
            first_attempt: road_route(
                [[self.start, cheapest.point], [cheapest.point, self.finish]],
                [400, 400], road_class="motorway",
            ),
            second_attempt: road_route(
                [[self.start, alternate.point], [alternate.point, self.finish]],
                [450, 350], road_class="motorway",
            ),
        })

        result = build_plan(ENDPOINTS, router=router, stations=[cheapest, alternate])

        self.assertEqual(result["status"], "no_verified_fuel_plan")
        self.assertEqual(result["reason"], "station_access_unconfirmed")
        self.assertEqual(router.requests, [(self.start, self.finish), first_attempt, second_attempt])
        self.assertEqual(result["upstream_request_count"], 3)

    def test_partial_starting_tank_triggers_purchase_on_a_short_trip(self):
        first = self.station(1, 0.4, "3")
        base = self.base_route([first], [100, 150])
        routed = road_route([[self.start, first.point], [first.point, self.finish]], [100, 150])
        router = ScriptedRouter({
            (self.start, self.finish): base,
            (self.start, first.point, self.finish): routed,
        })

        result = build_plan({**ENDPOINTS, "starting_fuel_gallons": 10}, router=router, stations=[first])

        self.assertEqual(result["status"], "planned")
        self.assertEqual(result["starting_fuel_gallons"], 10)
        self.assertEqual(result["stops"][0]["arrival_gallons"], 0)
        self.assertEqual(result["totals"]["gallons_purchased"], 15)
        self.assertEqual(result["totals"]["estimated_spend"], 45)
        self.assertEqual(result["upstream_request_count"], 2)


class FuelPlanApiTests(SimpleTestCase):
    @patch("fuel.service.Station.objects.filter", return_value=[])
    @patch("fuel.service.get_router")
    def test_late_precision_validation_preserves_attempted_request_count(self, get_router, _stations):
        start = resolve_location(ENDPOINTS["start"]).point
        finish = resolve_location(ENDPOINTS["finish"]).point
        get_router.return_value = ScriptedRouter({
            (start, finish): road_route([[start, finish]], [750]),
        })
        response = self.client.post(
            PLAN_URL,
            '{"start":"Chicago, IL","finish":"Denver, CO","starting_fuel_gallons":1e-2000}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['upstream_request_count'], 1)

    @patch("fuel.service.get_router")
    def test_starting_fuel_above_capacity_cannot_round_down_to_fifty(self, get_router):
        response = self.client.post(
            PLAN_URL,
            '{"start":"Chicago, IL","finish":"Denver, CO",'
            '"starting_fuel_gallons":50.0000000000000000000000000001}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        get_router.assert_not_called()

    @patch("fuel.service.Station.objects.filter", return_value=[])
    @patch("fuel.service.get_router")
    def test_tiny_starting_fuel_shortfall_cannot_approve_a_five_hundred_mile_trip(self, get_router, _stations):
        start = resolve_location(ENDPOINTS["start"]).point
        finish = resolve_location(ENDPOINTS["finish"]).point
        get_router.return_value = ScriptedRouter({
            (start, finish): road_route([[start, finish]], [500]),
        })
        response = self.client.post(
            PLAN_URL,
            '{"start":"Chicago, IL","finish":"Denver, CO",'
            '"starting_fuel_gallons":49.9999999999999999999999999999}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['reason'], 'dataset_coverage_gap')

    @patch("fuel.service.get_router")
    def test_resolves_an_exact_city_pair_and_returns_a_short_trip(self, get_router):
        start = resolve_location("Chicago, IL").point
        finish = resolve_location("Aurora, IL").point
        get_router.return_value = ScriptedRouter({(start, finish): road_route([[start, finish]], [43])})

        response = self.client.post(
            PLAN_URL, {"start": " chicago, il ", "finish": "Aurora, IL"}, content_type="application/json"
        )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["status"], "planned")
        self.assertEqual(result["verification"]["status"], "no_purchase_required")
        self.assertEqual(result["totals"]["gallons_consumed"], 4.3)
        self.assertEqual(result["totals"]["estimated_spend"], 0)
        self.assertEqual(result["upstream_request_count"], 1)
        self.assertGreaterEqual(result["latency_ms"], 0)

    @patch("fuel.service.get_router")
    def test_unknown_city_is_a_400_without_provider_calls(self, get_router):
        response = self.client.post(
            PLAN_URL, {**ENDPOINTS, "start": "Chicag, IL"}, content_type="application/json"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["status"], "invalid_request")
        self.assertEqual(response.json()["upstream_request_count"], 0)
        get_router.assert_not_called()

    @patch("fuel.service.get_router")
    def test_invalid_demo_types_do_not_fall_through_to_live(self, get_router):
        for demo in (["gap"], [], False, 0):
            with self.subTest(demo=demo):
                response = self.client.post(
                    PLAN_URL, {**ENDPOINTS, "demo": demo}, content_type="application/json"
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["status"], "invalid_request")
                self.assertEqual(response.json()["upstream_request_count"], 0)
        get_router.assert_not_called()

    @patch("fuel.service.get_router")
    def test_out_of_bounds_large_coordinate_is_invalid_input(self, get_router):
        response = self.client.post(
            PLAN_URL,
            {**ENDPOINTS, "start": {"latitude": 10**500, "longitude": 0}},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["status"], "invalid_request")
        self.assertEqual(response.json()["upstream_request_count"], 0)
        get_router.assert_not_called()

    @patch("fuel.service.Station.objects.filter", return_value=[])
    @patch("fuel.service.get_router")
    def test_coverage_gap_returns_422_and_keeps_driving_geometry(self, get_router, _stations):
        start = resolve_location(ENDPOINTS["start"]).point
        finish = resolve_location(ENDPOINTS["finish"]).point
        base = road_route([[start, finish]], [750])
        get_router.return_value = ScriptedRouter({(start, finish): base})

        response = self.client.post(PLAN_URL, ENDPOINTS, content_type="application/json")

        self.assertEqual(response.status_code, 422)
        result = response.json()
        self.assertEqual(result["status"], "no_verified_fuel_plan")
        self.assertEqual(result["reason"], "dataset_coverage_gap")
        self.assertEqual(result["detail"]["available_range_miles"], 500)
        self.assertEqual(result["route"]["type"], "FeatureCollection")
        self.assertEqual(result["upstream_request_count"], 1)

    @patch("fuel.service.get_router", side_effect=ProviderFailure("not_configured", 0))
    def test_missing_provider_configuration_returns_503(self, _get_router):
        response = self.client.post(PLAN_URL, ENDPOINTS, content_type="application/json")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "provider_failure")
        self.assertEqual(response.json()["reason"], "not_configured")
        self.assertEqual(response.json()["upstream_request_count"], 0)
