"""Capture a reproducible corridor coverage gap using one OSRM route request.

Run `python -m scripts.capture_gap_demo` after importing the assessment data.
The existing fixture is retained if the current catalog can bridge the route.
"""

import json
import os
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
from itertools import pairwise
from time import perf_counter

import django

from fuel.geo import RouteProjector
from fuel.optimizer import FuelCandidate, InfeasibleFuelPlan, optimize_fuel
from scripts.capture_road_demo import ROOT, _directions, _route_data

START = "Los Angeles, CA"
FINISH = "Seattle, WA"
DESTINATION = ROOT / "data" / "fixtures" / "gap.json"


def capture():
    from fuel.locations import resolve_location
    from fuel.models import Station
    from fuel.service import CORRIDOR_MILES

    fields = (
        "opis_id", "name", "price", "longitude", "latitude",
        "coordinate_source", "source_id", "price_conflict",
    )
    catalog = list(Station.objects.filter(eligible=True, coordinate_kind="station").values(*fields))
    if not catalog:
        raise ValueError("Import the assessment stations before checking the recorded route")

    points = [resolve_location(START).point, resolve_location(FINISH).point]
    requested_at = perf_counter()
    payload = _directions(points)
    directions_ms = round((perf_counter() - requested_at) * 1000, 1)
    route = _route_data(payload, points)
    projector = RouteProjector(route, search_radius_miles=CORRIDOR_MILES)
    route_miles = Decimal(str(route.distance_miles))
    candidates = []
    for station in catalog:
        if projection := projector.project(station["longitude"], station["latitude"]):
            milepost = min(route.distance_miles, max(0, projection.mile))
            candidate = FuelCandidate(
                str(station["opis_id"]), Decimal(str(milepost)), station["price"]
            )
            candidates.append((candidate, station))
    candidates.sort(key=lambda pair: (pair[0].milepost, pair[0].price_per_gallon, pair[0].station_id))
    # The optimizer treats the destination as terminal, even if a station projects there.
    mileposts = [Decimal(0), *(c.milepost for c, _ in candidates if c.milepost < route_miles), route_miles]
    largest_gap = max(end - start for start, end in pairwise(mileposts))
    try:
        optimize_fuel(route_miles, [candidate for candidate, _ in candidates])
    except InfeasibleFuelPlan as gap:
        coverage = {
            "eligible_catalog_stations": len(catalog),
            "eligible_corridor_stations": len(candidates),
            "corridor_miles": CORRIDOR_MILES,
            "first_blocking_from_road_mile": round(float(gap.from_mile), 6),
            "first_blocking_to_road_mile": round(float(gap.to_mile), 6),
            "first_blocking_from_opis_id": gap.from_station_id,
            "first_blocking_to_opis_id": gap.to_station_id,
            "largest_gap_miles": round(float(largest_gap), 6),
            "available_range_miles": float(gap.available_miles),
        }
    else:
        raise ValueError("The current assessment catalog can bridge this route. Fixture unchanged.")
    return {
        "id": "gap",
        "title": "Los Angeles to Seattle coverage gap",
        "start": START,
        "finish": FINISH,
        "description": "Recorded base route with a gap between eligible assessment stations in the route corridor.",
        "provenance": {
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "routing_source": "OSRM public demo server using OpenStreetMap roads",
            "attribution": "© OpenStreetMap contributors",
            "attribution_url": "https://www.openstreetmap.org/copyright",
            "capture_osrm_directions_requests": 1,
            "capture_directions_elapsed_ms": directions_ms,
            "coverage": coverage,
            "scope": "One recorded route and eligible matched stations from the supplied assessment snapshot.",
        },
        "stations": [station for _, station in candidates],
        "routes": [{"points": points, "route": asdict(route)}],
    }


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    django.setup()
    fixture = capture()
    DESTINATION.parent.mkdir(parents=True, exist_ok=True)
    pending = DESTINATION.with_suffix(".tmp")
    pending.write_text(json.dumps(fixture, default=str, ensure_ascii=False, separators=(",", ":")) + "\n")
    pending.replace(DESTINATION)
    print(json.dumps(fixture["provenance"], ensure_ascii=False))


if __name__ == "__main__":
    main()
