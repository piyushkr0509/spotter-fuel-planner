# Data sources

## Fuel prices and station coordinates

The assessment CSV supplies all fuel prices. Keep a local copy outside the repository. The importer normalizes numeric OPIS IDs and takes the median of distinct valid prices for each station. The 487 price conflicts have no timestamp ordering in the CSV, so those medians are estimates from the supplied observations.

The import yields 6,626 priced U.S. station records. Of those, 1,671 have eligible coordinates across 44 states. The offline matcher requires an exact chain, store number, state, and normalized city match. It excludes ambiguous matches and leaves unmatched records in the catalog without usable coordinates. Chain locator matches establish station identity and coordinates. Opening hours, pumps, and highway access need separate verification. [All The Places data API](https://github.com/alltheplaces/alltheplaces/blob/master/API.md#endpoints) · [CC0 data waiver](https://github.com/alltheplaces/alltheplaces#license)

Two records omit store numbers in the price CSV. The TA Council Bluffs operator lists exit 3 and store 0066, with the same coordinates as the All The Places copy of the locator record. The Sapp Bros operator lists I-80 exit 126 and 101 Stagecoach Road. Two independent station listings report the coordinates for the same address and telephone number. The derived coordinate artifact records the source and the operator evidence for both joins. [TA Council Bluffs](https://www.ta-petro.com/location/ia/ta-council-bluffs/) · [Sapp Bros Ogallala](https://www.sappbros.net/location/sapp-bros-ogallala/) · [Sapp Bros coordinate listing](https://truckstopdirectory.com/nebraska/ogallala/sapp-bros-travel-center/) · [Independent coordinate listing](https://maps.roadtrippers.com/us/ogallala-ne/services/sapp-bros-travel-center-ogallala)

### Rebuild the station coordinate artifact

Run from the project root with the Django environment active. The commands download public station records into a temporary directory and join them to the supplied CSV locally. The SHA-256 digests in `station_matches.json` identify the exact upstream files used for the bundled matches. To compare with the checked-in artifact, add `--output "$station_source_dir/station_matches.json"` to the command.

```bash
assessment_csv="/path/to/fuel-prices-for-be-assessment.csv"
station_source_dir="$(mktemp -d)"
all_the_places_runs="https://alltheplaces-data.openaddresses.io/runs"

for chain in loves_us pilot_flying_j travelcenters_of_america_us kwik_trip \
    speedway_us sheetz thorntons_us race_trac_us rutters_us; do
    curl -fsSL "$all_the_places_runs/2026-11-28-13-32-35/output/$chain.geojson" \
        -o "$station_source_dir/$chain.geojson"
done
curl -fsSL "$all_the_places_runs/2026-11-21-13-32-33/output/maverik.geojson" \
    -o "$station_source_dir/maverik.geojson"
curl -fsSL "$all_the_places_runs/2026-11-07-13-32-32/output/cefco_us.geojson" \
    -o "$station_source_dir/cefco_us.geojson"

python manage.py match_stations "$assessment_csv" --source-dir "$station_source_dir"
python manage.py import_stations "$assessment_csv"
```

## U.S. city lookup

`cities.json` holds 32,077 entries derived from the U.S. Census Bureau's 2026 National Places Gazetteer. The coordinates are representative points for city-level requests. Supply coordinates to start from a specific address or when a city name has multiple exact matches. The Gazetteer is an open federal data product. [2026 Gazetteer Files](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.2026.html) · [Census open data](https://www.census.gov/topics/research/research-transparency-public-access/open-data.html)

```bash
city_source_dir="$(mktemp -d)"
curl -fsSL 'https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2026_Gazetteer/2026_Gaz_place_national.zip' \
    -o "$city_source_dir/2026_Gaz_place_national.zip"
python manage.py prepare_cities "$city_source_dir/2026_Gaz_place_national.zip"
```

## United States boundaries

The two `us_states.geojson` files contain identical GeoJSON derived from the Census Bureau's 2025 MAF/TIGER cartographic state boundaries at 1:5,000,000 scale. The conversion uses WGS84 coordinates rounded to six decimals and includes the 50 states and District of Columbia. The API uses the shapes for a geographic input check and the map uses them for display. Generalization can affect points very close to a land or maritime border and points on small islands. Census boundary files are intended for statistical representation. [Census cartographic boundary files](https://www.census.gov/geographies/mapping-files/time-series/geo/cartographic-boundary.2025.html) · [Census disclaimer and public domain notice](https://www2.census.gov/geo/pdfs/maps-data/data/tiger/tgrshp2025/TGRSHP2025_TechDoc_Ch1.pdf)

The conversion below uses a temporary environment. The application reads the resulting GeoJSON directly.

```bash
boundary_source_dir="$(mktemp -d)"
curl -fsSL 'https://www2.census.gov/geo/tiger/GENZ2025/shp/cb_2025_us_state_5m.zip' \
    -o "$boundary_source_dir/cb_2025_us_state_5m.zip"
python -m venv "$boundary_source_dir/convert-env"
"$boundary_source_dir/convert-env/bin/python" -m pip install 'pyshp==3.0.3'
"$boundary_source_dir/convert-env/bin/python" - "$boundary_source_dir/cb_2025_us_state_5m.zip" <<'PY'
import json
import sys
from pathlib import Path

import shapefile


def round_positions(values):
    if isinstance(values[0], (int, float)):
        return [round(value, 6) for value in values]
    return [round_positions(value) for value in values]


with shapefile.Reader(sys.argv[1]) as source:
    features = []
    for item in source.iterShapeRecords():
        attrs = item.record.as_dict()
        state = attrs["STUSPS"]
        if state in {"AS", "GU", "MP", "PR", "VI"}:
            continue
        geometry = item.shape.__geo_interface__
        geometry["coordinates"] = round_positions(geometry["coordinates"])
        features.append({
            "type": "Feature", "id": state, "properties": {"name": attrs["NAME"]},
            "geometry": geometry,
        })

assert len(features) == 51 and len({item["id"] for item in features}) == 51
features.sort(key=lambda item: item["id"])
serialized = ',\n'.join(json.dumps(feature, separators=(",", ":"), allow_nan=False) for feature in features)
collection = '{"type":"FeatureCollection","features":[\n' + serialized + '\n]}\n'
for filename in ("data/us_states.geojson", "fuel/static/fuel/us_states.geojson"):
    Path(filename).write_text(collection, encoding="utf-8")
PY
```
