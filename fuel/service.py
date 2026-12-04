"""Plan locally, then verify and price the same road itinerary we return."""

from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from threading import Lock

from django.db import connection

from .demo import FixtureRouter, load_case
from .geo import RouteProjector, route_station_access, waypoint_snap_offsets
from .locations import resolve_location
from .models import Station
from .optimizer import FuelCandidate, InfeasibleFuelPlan, optimize_fuel
from .routing import ProviderFailure, get_router

CORRIDOR_MILES = 2.0
_STATION_READ_LOCK = Lock()


class PlanInputError(ValueError):
    def __init__(self, message, upstream_request_count):
        super().__init__(message)
        self.upstream_request_count = upstream_request_count


@lru_cache(maxsize=1)
def _catalog_for_revision(revision):
    # A database file replacement can leave an idle SQLite handle on the old
    # inode. Reopen only when loading a new revision, outside any transaction.
    if connection.connection is not None:
        connection.close()
    return tuple(Station.objects.filter(eligible=True, coordinate_kind='station'))


def _station_catalog():
    # A transaction may need an older snapshot than the current on-disk state.
    if connection.vendor != 'sqlite' or connection.in_atomic_block:
        return tuple(Station.objects.filter(eligible=True, coordinate_kind='station'))
    if connection.connection is not None and (not connection.autocommit or connection.connection.in_transaction):
        return tuple(Station.objects.filter(eligible=True, coordinate_kind='station'))
    database = Path(connection.settings_dict['NAME'])
    with _STATION_READ_LOCK:
        try:
            metadata = database.stat()
            wal = database.with_name(database.name + '-wal')
            wal_metadata = wal.stat() if wal.exists() else None
            # SQLite can recreate an empty WAL when the last handle closes.
            if wal_metadata is not None and wal_metadata.st_size == 0:
                wal_metadata = None
        except OSError:
            return tuple(Station.objects.filter(eligible=True, coordinate_kind='station'))
        revision = (str(database), metadata.st_ino, metadata.st_size,
                    metadata.st_mtime_ns, metadata.st_ctime_ns,
                    None if wal_metadata is None else (wal_metadata.st_ino, wal_metadata.st_size,
                                                       wal_metadata.st_mtime_ns, wal_metadata.st_ctime_ns))
        return _catalog_for_revision(revision)


def number(value, places=6):
    return float(Decimal(str(value)).quantize(Decimal(10) ** -places, rounding=ROUND_HALF_UP))


def _candidate(station, mile):
    return FuelCandidate(str(station.opis_id), Decimal(str(mile)), Decimal(str(station.price)))


def _feature_collection(route, stops=()):
    return {
        'type': 'FeatureCollection',
        'features': [
            {'type': 'Feature', 'geometry': route.geometry, 'properties': {'kind': 'route'}},
            *[{'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [stop['longitude'], stop['latitude']]},
               'properties': {'kind': 'fuel_stop', **stop}} for stop in stops],
        ],
    }


def _failure(status, reason, router, *, route=None, detail=None, mode='live', case=None):
    result = {
        'status': status, 'reason': reason, 'data_mode': mode,
        'verification': {'status': 'failed', 'scope': 'Selected fixed-route itinerary and eligible matched stations.'},
        'upstream_request_count': router.calls if router else 0,
        'stops': [], 'legs': [], 'totals': None,
    }
    if route:
        result['route'] = _feature_collection(route)
    if detail:
        result['detail'] = detail
    if case:
        result['demo'] = {'id': case['id'], 'description': case['description'], 'provenance': case['provenance'],
                          'replayed_routing_requests': router.replays}
    return result


def _gap_detail(error):
    return {
        'from_road_mile': number(error.from_mile), 'to_road_mile': number(error.to_mile),
        'available_range_miles': number(error.available_miles),
        'message': 'Eligible dataset stations cannot bridge this gap in the modeled itinerary.',
    }


def _ledger(route, plan, routed_stations, start, finish, starting):
    purchases = {stop.candidate.station_id: stop for stop in plan.stops}
    stops = []
    for station in routed_stations:
        stop = purchases.get(str(station.opis_id))
        if stop is None:
            continue
        stops.append({
            'opis_id': station.opis_id, 'name': station.name,
            'latitude': station.latitude, 'longitude': station.longitude,
            'road_mile': number(stop.candidate.milepost),
            'arrival_gallons': number(stop.arrival_gallons),
            'gallons_bought': number(stop.gallons_purchased),
            'departure_gallons': number(stop.departure_gallons),
            'price_per_gallon': number(station.price, 9),
            'estimated_spend': number(stop.cost, 2),
            'coordinate_source': station.coordinate_source, 'coordinate_source_id': station.source_id,
            'price_basis': 'dataset_estimate_median_of_distinct_prices',
            'price_conflict': station.price_conflict,
        })
    labels = [start.label, *[station.name for station in routed_stations], finish.label]
    fuel = starting
    legs = []
    for index, miles in enumerate(route.leg_miles):
        consumed = Decimal(str(miles)) / 10
        fuel -= consumed
        legs.append({'from': labels[index], 'to': labels[index + 1],
                     'road_miles': number(miles), 'gallons_consumed': number(consumed),
                     'arrival_gallons': number(fuel)})
        if index < len(routed_stations):
            purchase = purchases.get(str(routed_stations[index].opis_id))
            if purchase:
                fuel += purchase.gallons_purchased
    return stops, legs


def build_plan(payload, *, router=None, stations=None):
    allowed = {'start', 'finish', 'starting_fuel_gallons', 'demo'}
    if not isinstance(payload, dict) or set(payload) - allowed:
        raise ValueError('Request must contain start, finish, optional starting_fuel_gallons and demo.')
    if 'start' not in payload or 'finish' not in payload:
        raise ValueError('Both start and finish are required.')
    if 'demo' in payload and (not isinstance(payload['demo'], str) or payload['demo'] not in {'chicago-denver', 'regression', 'gap'}):
        raise ValueError('demo must name chicago-denver, regression, or gap.')
    raw_starting = payload.get('starting_fuel_gallons', 50)
    if isinstance(raw_starting, bool) or not isinstance(raw_starting, (int, float, Decimal)):
        raise ValueError('starting_fuel_gallons must be a number from 0 to 50.')
    starting = Decimal(str(raw_starting))
    if not starting.is_finite() or not 0 <= starting <= 50:
        raise ValueError('starting_fuel_gallons must be a number from 0 to 50.')
    start = resolve_location(payload['start'])
    finish = resolve_location(payload['finish'])
    mode = 'fixture' if 'demo' in payload else 'live'
    case = None
    if mode == 'fixture':
        case = load_case(payload['demo'])
        expected_start = resolve_location(case['start'])
        expected_finish = resolve_location(case['finish'])
        if start.point != expected_start.point or finish.point != expected_finish.point:
            raise ValueError('Demo endpoints must match the chosen case. GET /api/v1/demo-cases lists them.')
        router = FixtureRouter(case)
        stations = [SimpleNamespace(**station) for station in case['stations']]
    base = None
    try:
        router = router or get_router()
        base = router.route([start.point, finish.point])
        if Decimal(str(base.distance_miles)) / 10 <= starting:
            plan = optimize_fuel(Decimal(str(base.distance_miles)), [], starting_gallons=starting)
            return _success(base, plan, [], start, finish, starting, router, mode, case,
                            'no_purchase_required')
        if stations is None:
            stations = _station_catalog()
        station_by_id = {str(station.opis_id): station for station in stations}
        projector = RouteProjector(base, search_radius_miles=CORRIDOR_MILES)
        candidates = []
        for station in stations:
            projection = projector.project(station.longitude, station.latitude)
            if projection is not None:
                candidates.append(_candidate(station, min(base.distance_miles, max(0, projection.mile))))
        candidates.sort(key=lambda candidate: (candidate.milepost, candidate.price_per_gallon, candidate.station_id))
        try:
            proposed = optimize_fuel(Decimal(str(base.distance_miles)), candidates, starting_gallons=starting)
        except InfeasibleFuelPlan as error:
            return _failure('no_verified_fuel_plan', 'dataset_coverage_gap', router, route=base,
                            detail=_gap_detail(error), mode=mode, case=case)
        # Only one alternate selection is attempted. Failed verification never proves
        # that every possible route or unmatched station is infeasible.
        last_reason = 'itinerary_verification_failed'
        for attempt in range(2):
            selected = [station_by_id[stop.candidate.station_id] for stop in proposed.stops]
            points = [start.point, *[(station.longitude, station.latitude) for station in selected], finish.point]
            actual = router.route(points)
            offsets = waypoint_snap_offsets(actual, points)
            access = route_station_access(actual, points[1:-1])
            bad_ids = {str(station.opis_id) for station, valid in zip(selected, access) if not valid}
            if bad_ids:
                last_reason = 'station_access_unconfirmed'
            else:
                cumulative = Decimal('0')
                actual_candidates = []
                for station, miles in zip(selected, actual.leg_miles):
                    cumulative += Decimal(str(miles))
                    actual_candidates.append(_candidate(station, cumulative))
                try:
                    actual_plan = optimize_fuel(sum((Decimal(str(miles)) for miles in actual.leg_miles), Decimal('0')),
                                                actual_candidates, starting_gallons=starting)
                    return _success(actual, actual_plan, selected, start, finish, starting, router,
                                    mode, case, 'fixture_verified' if mode == 'fixture' else 'road_verified', offsets[1:-1])
                except InfeasibleFuelPlan as error:
                    last_reason = 'road_leg_exceeds_available_fuel'
                    if error.to_station_id:
                        bad_ids.add(error.to_station_id)
            if attempt == 0:
                alternate = [candidate for candidate in candidates if candidate.station_id not in bad_ids]
                try:
                    replacement = optimize_fuel(Decimal(str(base.distance_miles)), alternate, starting_gallons=starting)
                except InfeasibleFuelPlan:
                    break
                if [s.candidate.station_id for s in replacement.stops] == [s.candidate.station_id for s in proposed.stops]:
                    break
                proposed = replacement
        return _failure('no_verified_fuel_plan', last_reason, router, route=base, mode=mode, case=case,
                        detail={'message': 'Selected itineraries failed road verification within the request budget. Other itineraries may exist.'})
    except ProviderFailure as error:
        result = _failure('provider_failure', error.reason, router, mode=mode, route=base, case=case)
        result['upstream_request_count'] = error.calls
        return result
    except ValueError as error:
        raise PlanInputError(str(error), router.calls if router else 0) from error


def _success(route, plan, stations, start, finish, starting, router, mode, case, status, offsets=None):
    stops, legs = _ledger(route, plan, stations, start, finish, starting)
    result = {
        'status': 'planned', 'data_mode': mode, 'route': _feature_collection(route, stops),
        'stops': stops, 'legs': legs,
        'totals': {'road_miles': number(route.distance_miles), 'gallons_consumed': number(plan.gallons_burned),
                   'gallons_purchased': number(plan.gallons_purchased),
                   'estimated_spend': number(sum((Decimal(str(stop['estimated_spend'])) for stop in stops), Decimal('0')), 2),
                   'arrival_gallons': number(plan.arrival_gallons)},
        'starting_fuel_gallons': number(starting), 'tank_capacity_gallons': 50, 'miles_per_gallon': 10,
        'verification': {'status': status, 'provider': route.source,
                         'scope': 'Fuel purchases on the selected fixed route and available matched dataset stations.',
                         'station_snap_offsets_miles': [number(offset) for offset in (offsets or [])],
                         'access_check': 'Road leg endpoints within 0.05 miles of station pins and local access road classes at both sides.',
                         'optimality': 'Greedy minimum purchases on modeled route. Road rerouting can change the best station set.'},
        'price_basis': 'Dataset estimates. Median of distinct valid prices per OPIS ID. Starting fuel has no purchase cost.',
        'upstream_request_count': router.calls,
    }
    if case:
        result['demo'] = {'id': case['id'], 'description': case['description'], 'provenance': case['provenance'],
                          'replayed_routing_requests': router.replays}
    return result
