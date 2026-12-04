"""Translate directions APIs into provider-independent road distances and geometry."""

import json
import math
import os
import ssl
from dataclasses import dataclass
from http.client import HTTPException
from itertools import pairwise
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

Coordinate = tuple[float, float]
Step = tuple[int, int, float]
METERS_PER_MILE = 1609.344
MAX_PROVIDER_CALLS = 3
DEFAULT_TIMEOUT_SECONDS = 8
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_DISTANCE_METERS = 100_000_000
LEG_SEAM_TOLERANCE_MILES = 0.001
SYSTEM_CA_BUNDLE = Path("/etc/ssl/cert.pem")


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # One attempt must mean one upstream request, including provider errors.
        return None


def _routing_tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    # A macOS Python build may point OpenSSL at a missing bundled CA file.
    if ssl.get_default_verify_paths().cafile is None and SYSTEM_CA_BUNDLE.is_file():
        context.load_verify_locations(cafile=SYSTEM_CA_BUNDLE)
    return context


urlopen = build_opener(_RejectRedirects(), HTTPSHandler(context=_routing_tls_context())).open


@dataclass(frozen=True)
class Route:
    distance_miles: float
    geometry: dict
    leg_miles: list[float]
    source: str
    step_miles: list[list[Step]] | None = None
    country_codes: tuple[str, ...] = ()
    leg_endpoint_classes: list[tuple[str | None, str | None]] | None = None


class ProviderFailure(Exception):
    def __init__(self, reason: str, calls: int):
        self.reason = reason
        self.calls = calls
        super().__init__(reason)


class Router(Protocol):
    calls: int

    def route(self, points: list[Coordinate]) -> Route: ...


def _distance_miles(value: float) -> float:
    if type(value) not in (int, float) or not 0 <= value <= MAX_DISTANCE_METERS:
        raise ValueError("Invalid road distance")
    return value / METERS_PER_MILE


def _coordinate(position: list[float]) -> list[float]:
    if not isinstance(position, list) or len(position) < 2:
        raise ValueError("Invalid route position")
    longitude, latitude = position[:2]
    if type(longitude) not in (int, float) or type(latitude) not in (int, float):
        raise ValueError("Invalid route coordinate")
    if not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
        raise ValueError("Invalid route coordinate")
    return [float(longitude), float(latitude)]


def _build_route(
    lines: list[list[list[float]]],
    leg_distances: list[float],
    total_distance: float,
    source: str,
    step_miles: list[list[Step]],
    country_codes: tuple[str, ...],
    expected_legs: int,
    leg_endpoint_classes: list[tuple[str | None, str | None]] | None = None,
) -> Route:
    from .geo import distance_miles as geographic_miles

    if len(lines) != expected_legs or len(leg_distances) != expected_legs:
        raise ValueError("Route leg count does not match requested waypoints")
    legs = list(map(_distance_miles, leg_distances))
    distance_miles = math.fsum(legs)
    if not math.isclose(distance_miles, _distance_miles(total_distance), abs_tol=0.05):
        raise ValueError("Route summary and leg distances disagree")
    normalized_lines = [[_coordinate(position) for position in line] for line in lines]
    for line, meters, miles in zip(normalized_lines, leg_distances, legs, strict=True):
        # GeoJSON requires two positions, even at repeated waypoints.
        if len(line) == 1 and meters == 0:
            line.append(line[0].copy())
        if len(line) < 2:
            raise ValueError("Each moving leg must have at least two positions")
        length = math.fsum(geographic_miles(a, b) for a, b in pairwise(line))
        # Allow rounding and differing spherical distance models.
        if length > miles * 1.05 + 0.002 or (not length and miles > 0.002):
            raise ValueError("Road distance disagrees with route geometry")
    if any(
        geographic_miles(incoming[-1], outgoing[0]) > LEG_SEAM_TOLERANCE_MILES
        for incoming, outgoing in pairwise(normalized_lines)
    ):
        raise ValueError("Adjacent route legs do not connect")
    geometry = {"type": "MultiLineString", "coordinates": normalized_lines}
    return Route(
        distance_miles, geometry, legs, source, step_miles, country_codes, leg_endpoint_classes
    )


def _steps(leg: dict, edge_count: int, start_index: int = 0, *, indexed: bool = True) -> list[Step]:
    steps = []
    for step in leg.get("steps", []):
        if indexed:
            start, end = step["from_index"], step["to_index"]
        else:
            start, end = step["way_points"]
        if type(start) is not int or type(end) is not int:
            raise ValueError("Invalid route step geometry index")
        start, end = start - start_index, end - start_index
        distance = _distance_miles(step["distance"])
        previous_end = steps[-1][1] if steps else 0
        if not previous_end == start <= end <= edge_count or (start == end and distance):
            raise ValueError("Route steps do not follow leg geometry")
        steps.append((start, end, distance))
    if steps and steps[-1][1] != edge_count:
        raise ValueError("Route steps do not span leg geometry")
    return steps


def _geoapify_route(payload: dict, expected_legs: int) -> Route:
    feature = payload["features"][0]
    geometry, properties = feature["geometry"], feature["properties"]
    if geometry["type"] != "MultiLineString":
        raise ValueError("Expected a GeoJSON MultiLineString")
    lines, legs = geometry["coordinates"], properties["legs"]
    steps = [_steps(leg, len(line) - 1) for line, leg in zip(lines, legs, strict=True)]
    country_codes = properties.get("country_code") or ()
    if isinstance(country_codes, str):
        country_codes = (country_codes,)
    if not isinstance(country_codes, (list, tuple)) or any(
        not isinstance(country, str) or len(country) != 2 for country in country_codes
    ):
        raise ValueError("Invalid route country code")
    return _build_route(
        lines,
        [leg["distance"] for leg in legs],
        properties["distance"],
        "geoapify",
        steps,
        tuple(country_codes),
        expected_legs,
        [_geoapify_endpoint_classes(leg, line, spans) for leg, line, spans in zip(legs, lines, steps)],
    )


def _terminal_edge_indices(line: list[list[float]]) -> tuple[int, int] | None:
    from .geo import distance_miles as geographic_miles

    edges = range(len(line) - 1)
    first = next(
        (index for index in edges if geographic_miles(line[index][:2], line[index + 1][:2]) > 1e-10),
        None,
    )
    if first is None:
        return None
    last = next(
        index for index in reversed(edges)
        if geographic_miles(line[index][:2], line[index + 1][:2]) > 1e-10
    )
    return first, last


def _geoapify_endpoint_classes(
    leg: dict, line: list[list[float]], spans: list[Step]
) -> tuple[str | None, str | None]:
    terminals = _terminal_edge_indices(line)
    classes = [None, None]
    for step, (start, end, distance) in zip(leg.get("steps", []), spans, strict=True):
        road_class = step.get("road_class")
        if road_class is not None and not isinstance(road_class, str):
            raise ValueError("Invalid route step road class")
        if terminals and distance:
            for index, edge in enumerate(terminals):
                if start <= edge < end:
                    classes[index] = "ferry" if step.get("ferry") is True else road_class
    return classes[0], classes[1]


def _ors_road_ranges(extra: dict, edge_count: int) -> list[tuple[int, int, int]]:
    ranges = []
    for start, end, value in extra.get("values", []):
        if (
            any(type(number) is not int for number in (start, end, value))
            or not 0 <= start <= end <= edge_count
            or value < 0
        ):
            raise ValueError("Invalid road metadata for route geometry")
        ranges.append((start, end, value))
    return ranges


def _ors_road_class(categories, waytypes, edge: int) -> str | None:
    flags = [category for start, end, category in categories if start <= edge < end]
    if any(category & 1 for category in flags):
        return "motorway"
    if any(category & 8 for category in flags):
        return "ferry"
    types = {waytype for start, end, waytype in waytypes if start <= edge < end}
    if len(types) != 1:
        return None
    return {1: "highway_or_primary", 2: "secondary", 3: "service_other"}.get(types.pop())


def _ors_route(payload: dict, expected_legs: int) -> Route:
    feature = payload["features"][0]
    geometry, properties = feature["geometry"], feature["properties"]
    if geometry["type"] != "LineString":
        raise ValueError("Expected a GeoJSON LineString")
    coordinates = geometry["coordinates"]
    waypoint_indices = properties["way_points"]
    if (
        len(waypoint_indices) != expected_legs + 1
        or any(type(index) is not int for index in waypoint_indices)
        or waypoint_indices[0] != 0
        or waypoint_indices[-1] != len(coordinates) - 1
        or waypoint_indices != sorted(waypoint_indices)
    ):
        raise ValueError("Invalid waypoint indices")
    ranges = list(zip(waypoint_indices, waypoint_indices[1:]))
    lines = [coordinates[start : finish + 1] for start, finish in ranges]
    legs = properties["segments"]
    extras = properties.get("extras", {})
    edge_count = len(coordinates) - 1
    categories = _ors_road_ranges(extras.get("waycategory", {}), edge_count)
    waytypes = _ors_road_ranges(extras.get("waytypes") or extras.get("waytype", {}), edge_count)
    endpoint_classes = []
    for line, (start, _) in zip(lines, ranges, strict=True):
        terminal_edges = _terminal_edge_indices(line)
        if terminal_edges is None:
            endpoint_classes.append((None, None))
        else:
            first, last = terminal_edges
            endpoint_classes.append(
                (
                    _ors_road_class(categories, waytypes, start + first),
                    _ors_road_class(categories, waytypes, start + last),
                )
            )
    return _build_route(
        lines,
        [leg["distance"] for leg in legs],
        properties["summary"]["distance"],
        "openrouteservice",
        [_steps(leg, finish - start, start, indexed=False) for (start, finish), leg in zip(ranges, legs)],
        (),
        expected_legs,
        endpoint_classes,
    )


class _HttpRouter:
    def __init__(self, key: str, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        self.key = key
        self.timeout = timeout
        self.calls = 0

    def _direction(self, request: Request, parse, expected_legs: int) -> Route:
        if self.calls >= MAX_PROVIDER_CALLS:
            raise ProviderFailure("call_budget_exhausted", self.calls)
        self.calls += 1
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("Oversized directions response")
            payload = json.loads(body)
            if isinstance(payload, dict) and payload.get("features") == []:
                raise ProviderFailure("no_route", self.calls)
            return parse(payload, expected_legs)
        except HTTPError as exc:
            reason = {
                400: "no_route",
                401: "authentication",
                403: "authentication",
                404: "no_route",
                408: "timeout",
                422: "no_route",
                429: "rate_limited",
                504: "timeout",
            }.get(exc.code, "provider_failure")
            exc.close()
            raise ProviderFailure(reason, self.calls) from None
        except TimeoutError:
            raise ProviderFailure("timeout", self.calls) from None
        except URLError as exc:
            reason = "timeout" if isinstance(exc.reason, TimeoutError) else "provider_failure"
            raise ProviderFailure(reason, self.calls) from None
        except (HTTPException, OSError):
            raise ProviderFailure("provider_failure", self.calls) from None
        except (ValueError, TypeError, KeyError, IndexError, OverflowError, AttributeError, RecursionError):
            raise ProviderFailure("invalid_response", self.calls) from None


class GeoapifyAdapter(_HttpRouter):
    def route(self, points: list[Coordinate]) -> Route:
        params = {
            "waypoints": "|".join(f"{lat:.7f},{lon:.7f}" for lon, lat in points),
            "mode": "drive",
            "units": "metric",
            "format": "geojson",
            "details": "admin_areas",
            "apiKey": self.key,
        }
        if len(points) > 2:
            params["details"] = "admin_areas,route_details"
            params["intermediate_waypoint_mode"] = "through_stop"
        request = Request(
            f"https://api.geoapify.com/v1/routing?{urlencode(params)}",
            headers={"Accept": "application/geo+json, application/json"},
        )
        return self._direction(request, _geoapify_route, len(points) - 1)


class OpenRouteServiceAdapter(_HttpRouter):
    def route(self, points: list[Coordinate]) -> Route:
        payload = {"coordinates": points, "units": "m"}
        if len(points) > 2:
            payload["extra_info"] = ["waycategory", "waytype"]
        request = Request(
            "https://api.heigit.org/openrouteservice/v2/directions/driving-car/geojson",
            data=json.dumps(payload).encode(),
            headers={
                "Accept": "application/geo+json, application/json",
                "Authorization": self.key,
                "Content-Type": "application/json",
            },
        )
        return self._direction(request, _ors_route, len(points) - 1)


def get_router() -> Router:
    """Create a request-scoped router. Every attempted request consumes budget."""
    if geoapify_key := os.getenv("GEOAPIFY_API_KEY", "").strip():
        return GeoapifyAdapter(geoapify_key)
    if ors_key := os.getenv("ORS_API_KEY", "").strip():
        return OpenRouteServiceAdapter(ors_key)
    raise ProviderFailure("not_configured", 0)
