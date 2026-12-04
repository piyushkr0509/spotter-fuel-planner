from decimal import Decimal, localcontext
from unittest import TestCase

from fuel.optimizer import FuelCandidate, InfeasibleFuelPlan, optimize_fuel


def station(station_id, milepost, price):
    return FuelCandidate(station_id, Decimal(milepost), Decimal(price))


class FuelOptimizerTests(TestCase):
    def test_buys_only_enough_to_reach_the_cheaper_station(self):
        first = station("A", "400", "4")
        second = station("B", "550", "2")

        plan = optimize_fuel(Decimal("1000"), [first, second])

        self.assertEqual([stop.candidate for stop in plan.stops], [first, second])
        self.assertEqual([stop.arrival_gallons for stop in plan.stops], [10, 0])
        self.assertEqual([stop.gallons_purchased for stop in plan.stops], [5, 45])
        self.assertEqual([stop.departure_gallons for stop in plan.stops], [15, 45])
        self.assertEqual([stop.cost for stop in plan.stops], [20, 90])
        self.assertEqual(plan.total_cost, 110)
        self.assertEqual(plan.gallons_burned, 100)
        self.assertEqual(plan.gallons_purchased, 50)
        self.assertEqual(plan.arrival_gallons, 0)

    def test_exactly_five_hundred_miles_requires_no_purchase(self):
        plan = optimize_fuel(Decimal("500"), [station("midway", "250", "1")])

        self.assertEqual(plan.stops, ())
        self.assertEqual(plan.total_cost, 0)
        self.assertEqual(plan.gallons_burned, 50)
        self.assertEqual(plan.arrival_gallons, 0)

    def test_range_check_preserves_fractional_miles(self):
        middle = station("midway", "500", "3.499")

        with self.assertRaises(InfeasibleFuelPlan) as outcome:
            optimize_fuel(Decimal("1000.0000001"), [middle])

        gap = outcome.exception
        self.assertEqual(gap.from_mile, Decimal("500"))
        self.assertEqual(gap.to_mile, Decimal("1000.0000001"))
        self.assertEqual(gap.available_miles, 500)
        self.assertEqual(gap.from_station_id, "midway")
        self.assertIsNone(gap.to_station_id)

    def test_range_check_is_independent_of_the_calling_decimal_precision(self):
        for precision, distance in [
            (6, Decimal("500.000001")),
            (28, Decimal("500.0000000000000000000000000001")),
        ]:
            with self.subTest(precision=precision), localcontext(prec=precision) as context:
                with self.assertRaises(InfeasibleFuelPlan):
                    optimize_fuel(distance, [])
                self.assertEqual(context.prec, precision)

    def test_long_fractional_purchases_and_price_products_keep_their_precision(self):
        fractional_tail = "0" * 78 + "1"
        distance = Decimal("10." + fractional_tail)
        origin = station("origin", "0", "3.4" + fractional_tail)
        expected_gallons = Decimal("1.0" + fractional_tail)
        with localcontext(prec=200):
            expected_total = expected_gallons * origin.price_per_gallon

        with localcontext(prec=6):
            plan = optimize_fuel(distance, [origin], starting_gallons=Decimal(0))

        self.assertEqual(plan.gallons_purchased, expected_gallons)
        self.assertEqual(plan.gallons_burned, expected_gallons)
        self.assertEqual(plan.total_cost, expected_total)
        self.assertEqual(plan.arrival_gallons, 0)

    def test_rejects_input_exponents_that_would_require_extreme_precision(self):
        origin = station("origin", "0", "1E-1000000000")

        with self.assertRaisesRegex(ValueError, "supported decimal precision"):
            optimize_fuel(Decimal("5"), [origin], starting_gallons=Decimal(0))

    def test_empty_tank_can_buy_at_origin(self):
        plan = optimize_fuel(
            Decimal("12.5"), [station("origin", "0", "3.499")], starting_gallons=Decimal(0)
        )

        self.assertEqual(plan.gallons_purchased, Decimal("1.25"))
        self.assertEqual(plan.total_cost, Decimal("4.37375"))
        self.assertEqual(plan.arrival_gallons, 0)

    def test_partial_starting_fuel_constrains_first_leg(self):
        origin_range = Decimal("125")
        first = station("A", "125.0001", "3")

        with self.assertRaises(InfeasibleFuelPlan) as outcome:
            optimize_fuel(Decimal("500"), [first], starting_gallons=Decimal("12.5"))

        self.assertEqual(outcome.exception.available_miles, origin_range)
        self.assertIsNone(outcome.exception.from_station_id)
        self.assertEqual(outcome.exception.to_station_id, "A")

    def test_coincident_stations_use_the_cheaper_price(self):
        higher = station("higher", "0", "4")
        lower = station("lower", "0", "3")

        for pair in ([higher, lower], [lower, higher]):
            with self.subTest(first=pair[0].station_id):
                plan = optimize_fuel(Decimal("100"), pair, starting_gallons=Decimal(0))
                self.assertEqual([stop.candidate.station_id for stop in plan.stops], ["lower"])
                self.assertEqual(plan.total_cost, 30)

    def test_greedy_cost_matches_exhaustive_whole_gallon_oracle(self):
        candidates = [
            station("A", "0", "4.01"),
            station("B", "430", "3.75"),
            station("C", "480", "2.99"),
            station("D", "900", "4.09"),
        ]
        route_miles = Decimal("1250")

        for initial_fuel in (0, 25, 50):
            with self.subTest(initial_fuel=initial_fuel):
                plan = optimize_fuel(
                    route_miles, candidates, starting_gallons=Decimal(initial_fuel)
                )
                self.assertEqual(
                    plan.total_cost, self._minimum_whole_gallon_cost(1250, candidates, initial_fuel)
                )

    @staticmethod
    def _minimum_whole_gallon_cost(route_miles, candidates, initial_fuel):
        # This fixture uses whole-gallon legs, so the greedy optimum also has
        # whole-gallon purchases. Enumerate all feasible departure fuel levels.
        costs = {initial_fuel: Decimal(0)}
        previous_mile = 0
        for candidate in candidates:
            milepost = int(candidate.milepost)
            consumed = (milepost - previous_mile) // 10
            new_costs = {}
            for before_leg, cost in costs.items():
                arrival = before_leg - consumed
                if arrival < 0:
                    continue
                for departure in range(arrival, 51):
                    spend = cost + (departure - arrival) * candidate.price_per_gallon
                    if departure not in new_costs or spend < new_costs[departure]:
                        new_costs[departure] = spend
            costs = new_costs
            previous_mile = milepost
        last_leg = (route_miles - previous_mile) // 10
        return min(cost for fuel, cost in costs.items() if fuel >= last_leg)
