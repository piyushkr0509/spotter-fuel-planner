"""Refresh the Chicago–Denver demo after importing the assessment's station data.

Run with `python -m scripts.capture_road_demo`. The default capture makes two
OSRM directions requests and reads two small OSM extracts for road-class evidence.
`--raw-dir` reprocesses local base.json, via.json, osm-50.json and osm-323.json
without any network traffic.
"""

import argparse
import json
import math
import os
import subprocess
import time
from dataclasses import asdict
from datetime import datetime, timezone
from itertools import pairwise
from pathlib import Path

import django

from fuel.geo import RouteProjector, distance_miles, route_station_access
from fuel.routing import METERS_PER_MILE, Route

OSRM = "https://router.project-osrm.org"
OSM = "https://api.openstreetmap.org"
OSRM_OPTIONS = "geometries=geojson&overview=full&steps=true&annotations=nodes&generate_hints=false"
ROOT = Path(__file__).resolve().parents[1]
DESTINATION = ROOT / "data" / "fixtures" / "chicago-denver.json"
START = "Chicago, IL"
FINISH = "Denver, CO"
STATION_IDS = (50, 323)


def _fetch(url):
    response = subprocess.check_output(
        [
            "curl", "--silent", "--show-error", "--fail-with-body", "--compressed",
            "--max-time", "40", "--user-agent", "Spotter-Take-Home-Route-Fixture/1.0",
            url,
        ]
    )
    return json.loads(response)


def _directions(points, *, via=False):
    coordinates = ";".join(f"{longitude:.6f},{latitude:.6f}" for longitude, latitude in points)
    options = OSRM_OPTIONS + ("&continue_straight=false" if via else "")
    return _fetch(f"{OSRM}/route/v1/driving/{coordinates}?{options}")


def _local_osm_map(longitude, latitude):
    bbox = f"{longitude - 0.002},{latitude - 0.0015},{longitude + 0.002},{latitude + 0.0015}"
    return _fetch(f"{OSM}/api/0.6/map.json?bbox={bbox}")


def _route_data(payload, points):
    if payload["code"] != "Ok" or len(payload["waypoints"]) != len(points):
        raise ValueError("OSRM did not return the requested waypoint itinerary")
    for waypoint, point in zip(payload["waypoints"], points, strict=True):
        snap_meters = distance_miles(waypoint["location"], point) * METERS_PER_MILE
        if not math.isclose(snap_meters, waypoint["distance"], abs_tol=1):
            raise ValueError("Captured OSRM waypoint does not match the requested point")
    lines, distances, steps = [], [], []
    for leg in payload["routes"][0]["legs"]:
        leg_line, leg_steps = [], []
        for step in leg["steps"]:
            coordinates = step["geometry"]["coordinates"]
            if not leg_line:
                leg_line.append(coordinates[0])
            if leg_line[-1] != coordinates[0]:
                raise ValueError("OSRM steps do not form a continuous leg")
            start_index = len(leg_line) - 1
            leg_line.extend(coordinates[1:])
            leg_steps.append((start_index, len(leg_line) - 1, step["distance"] / METERS_PER_MILE))
        lines.append(leg_line)
        distances.append(leg["distance"] / METERS_PER_MILE)
        steps.append(leg_steps)
    if len(lines) != len(points) - 1 or any(len(line) < 2 for line in lines):
        raise ValueError("OSRM leg count or geometry is invalid")
    return Route(
        math.fsum(distances), {"type": "MultiLineString", "coordinates": lines},
        distances, "osrm_recorded", steps,
    )


def _road_evidence(road_map, edge):
    """Confirm both ends and the midpoint of the terminal OSRM edge on a mapped way."""
    nodes = {
        item["id"]: (item["lon"], item["lat"])
        for item in road_map["elements"]
        if item["type"] == "node"
    }
    midpoint = [(edge[0][axis] + edge[1][axis]) / 2 for axis in (0, 1)]
    matches = []
    for way in road_map["elements"]:
        highway = way.get("tags", {}).get("highway")
        if way["type"] != "way" or not highway:
            continue
        coordinates = [nodes[node] for node in way["nodes"]]
        miles = sum(distance_miles(a, b) for a, b in pairwise(coordinates))
        if not miles:
            continue
        route = Route(miles, {"type": "LineString", "coordinates": coordinates}, [miles], "osm")
        projector = RouteProjector(route, search_radius_miles=2 / METERS_PER_MILE)
        projections = [projector.project(*point) for point in [*edge, midpoint]]
        if all(projections):
            offset_meters = max(projection.offset_miles for projection in projections) * METERS_PER_MILE
            matches.append((offset_meters, way["id"], highway, way["version"]))
    if not matches:
        raise ValueError("No OSM highway way matches the routed station edge within 2 meters")
    offset_meters, way_id, highway, version = min(matches)
    if highway != "service":
        raise ValueError(f"Routed station edge matched OSM way {way_id} with highway={highway}")
    return {
        "osm_way_id": way_id,
        "osm_way_version": version,
        "highway": highway,
        "maximum_geometry_offset_meters": round(offset_meters, 3),
    }


def _terminal_edge(line, *, incoming):
    edges = [(start, end) for start, end in pairwise(line) if start != end]
    return edges[-1] if incoming else edges[0]


def capture(raw_dir=None):
    from dataclasses import replace

    from fuel.locations import resolve_location
    from fuel.models import Station

    stations = Station.objects.in_bulk(STATION_IDS)
    if any(station_id not in stations or not stations[station_id].eligible for station_id in STATION_IDS):
        raise ValueError("Import eligible station matches for OPIS IDs 50 and 323 before capturing")
    station_points = [(stations[station_id].longitude, stations[station_id].latitude) for station_id in STATION_IDS]
    base_points = [resolve_location(START).point, resolve_location(FINISH).point]
    via_points = [base_points[0], *station_points, base_points[1]]
    if raw_dir:
        base_payload = json.loads((raw_dir / "base.json").read_bytes())
        via_payload = json.loads((raw_dir / "via.json").read_bytes())
        maps = [json.loads((raw_dir / f"osm-{station_id}.json").read_bytes()) for station_id in STATION_IDS]
        captured_at = datetime.fromtimestamp((raw_dir / "via.json").stat().st_mtime, tz=timezone.utc)
    else:
        base_payload = _directions(base_points)
        time.sleep(1.1)
        via_payload = _directions(via_points, via=True)
        captured_at = datetime.now(timezone.utc)
        maps = [_local_osm_map(*point) for point in station_points]

    base = _route_data(base_payload, base_points)
    via = _route_data(via_payload, via_points)
    lines = via.geometry["coordinates"]
    classes = [[None, None] for _ in lines]
    access = []
    for index, (station_id, road_map) in enumerate(zip(STATION_IDS, maps, strict=True)):
        arrival = _road_evidence(road_map, _terminal_edge(lines[index], incoming=True))
        departure = _road_evidence(road_map, _terminal_edge(lines[index + 1], incoming=False))
        classes[index][1] = arrival["highway"]
        classes[index + 1][0] = departure["highway"]
        access.append({"opis_id": station_id, "arrival": arrival, "departure": departure})
    via = replace(via, leg_endpoint_classes=[tuple(pair) for pair in classes])
    if not all(route_station_access(via, station_points)):
        raise ValueError("A routed waypoint misses its confirmed station access road")

    fields = ("opis_id", "name", "price", "longitude", "latitude", "coordinate_source", "source_id", "price_conflict")
    station_records = list(Station.objects.filter(pk__in=STATION_IDS).order_by("pk").values(*fields))
    return {
        "id": "chicago-denver",
        "title": "Chicago to Denver",
        "start": START,
        "finish": FINISH,
        "description": "Recorded interstate route and two assessment fuel stops with mapped service-road access.",
        "provenance": {
            "recorded_at": captured_at.isoformat(timespec="seconds"),
            "routing_source": "OSRM public demo server using OpenStreetMap roads",
            "attribution": "© OpenStreetMap contributors",
            "attribution_url": "https://www.openstreetmap.org/copyright",
            "capture_osrm_directions_requests": 2,
            "capture_osm_map_extract_requests": 2,
            "station_sample": "Two eligible matches from the assessment fuel-price data",
            "station_access_osm": access,
        },
        "stations": station_records,
        "routes": [{"points": base_points, "route": asdict(base)}, {"points": via_points, "route": asdict(via)}],
    }


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--raw-dir", type=Path, help="Use local capture responses without network calls")
    options = args.parse_args()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    django.setup()
    fixture = capture(options.raw_dir)
    DESTINATION.parent.mkdir(parents=True, exist_ok=True)
    pending = DESTINATION.with_suffix(".tmp")
    pending.write_text(json.dumps(fixture, default=str, ensure_ascii=False, separators=(",", ":")) + "\n")
    pending.replace(DESTINATION)
    print(DESTINATION)


if __name__ == "__main__":
    main()
