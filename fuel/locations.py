"""Resolve U.S. endpoints locally without spending a provider request."""

import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / 'data'


@dataclass(frozen=True)
class Location:
    label: str
    longitude: float
    latitude: float

    @property
    def point(self):
        return (self.longitude, self.latitude)


def _in_ring(x, y, ring):
    inside = False
    for a, b in zip(ring, ring[1:] + ring[:1]):
        if (a[1] > y) != (b[1] > y):
            crossing = (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]
            if x < crossing:
                inside = not inside
    return inside


@lru_cache(maxsize=1)
def state_boundaries():
    return json.loads((DATA / 'us_states.geojson').read_text())


@lru_cache(maxsize=1)
def state_polygons():
    polygons_with_bounds = []
    for feature in state_boundaries()['features']:
        geometry = feature['geometry']
        polygons = geometry['coordinates'] if geometry['type'] == 'MultiPolygon' else [geometry['coordinates']]
        for polygon in polygons:
            outer = polygon[0]
            bounds = (min(point[0] for point in outer), min(point[1] for point in outer),
                      max(point[0] for point in outer), max(point[1] for point in outer))
            polygons_with_bounds.append((bounds, polygon))
    return polygons_with_bounds


def is_us_point(longitude, latitude):
    for (west, south, east, north), polygon in state_polygons():
        if west <= longitude <= east and south <= latitude <= north:
            if _in_ring(longitude, latitude, polygon[0]) and not any(
                _in_ring(longitude, latitude, hole) for hole in polygon[1:]
            ):
                return True
    return False


def _normalize(name):
    return re.sub(r'\s+', ' ', name.strip()).casefold()


@lru_cache(maxsize=1)
def city_index():
    index = {}
    for row in json.loads((DATA / 'cities.json').read_text()):
        index.setdefault((_normalize(row['name']), row['state'].upper()), []).append(row)
    return index


def resolve_location(value):
    if isinstance(value, str):
        parts = value.rsplit(',', 1)
        if len(parts) != 2:
            raise ValueError('Use City, ST or an object with latitude and longitude.')
        name, state = parts[0].strip(), parts[1].strip().upper()
        matches = city_index().get((_normalize(name), state), [])
        if len(matches) != 1:
            raise ValueError('City lookup must resolve exactly once. Use coordinates for an unknown or ambiguous city.')
        city = matches[0]
        return Location(f'{name}, {state}', city['longitude'], city['latitude'])
    if not isinstance(value, dict) or set(value) != {'latitude', 'longitude'}:
        raise ValueError('Coordinates require exactly latitude and longitude.')
    if any(isinstance(value[key], bool) or not isinstance(value[key], (float, int, Decimal)) for key in value):
        raise ValueError('Coordinates must be finite numbers.')
    if any(isinstance(coordinate, Decimal) and not coordinate.is_finite() for coordinate in value.values()):
        raise ValueError('Coordinates must be finite numbers.')
    if not (-90 <= value['latitude'] <= 90 and -180 <= value['longitude'] <= 180):
        raise ValueError('Coordinates must be within latitude/longitude bounds.')
    latitude, longitude = float(value['latitude']), float(value['longitude'])
    if not all(map(math.isfinite, (latitude, longitude))) or not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError('Coordinates must be finite and within latitude/longitude bounds.')
    if not is_us_point(longitude, latitude):
        raise ValueError('Both endpoints must be within the United States.')
    return Location(f'{latitude:.5f}, {longitude:.5f}', longitude, latitude)
