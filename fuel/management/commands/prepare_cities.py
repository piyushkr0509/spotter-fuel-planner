import csv
import io
import json
import re
import zipfile
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from .import_stations import US_STATES, write_snapshot


PLACE_SUFFIX = re.compile(
    r" (?:city and borough|CDP|city|town|village|borough|municipality|corporation)(?: \(balance\))?$"
)
COMMON_NAMES = {
    ("GA", "Athens-Clarke County unified government (balance)"): "Athens",
    ("GA", "Augusta-Richmond County consolidated government (balance)"): "Augusta",
    ("GA", "Macon-Bibb County consolidated government (balance)"): "Macon",
    ("HI", "Urban Honolulu"): "Honolulu",
    ("KY", "Lexington-Fayette urban county"): "Lexington",
    ("KY", "Louisville/Jefferson County metro government (balance)"): "Louisville",
    ("MT", "Butte-Silver Bow (balance)"): "Butte",
    ("TN", "Nashville-Davidson metropolitan government (balance)"): "Nashville",
}


def load_places(path):
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            files = [name for name in archive.namelist() if name.lower().endswith(".txt")]
            if len(files) != 1:
                raise ValueError("expected exactly one Census places TXT file in the archive")
            text = archive.read(files[0]).decode("utf-8-sig")
    else:
        text = path.read_text(encoding="utf-8-sig")
    delimiter = "|" if "|" in text.partition("\n")[0] else "\t"
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter, strict=True)
    if not reader.fieldnames:
        raise ValueError("empty places file")
    reader.fieldnames = [field.strip() for field in reader.fieldnames]
    required = {"USPS", "NAME", "INTPTLAT", "INTPTLONG"}
    if not required <= set(reader.fieldnames):
        raise ValueError("expected USPS, NAME, INTPTLAT and INTPTLONG fields")
    if len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("duplicate columns in Census places file")
    cities = []
    for row in reader:
        if None in row or any(row[field] is None for field in required):
            raise ValueError(f"malformed place row at line {reader.line_num}")
        state = row["USPS"].strip()
        if state not in US_STATES:
            continue
        census_name = row["NAME"].strip()
        name = PLACE_SUFFIX.sub("", census_name)
        latitude, longitude = float(row["INTPTLAT"]), float(row["INTPTLONG"])
        if not name or not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise ValueError(f"invalid place name or coordinates at line {reader.line_num}")
        cities.append({
            "name": name, "state": state,
            "latitude": latitude, "longitude": longitude,
        })
    if not cities:
        raise ValueError("no US places found")
    existing = {(city["state"], city["name"]) for city in cities}
    aliases = []
    for city in cities:
        common_name = COMMON_NAMES.get((city["state"], city["name"]))
        if common_name and (city["state"], common_name) not in existing:
            aliases.append({**city, "name": common_name})
    return sorted(cities + aliases, key=lambda city: (city["state"], city["name"].casefold()))


class Command(BaseCommand):
    help = "Generate the local city resolver index from the national Census Places Gazetteer ZIP or TXT."

    def add_arguments(self, parser):
        parser.add_argument("gazetteer_path", type=Path)
        parser.add_argument("--output", type=Path, default=settings.BASE_DIR / "data/cities.json")

    def handle(self, *args, **options):
        output = Path(options["output"])
        try:
            places = load_places(Path(options["gazetteer_path"]))
            lines = [json.dumps(city, ensure_ascii=False, separators=(",", ":"), allow_nan=False) for city in places]
            write_snapshot(output, "[\n" + ",\n".join(lines) + "\n]\n")
        except (OSError, ValueError, csv.Error, KeyError, zipfile.BadZipFile, EOFError, RuntimeError) as exc:
            raise CommandError(f"Cannot prepare Census places: {exc}") from exc
        self.stdout.write(self.style.SUCCESS(f"Wrote {len(places)} city entries to {output}."))
