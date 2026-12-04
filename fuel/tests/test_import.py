import csv
import json
import tempfile
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError
from django.test import TestCase

from fuel.models import Station


class StationImportTests(TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.csv_path = Path(directory) / "prices.csv"
        self.matches_path = Path(directory) / "matches.json"

    def write_prices(self, rows):
        with self.csv_path.open("w", encoding="utf-8", newline="") as target:
            writer = csv.writer(target)
            writer.writerow(["OPIS Truckstop ID", "Truckstop Name", "Address", "City", "State", "Retail Price"])
            writer.writerows(rows)

    def write_matches(self, matches):
        self.matches_path.write_text(json.dumps({"version": 1, "matches": matches}), encoding="utf-8")

    def import_stations(self):
        call_command("import_stations", str(self.csv_path), matches=str(self.matches_path), stdout=StringIO())

    def test_normalizes_id_and_uses_median_of_distinct_positive_prices(self):
        self.write_prices([
            ("00050", "Travel Center", "I-80, Exit 3", " Council Bluffs ", " ia ", "3"),
            ("50", "Travel Center", "I-80, Exit 3", "Council Bluffs", "IA", "3.0000"),
            ("50", "Travel Center", "I-80, Exit 3", "Council Bluffs", "IA", "5"),
            ("50", "Travel Center", "I-80, Exit 3", "Council Bluffs", "IA", "6"),
            ("50", "Travel Center", "I-80, Exit 3", "Council Bluffs", "IA", "NaN"),
            ("51", "Other Center", "Route 10", "Winnipeg", "MB", "2.95"),
        ])
        self.write_matches([{
            "opis_id": "00050", "coordinate_kind": "station", "latitude": 41.2287, "longitude": -95.8536,
            "state": "IA", "city": "Council Bluffs", "coordinate_source": "alltheplaces", "source_id": "ta/66",
        }])
        self.import_stations()
        self.import_stations()

        station = Station.objects.get()
        self.assertEqual(station.opis_id, 50)
        self.assertEqual(station.price, Decimal("5"))
        self.assertTrue(station.price_conflict)
        self.assertTrue(station.eligible)
        self.assertEqual((station.latitude, station.longitude), (41.2287, -95.8536))

    def test_approximate_and_mismatched_points_are_ineligible(self):
        self.write_prices([
            (1, "First", "Main St", "Minden", "IA", "3.50"),
            (2, "Second", "I-80, Exit 3", "Council Bluffs", "IA", "3.65"),
            (3, "Third", "Broadway", "Lincoln", "NE", "4.25"),
            (3, "Third", "Ferry Rd", "Nashville", "TN", "4.10"),
        ])
        self.write_matches([
            {"opis_id": 1, "coordinate_kind": "city_centroid", "latitude": 41.47, "longitude": -95.55},
            {"opis_id": 2, "coordinate_kind": "station", "latitude": 40.81, "longitude": -96.69,
             "state": "NE", "city": "Lincoln", "coordinate_source": "alltheplaces", "source_id": "ta/22"},
            {"opis_id": 3, "coordinate_kind": "exit"},
        ])
        self.import_stations()

        self.assertSetEqual(set(Station.objects.values_list("coordinate_kind", flat=True)), {"city_centroid", "ambiguous"})
        self.assertFalse(Station.objects.filter(eligible=True).exists())
        self.assertFalse(Station.objects.filter(latitude__isnull=False).exists())

    def test_replaces_stale_catalog_and_preserves_it_on_failed_write(self):
        self.write_prices([(1, "First", "Main St", "Minden", "IA", "3.50")])
        self.write_matches([])
        self.import_stations()

        self.write_prices([(2, "Second", "I-80, Exit 3", "Council Bluffs", "IA", "3.65")])
        with patch.object(Station.objects, "bulk_create", side_effect=IntegrityError), self.assertRaises(IntegrityError):
            self.import_stations()
        self.assertEqual(Station.objects.get().opis_id, 1)

        self.import_stations()
        self.assertEqual(Station.objects.get().opis_id, 2)

    def test_invalid_or_out_of_country_prices_cannot_erase_existing_catalog(self):
        self.write_prices([(1, "First", "Main St", "Minden", "IA", "3.50")])
        self.write_matches([])
        self.import_stations()

        self.write_prices([
            (2, "Second", "I-80, Exit 3", "Council Bluffs", "IA", "0"),
            (3, "Third", "Broadway", "Lincoln", "NE", "Infinity"),
            (4, "Fourth", "Ferry Rd", "Winnipeg", "MB", "4.10"),
        ])
        with self.assertRaisesMessage(CommandError, "no valid US stations"):
            self.import_stations()
        self.assertEqual(Station.objects.get().opis_id, 1)

    def test_structurally_malformed_csv_preserves_catalog(self):
        self.write_prices([(1, "Existing", "Main St", "Minden", "IA", "3.50")])
        self.write_matches([])
        self.import_stations()
        head = self.csv_path.read_text().splitlines()[0]
        valid = "2,Valid,Broadway,Minden,IA,3.50"
        for malformed in ["3,Short,Broadway,Minden,IA", '3,"Unclosed,Broadway,Minden,IA,3.75',
                          "3,Extra,Broadway,Minden,IA,3.75,unexpected"]:
            with self.subTest(malformed=malformed):
                self.csv_path.write_text("\n".join([head, valid, malformed, valid]) + "\n")
                with self.assertRaises(CommandError):
                    self.import_stations()
                self.assertEqual(Station.objects.get().opis_id, 1)

    def test_large_or_invalid_numeric_fields_do_not_corrupt_prices(self):
        invalid_prices = ["sNaN", "1e999999999", "1e-999999999", "3." + "1" * 5000 + "e9999"]
        self.write_prices([
            ("0" * 5000 + "1", "First", "Main St", "Minden", "IA", "3.123456789"),
            ("9" * 5000, "Invalid ID", "Main St", "Minden", "IA", "4.00"),
            *((n + 2, "Invalid price", "Main St", "Minden", "IA", price) for n, price in enumerate(invalid_prices)),
        ])
        self.write_matches([])
        self.import_stations()
        self.assertEqual(Station.objects.get(pk=1).price, Decimal("3.123456789"))
        self.assertEqual(Station.objects.count(), 1)

        self.write_prices([(2, "Too precise for SQLite", "Main St", "Minden", "IA", "999999999.999999994")])
        with self.assertRaisesMessage(CommandError, "SQLite cannot preserve the retail price precision"):
            self.import_stations()
        self.assertEqual(Station.objects.get().opis_id, 1)

    def test_geographic_bounds_and_duplicate_provenance_make_matches_ineligible(self):
        self.write_prices([
            (1, "Foreign physical location", "Main St", "Council Bluffs", "IA", "3.50"),
            (2, "Wrong physical state", "Broadway", "Council Bluffs", "IA", "3.50"),
            (3, "Duplicate source", "35 Main St", "Council Bluffs", "IA", "3.50"),
            (4, "Duplicate alias source", "39 Main St", "Council Bluffs", "IA", "3.50"),
        ])
        shared = {"coordinate_kind": "station", "state": "IA", "city": "Council Bluffs", "coordinate_source": "alltheplaces"}
        self.write_matches([
            {**shared, "opis_id": 1, "latitude": 43.65, "longitude": -79.38, "source_id": "ta/10"},
            {**shared, "opis_id": 2, "latitude": 41.257, "longitude": -96.008, "source_id": "ta/11"},
            {**shared, "opis_id": 3, "latitude": 41.2287, "longitude": -95.8536, "source_id": "ta/0066"},
            {**shared, "opis_id": 4, "latitude": 41.2287, "longitude": -95.8536, "source_id": "ta/66"},
        ])
        self.import_stations()

        self.assertEqual(Station.objects.filter(coordinate_kind="ambiguous", eligible=False).count(), 4)
        self.assertFalse(Station.objects.exclude(latitude__isnull=True, longitude__isnull=True).exists())

    def test_boolean_coordinates_and_deep_metadata_fail_without_replacing_catalog(self):
        self.write_prices([(1, "Existing", "Main St", "Minden", "IA", "3.50")])
        self.write_matches([])
        self.import_stations()
        self.write_prices([(2, "Bad location", "Main St", "Minden", "IA", "3.50")])
        self.write_matches([{
            "opis_id": 2, "coordinate_kind": "station", "latitude": True, "longitude": False,
            "state": "IA", "city": "Minden", "coordinate_source": "alltheplaces", "source_id": "ta/66",
        }])
        with self.assertRaisesMessage(CommandError, "invalid station coordinates"):
            self.import_stations()
        self.assertEqual(Station.objects.get().opis_id, 1)

        self.matches_path.write_text("[" * 3000 + "]" * 3000)
        with self.assertRaisesMessage(CommandError, "Cannot read station coordinates"):
            self.import_stations()
        self.assertEqual(Station.objects.get().opis_id, 1)

    def test_ambiguous_keys_and_invalid_unicode_cannot_pollute_catalog(self):
        self.write_prices([(1, "Existing", "Main St", "Council Bluffs", "IA", "3.50")])
        self.write_matches([])
        self.import_stations()
        self.write_prices([(2, "Replacement", "Main St", "Council Bluffs", "IA", "3.50")])
        self.write_matches([{
            "opis_id": 2, "coordinate_kind": "station", "latitude": 41.2287, "longitude": -95.8536,
            "state": "IA", "city": "Council Bluffs", "coordinate_source": "alltheplaces", "source_id": "ta/66",
        }])
        original = self.matches_path.read_text()
        invalid_inputs = [original.replace('"station"', '"exit", "coordinate_kind": "station"'),
                          original.replace('"ta/66"', '"bad\\ud800"')]
        for data in invalid_inputs:
            with self.subTest(data=data):
                self.matches_path.write_text(data)
                with self.assertRaisesMessage(CommandError, "Cannot read station coordinates"):
                    self.import_stations()
                self.assertEqual(Station.objects.get().opis_id, 1)

    def test_malformed_geojson_preserves_generated_matches(self):
        self.write_prices([(1, "LOVES #12", "Main St", "Minden", "IA", "3.50")])
        self.write_matches([])
        original = self.matches_path.read_text()
        source_dir = self.csv_path.parent
        feed = source_dir / "loves_us.geojson"
        for malformed in [[], {"type": "FeatureCollection", "features": [None]},
                          {"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": [], "properties": {}}]}]:
            with self.subTest(malformed=malformed):
                feed.write_text(json.dumps(malformed))
                with self.assertRaisesMessage(CommandError, "Cannot generate station matches"):
                    call_command("match_stations", str(self.csv_path), "--source-dir", str(source_dir),
                                 "--output", str(self.matches_path), stdout=StringIO())
                self.assertEqual(self.matches_path.read_text(), original)

    def test_invalid_census_rows_do_not_replace_existing_index(self):
        source = self.csv_path.with_name("census.txt")
        output = self.csv_path.with_name("cities.json")
        output.write_text("[]")
        for row in ["IA|Minden city|40.3", "IA|Minden city|NaN|-84.5", "IA|Minden city|41.1|300"]:
            with self.subTest(row=row):
                source.write_text(f"USPS|NAME|INTPTLAT|INTPTLONG\n{row}\n")
                with self.assertRaisesMessage(CommandError, "Cannot prepare Census places"):
                    call_command("prepare_cities", str(source), output=str(output), stdout=StringIO())
                self.assertEqual(output.read_text(), "[]")

    def test_matcher_requires_brand_ref_state_city_and_unique_coordinates(self):
        self.write_prices([
            (1, "LOVES #12", "I-80, Exit 3", "Council Bluffs", "IA", "3.65"),
            (2, "LOVES #13", "Route 10", "Omaha", "NE", "4.10"),
            (3, "LOVES #14", "Broadway", "Lincoln", "NE", "4.25"),
        ])
        sites = []
        for brand, ref, city, state, point in [
            ("Love's", "012", "council bluffs", "IA", [-95.85, 41.23]),
            ("Love's", "12", "Atlantic", "IA", [-95.00, 41.39]),
            ("Speedco", "12", "Council Bluffs", "IA", [-95.90, 41.19]),
            ("Love's", "13", "Omaha", "NE", [-95.99, 41.21]),
            ("Love's", "13", "Omaha", "NE", [-96.05, 41.26]),
            ("Love's", "14", "Lincoln", "IL", [-89.36, 40.15]),
        ]:
            sites.append({
                "type": "Feature", "geometry": {"type": "Point", "coordinates": point},
                "properties": {"brand": brand, "ref": ref, "addr:city": city,
                               "addr:state": state, "addr:country": "US"},
            })
        source_dir = self.csv_path.parent
        (source_dir / "loves_us.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "features": sites}), encoding="utf-8"
        )
        call_command(
            "match_stations", str(self.csv_path), "--source-dir", str(source_dir),
            "--output", str(self.matches_path), stdout=StringIO(),
        )
        self.import_stations()

        self.assertEqual(Station.objects.get(pk=1).longitude, -95.85)
        self.assertTrue(Station.objects.get(pk=1).eligible)
        self.assertEqual(Station.objects.get(pk=2).coordinate_kind, "ambiguous")
        self.assertEqual(Station.objects.get(pk=3).coordinate_kind, "unmatched")
