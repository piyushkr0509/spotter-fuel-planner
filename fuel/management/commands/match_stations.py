import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from fuel.models import Station

from .import_stations import (
    US_STATES, is_point_in_state, normalize_city, read_price_rows, station_source_key, unique_json_object, write_snapshot,
)


SOURCE_URL = "https://data.alltheplaces.xyz/runs/latest/output/{slug}.geojson"
CHAINS = {
    "loves_us": {"Love's": r"LOVE'?S\b"},
    "pilot_flying_j": {"Pilot": r"PILOT\b", "Flying J": r"FLYING J\b", "ONE9": r"ONE9\b"},
    "travelcenters_of_america_us": {"TA": r"(?:TA|TRAVELCENTERS)\b", "Petro": r"PETRO\b"},
    "kwik_trip": {"Kwik Trip": r"KWIK TRIP\b", "Kwik Star": r"KWIK STAR\b"},
    "speedway_us": {"Speedway": r"SPEEDWAY\b"},
    "maverik": {"Maverik": r"MAVERIK\b"},
    "sheetz": {"Sheetz": r"SHEETZ\b"},
    "thorntons_us": {"Thorntons": r"THORNTON'?S\b"},
    "race_trac_us": {"RaceTrac": r"RACE\s?TRAC\b"},
    "rutters_us": {"Rutter's": r"RUTTER'?S\b"},
    "cefco_us": {"CEFCO": r"CEFCO\b"},
}
STORE_NUMBER = re.compile(r"#\s*([0-9]+)\b")

# The price CSV has no store numbers for these two highway-address records.
# Operator pages identify the properties and their exits. The coordinate source is retained separately.
REVIEWED_SITES = {
    50: {
        "name": "TA COUNCIL BLUFFS TRAVEL CENTER", "city": "Council Bluffs", "state": "IA",
        "address": "I-29 & I-80, EXIT 3", "latitude": 41.2287, "longitude": -95.8536,
        "coordinate_source": "alltheplaces", "source_id": "travelcenters_of_america_us/0066",
        "evidence_url": "https://www.ta-petro.com/location/ia/ta-council-bluffs/",
    },
    323: {
        "name": "SAPP BROS TRAVEL CENTER", "city": "Ogallala", "state": "NE",
        "address": "I-80, EXIT 126", "latitude": 41.11714, "longitude": -101.71319,
        "coordinate_source": "truckstopdirectory",
        "source_id": "https://truckstopdirectory.com/nebraska/ogallala/sapp-bros-travel-center/",
        "evidence_url": "https://www.sappbros.net/location/sapp-bros-ogallala/",
    },
}


def public_site_index(raw_geojson, slug, brands):
    locations = defaultdict(set)
    data = json.loads(raw_geojson, object_pairs_hook=unique_json_object)
    if (
        not isinstance(data, dict) or data.get("type") != "FeatureCollection"
        or not isinstance(data.get("features"), list) or not data["features"]
    ):
        raise ValueError(f"{slug} is not a populated GeoJSON FeatureCollection")
    for feature in data["features"]:
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            raise ValueError(f"invalid feature in {slug}")
        properties = feature["properties"]
        geometry = feature["geometry"]
        if properties is None or geometry is None:
            continue
        if not isinstance(properties, dict) or not isinstance(geometry, dict):
            raise ValueError(f"invalid properties or geometry in {slug}")
        brand = properties.get("brand")
        if not isinstance(brand, str) or brand not in brands:
            continue
        ref = str(properties.get("ref") or "").strip()
        city, state, name, access = (
            properties.get(field) or "" for field in ("addr:city", "addr:state", "name", "access")
        )
        if not all(isinstance(value, str) for value in (city, state, name, access)):
            raise ValueError(f"invalid station identity in {slug}")
        city = normalize_city(city)
        state = state.strip().upper()
        if (
            not re.fullmatch(r"[0-9]+", ref) or not city
            or state not in US_STATES or properties.get("addr:country") != "US"
            or geometry.get("type") != "Point" or access in {"no", "private"}
            or "cardlock" in name.casefold()
        ):
            continue
        point = geometry.get("coordinates")
        if not isinstance(point, list) or len(point) < 2 or any(type(value) not in (int, float) for value in point[:2]):
            raise ValueError(f"invalid coordinates in {slug} store {ref}")
        longitude, latitude = point[:2]
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise ValueError(f"invalid coordinates in {slug} store {ref}")
        if not is_point_in_state(state, longitude, latitude):
            continue
        locations[(brand, int(ref), state, city)].add((latitude, longitude, f"{slug}/{int(ref)}"))
    return locations


def inferred_sites(groups, brands, locations):
    matches = defaultdict(set)
    for opis_id, rows in groups.items():
        if len({row.identity for row in rows}) != 1:
            continue
        for row in rows:
            if not (ref := STORE_NUMBER.search(row.name)):
                continue
            for brand, prefix in brands.items():
                if re.match(prefix, row.name, re.IGNORECASE):
                    matches[opis_id].update(locations.get((
                        brand, int(ref[1]), row.state, normalize_city(row.city),
                    ), ()))
    return matches


def review_matches(groups, candidates):
    matches = {}
    for opis_id, locations in candidates.items():
        if len(locations) > 1:
            matches[opis_id] = {"opis_id": opis_id, "coordinate_kind": Station.CoordinateKind.AMBIGUOUS}
        if len(locations) == 1:
            latitude, longitude, source_id = next(iter(locations))
            row = groups[opis_id][0]
            matches[opis_id] = {
                "opis_id": opis_id, "coordinate_kind": Station.CoordinateKind.STATION,
                "city": row.city, "state": row.state, "latitude": latitude, "longitude": longitude,
                "coordinate_source": "alltheplaces", "source_id": source_id,
            }

    for opis_id, site in REVIEWED_SITES.items():
        rows = groups.get(opis_id, [])
        if not rows or len({row.identity for row in rows}) != 1:
            continue
        if any(
            (row.name.upper(), row.city, row.state, row.address)
            == (site["name"], site["city"], site["state"], site["address"])
            for row in rows
        ):
            evidence = {key: value for key, value in site.items() if key not in {"name", "address"}}
            matches[opis_id] = {
                "opis_id": opis_id, "coordinate_kind": Station.CoordinateKind.STATION, **evidence,
            }

    site_claims = Counter(station_source_key(record) for record in matches.values() if "source_id" in record)
    for opis_id, record in matches.items():
        if "source_id" in record and site_claims[station_source_key(record)] > 1:
            matches[opis_id] = {"opis_id": opis_id, "coordinate_kind": Station.CoordinateKind.AMBIGUOUS}
    return [matches[opis_id] for opis_id in sorted(matches)]


class Command(BaseCommand):
    help = "Match CSV station IDs offline to local All The Places GeoJSON snapshots by brand and store number."

    def add_arguments(self, parser):
        parser.add_argument("csv_path", type=Path)
        parser.add_argument("--source-dir", required=True, type=Path)
        parser.add_argument("--output", type=Path, default=settings.BASE_DIR / "data/station_matches.json")

    def handle(self, *args, **options):
        groups, _, _ = read_price_rows(Path(options["csv_path"]))
        source_dir = Path(options["source_dir"])
        output = Path(options["output"])
        datasets = []
        candidates = defaultdict(set)
        try:
            for slug, brands in CHAINS.items():
                path = source_dir / f"{slug}.geojson"
                if not path.is_file():
                    continue
                raw = path.read_bytes()
                datasets.append({"slug": slug, "url": SOURCE_URL.format(slug=slug),
                                 "sha256": hashlib.sha256(raw).hexdigest(), "license": "CC0-1.0"})
                locations = public_site_index(raw, slug, brands)
                for opis_id, sites in inferred_sites(groups, brands, locations).items():
                    candidates[opis_id].update(sites)
            if not datasets:
                raise ValueError(f"no recognized GeoJSON snapshots found in {source_dir}")
            matches = review_matches(groups, candidates)
            catalog = {"version": 1, "source_datasets": datasets, "matches": matches}
            write_snapshot(output, json.dumps(catalog, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        except (OSError, KeyError, TypeError, ValueError, RecursionError) as exc:
            raise CommandError(f"Cannot generate station matches: {exc}") from exc
        count = Counter(record["coordinate_kind"] for record in matches)
        self.stdout.write(self.style.SUCCESS(
            f"Wrote {count[Station.CoordinateKind.STATION]} station matches and "
            f"{count[Station.CoordinateKind.AMBIGUOUS]} ambiguous records from "
            f"{len(datasets)} datasets to {output}."
        ))
