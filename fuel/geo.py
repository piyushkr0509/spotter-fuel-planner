"""Project station coordinates onto a road route and verify waypoint snaps."""

import math
from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise

from .routing import Coordinate, Route, Step

EARTH_RADIUS_MILES = 3958.7613
MILES_PER_DEGREE = math.radians(1) * EARTH_RADIUS_MILES
GRID_DEGREES = 0.25
LONGITUDE_CELLS = int(360 / GRID_DEGREES)
MAX_FINE_CELLS_PER_SEGMENT = 32
LOCAL_ROAD_CLASSES = frozenset(
    {"primary", "secondary", "tertiary", "unclassified", "residential", "service_other", "service"}
)


@dataclass(frozen=True)
class Projection:
    mile: float
    offset_miles: float


@dataclass(frozen=True)
class _Segment:
    start: Coordinate
    end: Coordinate
    start_mile: float
    road_miles: float


def _longitude_delta(longitude: float, reference: float) -> float:
    return (longitude - reference + 180) % 360 - 180


def distance_miles(point_a: Coordinate, point_b: Coordinate) -> float:
    """Great-circle distance between GeoJSON positions."""
    lon_a, lat_a = point_a
    lon_b, lat_b = point_b
    dlat = math.radians(lat_b - lat_a)
    dlon = math.radians(_longitude_delta(lon_b, lon_a))
    value = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat_a)) * math.cos(math.radians(lat_b)) * math.sin(dlon / 2) ** 2
    )
    return 2 * EARTH_RADIUS_MILES * math.asin(math.sqrt(min(1, max(0, value))))


def _route_lines(route: Route) -> list[list[Coordinate]]:
    coordinates = route.geometry["coordinates"]
    if route.geometry["type"] == "LineString":
        return [coordinates]
    if route.geometry["type"] == "MultiLineString":
        return coordinates
    raise ValueError("Expected a LineString or MultiLineString geometry")


def _road_weights(lengths: list[float], steps: list[Step]) -> list[float]:
    """Spread provider step distances over the geometry edges inside each step."""
    if not steps:
        return lengths
    weights = []
    for start, end, miles in steps:
        if start == end and miles == 0:
            continue
        if start != len(weights) or not start < end <= len(lengths):
            return lengths
        span = lengths[start:end]
        total = math.fsum(span)
        if total:
            weights.extend(miles * length / total for length in span)
        elif miles:
            return lengths
        else:
            weights.extend([0.0] * len(span))
    return weights if len(weights) == len(lengths) and any(weights) else lengths


def _segments(route: Route) -> list[_Segment]:
    segments = []
    leg_start = 0.0
    for leg_index, (line, leg_miles) in enumerate(
        zip(_route_lines(route), route.leg_miles, strict=True)
    ):
        edges = list(pairwise(line))
        lengths = [distance_miles(start, end) for start, end in edges]
        steps = route.step_miles[leg_index] if route.step_miles else []
        weights = _road_weights(lengths, steps)
        total_weight = math.fsum(weights)
        mile = leg_start
        for (start, end), length, weight in zip(edges, lengths, weights, strict=True):
            if length == 0:
                continue
            road_miles = leg_miles * weight / total_weight
            segments.append(_Segment(start, end, mile, road_miles))
            mile += road_miles
        leg_start += leg_miles
    return segments


def _cell_range(start: float, end: float) -> range:
    first, last = sorted((math.floor(start / GRID_DEGREES), math.floor(end / GRID_DEGREES)))
    return range(first, last + 1)


def _project(
    segment: _Segment, longitude: float, latitude: float, x_scale: float
) -> Projection:
    lon_a, lat_a = segment.start
    lon_b, lat_b = segment.end
    span = _longitude_delta(lon_b, lon_a)
    dx = span * x_scale
    # Wrap around the segment midpoint so the far endpoint stays in the
    # correct longitude frame on almost half-world sparse segments.
    ax = _longitude_delta(lon_a + span / 2, longitude) * x_scale - dx / 2
    ay = (lat_a - latitude) * MILES_PER_DEGREE
    dy = (lat_b - lat_a) * MILES_PER_DEGREE
    length_squared = dx * dx + dy * dy
    fraction = 0.0
    if length_squared:
        fraction = max(0.0, min(1.0, -(ax * dx + ay * dy) / length_squared))
    return Projection(
        segment.start_mile + fraction * segment.road_miles,
        math.hypot(ax + fraction * dx, ay + fraction * dy),
    )


class RouteProjector:
    """Find nearby segments using a local grid, then estimate station road mileposts."""

    def __init__(self, route: Route, search_radius_miles: float = 5.0):
        self.segments = _segments(route)
        self.radius = search_radius_miles
        self.grid = defaultdict(list)
        self.sparse_grid = defaultdict(list)
        for index, segment in enumerate(self.segments):
            lon_a, lat_a = segment.start
            lon_b, lat_b = segment.end
            lon_b = lon_a + _longitude_delta(lon_b, lon_a)
            columns = _cell_range(lon_a, lon_b)
            rows = _cell_range(lat_a, lat_b)
            if len(columns) * len(rows) > MAX_FINE_CELLS_PER_SEGMENT:
                # Sparse shapes can span a continental bounding box in a single edge.
                # Index that edge by latitude only to keep its grid footprint bounded.
                for row in rows:
                    self.sparse_grid[row].append(index)
            else:
                for column in columns:
                    for row in rows:
                        self.grid[column % LONGITUDE_CELLS, row].append(index)

    def project(self, longitude: float, latitude: float) -> Projection | None:
        x_scale = MILES_PER_DEGREE * max(1e-6, math.cos(math.radians(latitude)))
        dx = min(180, self.radius / x_scale)
        dy = self.radius / MILES_PER_DEGREE
        rows = _cell_range(latitude - dy, latitude + dy)
        indices = {
            index
            for x in _cell_range(longitude - dx, longitude + dx)
            for y in rows
            for index in self.grid.get((x % LONGITUDE_CELLS, y), ())
        }
        indices.update(index for row in rows for index in self.sparse_grid.get(row, ()))
        projected = (
            _project(self.segments[index], longitude, latitude, x_scale) for index in indices
        )
        nearest = min(projected, key=lambda point: (point.offset_miles, point.mile), default=None)
        if nearest and nearest.offset_miles <= self.radius:
            return nearest
        return None


def waypoint_snap_offsets(route: Route, points: list[Coordinate]) -> list[float]:
    """Compare each pin with all incident leg endpoints, using the farthest displacement."""
    lines = _route_lines(route)
    if not lines or len(lines) + 1 != len(points):
        raise ValueError("Route legs and waypoints do not match")
    offsets = [distance_miles(points[0], lines[0][0])]
    for point, incoming, outgoing in zip(points[1:-1], lines[:-1], lines[1:], strict=True):
        offsets.append(max(distance_miles(point, incoming[-1]), distance_miles(point, outgoing[0])))
    offsets.append(distance_miles(points[-1], lines[-1][-1]))
    return offsets


def route_station_access(
    route: Route, intermediate_points: list[Coordinate], max_offset_miles: float = 0.05
) -> list[bool]:
    """Verify access roads, including when a trip begins at the first station."""
    lines = _route_lines(route)
    classes = route.leg_endpoint_classes
    if len(lines) != len(intermediate_points) + 1:
        raise ValueError("Route legs and station waypoints do not match")
    if not classes or len(classes) != len(lines):
        return [False] * len(intermediate_points)

    # Endpoint tolerances constrain snapping to the geocoded access point. A
    # driving route and road class cannot establish private forecourt access.
    offsets = waypoint_snap_offsets(route, [lines[0][0], *intermediate_points, lines[-1][-1]])
    access = []
    for index, (offset, incoming, outgoing) in enumerate(
        zip(offsets[1:-1], classes[:-1], classes[1:], strict=True)
    ):
        starts_at_station = index == 0 and route.leg_miles[0] == 0 and incoming[1] is None
        access.append(
            offset <= max_offset_miles
            and (incoming[1] in LOCAL_ROAD_CLASSES or starts_at_station)
            and outgoing[0] in LOCAL_ROAD_CLASSES
        )
    return access
