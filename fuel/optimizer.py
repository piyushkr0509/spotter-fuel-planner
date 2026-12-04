"""Minimum-cost fuel purchases on an ordered, fixed route."""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import MAX_EMAX, MIN_EMIN, Decimal, localcontext
from itertools import pairwise

ZERO = Decimal("0")
MILES_PER_GALLON = Decimal("10")
TANK_GALLONS = Decimal("50")
MAX_RANGE_MILES = TANK_GALLONS * MILES_PER_GALLON
MAX_ARITHMETIC_PRECISION = 1024


@dataclass(frozen=True, slots=True)
class FuelCandidate:
    station_id: str
    milepost: Decimal
    price_per_gallon: Decimal


@dataclass(frozen=True, slots=True)
class FuelStop:
    candidate: FuelCandidate
    arrival_gallons: Decimal
    gallons_purchased: Decimal
    departure_gallons: Decimal
    cost: Decimal


@dataclass(frozen=True, slots=True)
class FuelPlan:
    stops: tuple[FuelStop, ...]
    gallons_burned: Decimal
    gallons_purchased: Decimal
    total_cost: Decimal
    arrival_gallons: Decimal


class InfeasibleFuelPlan(ValueError):
    def __init__(
        self,
        from_mile: Decimal,
        to_mile: Decimal,
        available_miles: Decimal,
        from_station_id: str | None,
        to_station_id: str | None,
    ) -> None:
        self.from_mile = from_mile
        self.to_mile = to_mile
        self.available_miles = available_miles
        self.from_station_id = from_station_id
        self.to_station_id = to_station_id
        super().__init__(
            f"The {to_mile - from_mile} miles from mile {from_mile} to mile "
            f"{to_mile} exceed the available {available_miles} miles of range."
        )


def optimize_fuel(
    route_miles: Decimal,
    candidates: Iterable[FuelCandidate],
    *,
    starting_gallons: Decimal = TANK_GALLONS,
) -> FuelPlan:
    """Minimize the cost of fuel bought on the route, in order of milepost.

    At a stop, buy just enough to reach the first cheaper station within
    range. Each station before it is at least as expensive, and any extra
    fuel can be bought more cheaply there. If no cheaper station is in
    range, fill up here because every station reachable from here costs at
    least as much. The destination acts as a zero-price terminal.

    Mileposts are distances on the fixed route. Fuel is continuously
    divisible, and the tank may be empty on arrival. Purchases and range
    checks use unrounded quantities.
    """
    if not route_miles.is_finite() or route_miles < ZERO:
        raise ValueError("Route miles must be finite and nonnegative.")
    if not starting_gallons.is_finite() or not ZERO <= starting_gallons <= TANK_GALLONS:
        raise ValueError("Starting gallons must be between 0 and 50.")

    route_candidates = []
    previous_mile = ZERO
    mile_exponent = min(0, route_miles.as_tuple().exponent)
    price_exponent = price_integer_digits = 0
    for candidate in candidates:
        milepost = candidate.milepost
        price = candidate.price_per_gallon
        if not milepost.is_finite() or not previous_mile <= milepost <= route_miles:
            raise ValueError("Candidate mileposts must be ordered and within the route.")
        if not price.is_finite() or price <= ZERO:
            raise ValueError("Candidate prices must be finite and positive.")
        if milepost < route_miles:
            route_candidates.append(candidate)
            mile_exponent = min(mile_exponent, milepost.as_tuple().exponent)
            price_exponent = min(price_exponent, price.as_tuple().exponent)
            price_integer_digits = max(price_integer_digits, price.adjusted() + 1)
        previous_mile = milepost

    # Converting miles to gallons can add one fractional digit. The total
    # cash amount needs the combined fuel and price scales and room for the
    # full route's purchases at the highest station price.
    fuel_exponent = min(mile_exponent - 1, starting_gallons.as_tuple().exponent)
    route_integer_digits = max(3, route_miles.adjusted() + 1)
    precision = route_integer_digits + price_integer_digits - fuel_exponent - price_exponent
    # The API's numeric input and station price scales fit well within this
    # bound. An arbitrary Decimal exponent can otherwise force huge padding.
    if precision > MAX_ARITHMETIC_PRECISION:
        raise ValueError("Fuel planning inputs exceed the supported decimal precision.")
    with localcontext(prec=precision, Emin=MIN_EMIN, Emax=MAX_EMAX):
        return _optimize_ordered(route_miles, route_candidates, starting_gallons)


def _optimize_ordered(
    route_miles: Decimal, route_candidates: list[FuelCandidate], starting_gallons: Decimal
) -> FuelPlan:
    boundaries = [
        (ZERO, None),
        *((candidate.milepost, candidate.station_id) for candidate in route_candidates),
        (route_miles, None),
    ]
    available_miles = starting_gallons * MILES_PER_GALLON
    for (from_mile, from_id), (to_mile, to_id) in pairwise(boundaries):
        if to_mile - from_mile > available_miles:
            raise InfeasibleFuelPlan(from_mile, to_mile, available_miles, from_id, to_id)
        available_miles = MAX_RANGE_MILES

    next_cheaper = _next_cheaper_mileposts(route_candidates, route_miles)
    stops = []
    previous_mile = ZERO
    fuel_on_board = starting_gallons
    for candidate, cheaper_milepost in zip(route_candidates, next_cheaper, strict=True):
        fuel_on_board -= (candidate.milepost - previous_mile) / MILES_PER_GALLON
        target_gallons = min(
            TANK_GALLONS, (cheaper_milepost - candidate.milepost) / MILES_PER_GALLON
        )
        if target_gallons > fuel_on_board:
            purchase = target_gallons - fuel_on_board
            stops.append(
                FuelStop(
                    candidate=candidate,
                    arrival_gallons=fuel_on_board,
                    gallons_purchased=purchase,
                    departure_gallons=target_gallons,
                    cost=purchase * candidate.price_per_gallon,
                )
            )
            fuel_on_board = target_gallons
        previous_mile = candidate.milepost

    return FuelPlan(
        stops=tuple(stops),
        gallons_burned=route_miles / MILES_PER_GALLON,
        gallons_purchased=sum((stop.gallons_purchased for stop in stops), ZERO),
        total_cost=sum((stop.cost for stop in stops), ZERO),
        arrival_gallons=fuel_on_board - (route_miles - previous_mile) / MILES_PER_GALLON,
    )


def _next_cheaper_mileposts(
    candidates: list[FuelCandidate], route_miles: Decimal
) -> list[Decimal]:
    """Find the first strictly cheaper point to the right in linear time."""
    cheaper_ahead = [(route_miles, ZERO)]
    next_cheaper = [route_miles] * len(candidates)
    for index in reversed(range(len(candidates))):
        candidate = candidates[index]
        while cheaper_ahead[-1][1] >= candidate.price_per_gallon:
            cheaper_ahead.pop()
        next_cheaper[index] = cheaper_ahead[-1][0]
        cheaper_ahead.append((candidate.milepost, candidate.price_per_gallon))
    return next_cheaper
