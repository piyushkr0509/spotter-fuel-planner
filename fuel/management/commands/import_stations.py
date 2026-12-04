import csv
import json
import re
import stat
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from statistics import median

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from fuel.locations import _in_ring, state_boundaries
from fuel.models import Station


US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DC DE FL GA HI IA ID IL IN KS KY LA MA MD ME MI MN MO MS MT NC ND NE "
    "NH NJ NM NV NY OH OK OR PA RI SC SD TN TX UT VA VT WA WI WV WY".split()
)
REQUIRED_COLUMNS = {
    "OPIS Truckstop ID", "Truckstop Name", "Address", "City", "State", "Retail Price"
}
MAX_OPIS_ID = 2**63 - 1
PRICE_PRECISION = Decimal("0.000000001")
PRICE_UPPER_BOUND = Decimal("1000000000")
PRICE_LOCATION_FIELDS = {
    "Truckstop Name": "name", "Address": "address", "City": "city",
}
SQLITE_PRICE_CONTEXT = Context(prec=15)


@dataclass(frozen=True)
class PriceRow:
    name: str
    address: str
    city: str
    state: str
    price: Decimal

    @property
    def identity(self):
        return self.address.casefold(), self.city.casefold(), self.state


def normalize_opis_id(value):
    text = str(value).strip().lstrip("0")
    if not re.fullmatch(r"[0-9]+", text):
        raise ValueError("OPIS ID must be a positive integer")
    if len(text) > len(str(MAX_OPIS_ID)):
        raise ValueError("OPIS ID outside the valid range")
    number = int(text)
    if not 0 < number <= MAX_OPIS_ID:
        raise ValueError("OPIS ID outside the valid range")
    return number


def normalize_city(text):
    return "".join(character for character in text.casefold() if character.isalnum())


def station_source_key(record):
    source, identifier = record["coordinate_source"], record["source_id"]
    dataset, separator, ref = identifier.rpartition("/")
    if source == "alltheplaces" and separator and re.fullmatch(r"[0-9]+", ref):
        identifier = f"{dataset}/{ref.lstrip('0') or '0'}"
    return source, identifier


@lru_cache(maxsize=1)
def state_polygons():
    by_state = {}
    for feature in state_boundaries()["features"]:
        geometry = feature["geometry"]
        coordinates = geometry["coordinates"]
        by_state[feature["id"]] = coordinates if geometry["type"] == "MultiPolygon" else [coordinates]
    return by_state


def is_point_in_state(state, longitude, latitude):
    return any(
        _in_ring(longitude, latitude, polygon[0])
        and not any(_in_ring(longitude, latitude, hole) for hole in polygon[1:])
        for polygon in state_polygons().get(state, ())
    )


def unique_json_object(pairs):
    parsed = {}
    for key, value in pairs:
        if key in parsed:
            raise ValueError("duplicate JSON object key")
        key.encode("utf-8")
        if isinstance(value, str):
            value.encode("utf-8")
        parsed[key] = value
    return parsed


def write_snapshot(path, text):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as target:
            temporary = Path(target.name)
            target.write(text)
        try:
            existing_permissions = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            pass
        else:
            temporary.chmod(existing_permissions)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def read_price_rows(path):
    groups = defaultdict(list)
    out_of_country = invalid = 0
    try:
        with path.open(encoding="utf-8-sig", newline="") as source:
            records = csv.DictReader(source, strict=True)
            if missing := REQUIRED_COLUMNS.difference(records.fieldnames or []):
                raise CommandError(f"Missing price CSV columns: {', '.join(sorted(missing))}")
            if len(set(records.fieldnames)) != len(records.fieldnames):
                raise CommandError("Price CSV repeats column names. The existing catalog was preserved.")
            for record in records:
                if None in record or any(record[field] is None for field in REQUIRED_COLUMNS):
                    raise CommandError(f"Price CSV has a malformed row at line {records.line_num}.")
                state = (record["State"] or "").strip().upper()
                if state not in US_STATES:
                    out_of_country += 1
                    continue
                try:
                    opis_id = normalize_opis_id(record["OPIS Truckstop ID"])
                    price = Decimal((record["Retail Price"] or "").strip())
                    if not price.is_finite() or not 0 < price.quantize(PRICE_PRECISION) < PRICE_UPPER_BOUND:
                        raise ValueError("Retail price outside the valid range")
                except (ValueError, InvalidOperation):
                    invalid += 1
                    continue
                location = {field: " ".join(record[column].split()) for column, field in PRICE_LOCATION_FIELDS.items()}
                if any(not text or len(text) > Station._meta.get_field(field).max_length for field, text in location.items()):
                    invalid += 1
                    continue
                groups[opis_id].append(PriceRow(**location, state=state, price=price))
    except (OSError, UnicodeError, csv.Error) as exc:
        raise CommandError(f"Cannot read price CSV {path}: {exc}") from exc
    if not groups:
        raise CommandError("Price CSV has no valid US stations. The existing catalog was preserved.")
    return groups, out_of_country, invalid


def read_matches(path):
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_json_object)
        if type(catalog["version"]) is not int or catalog["version"] != 1 or not isinstance(catalog["matches"], list):
            raise ValueError("expected a version 1 matches list")
        matches = {}
        for record in catalog["matches"]:
            opis_id = normalize_opis_id(record["opis_id"])
            if opis_id in matches:
                raise ValueError(f"duplicate station coordinate record for {opis_id}")
            kind = record["coordinate_kind"]
            if kind not in Station.CoordinateKind.values:
                raise ValueError(f"unknown coordinate kind for {opis_id}")
            if kind == Station.CoordinateKind.STATION:
                if any(isinstance(record[key], bool) for key in ("latitude", "longitude")):
                    raise ValueError(f"invalid station coordinates for {opis_id}")
                latitude, longitude = float(record["latitude"]), float(record["longitude"])
                if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                    raise ValueError(f"invalid station coordinates for {opis_id}")
                fields = ("city", "state", "coordinate_source", "source_id")
                if not all(
                    isinstance(record[key], str) and record[key].strip()
                    and len(record[key]) <= Station._meta.get_field(key).max_length for key in fields
                ):
                    raise ValueError(f"missing station identity or provenance for {opis_id}")
                record = {**record, "latitude": latitude, "longitude": longitude,
                          **{key: record[key].strip() for key in fields}}
            matches[opis_id] = record
        station_by_source = defaultdict(list)
        for opis_id, record in matches.items():
            if record["coordinate_kind"] == Station.CoordinateKind.STATION:
                station_by_source[station_source_key(record)].append(opis_id)
        for ids in station_by_source.values():
            if len(ids) > 1:
                for opis_id in ids:
                    matches[opis_id] = {"coordinate_kind": Station.CoordinateKind.AMBIGUOUS}
        return matches
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
        raise CommandError(f"Cannot read station coordinates {path}: {exc}") from exc


def build_station(opis_id, rows, match):
    row = min(rows, key=lambda item: (item.name, item.address, item.city, item.state))
    prices = set(item.price for item in rows)
    station = Station(
        opis_id=opis_id, name=row.name, address=row.address, city=row.city, state=row.state,
        price=median(prices).quantize(PRICE_PRECISION), price_conflict=len(prices) > 1,
    )
    if len({item.identity for item in rows}) > 1:
        station.coordinate_kind = Station.CoordinateKind.AMBIGUOUS
        return station
    if not match:
        return station
    station.coordinate_kind = match["coordinate_kind"]
    if station.coordinate_kind != Station.CoordinateKind.STATION:
        return station
    if (
        match["state"] != row.state or normalize_city(match["city"]) != normalize_city(row.city)
        or not is_point_in_state(row.state, match["longitude"], match["latitude"])
    ):
        station.coordinate_kind = Station.CoordinateKind.AMBIGUOUS
        return station
    station.latitude = match["latitude"]
    station.longitude = match["longitude"]
    station.coordinate_source = match["coordinate_source"]
    station.source_id = match["source_id"]
    station.eligible = True
    return station


class Command(BaseCommand):
    help = "Replace the station catalog from the evaluation price CSV and offline coordinate matches."

    def add_arguments(self, parser):
        parser.add_argument("csv_path", type=Path)
        parser.add_argument("--matches", type=Path, default=settings.BASE_DIR / "data/station_matches.json")

    def handle(self, *args, **options):
        groups, out_of_country, invalid = read_price_rows(Path(options["csv_path"]))
        matches = read_matches(Path(options["matches"]))
        stations = [build_station(opis_id, rows, matches.get(opis_id)) for opis_id, rows in groups.items()]
        if connection.vendor == "sqlite":
            # Django's SQLite DecimalField read converter preserves 15 significant digits.
            for station in stations:
                if SQLITE_PRICE_CONTEXT.create_decimal_from_float(float(station.price)) != station.price:
                    raise CommandError(f"SQLite cannot preserve the retail price precision for station {station.opis_id}.")
        with transaction.atomic():
            Station.objects.all().delete()
            Station.objects.bulk_create(stations)
        self.stdout.write(self.style.SUCCESS(
            f"Imported {len(stations)} US stations, {sum(item.eligible for item in stations)} eligible, "
            f"{sum(item.price_conflict for item in stations)} price conflicts, {out_of_country} non-US rows "
            f"and {invalid} invalid US rows skipped."
        ))
