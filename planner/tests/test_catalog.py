import csv
import io
import json
import zipfile
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from planner import catalog
from planner.errors import PlanError


def feature(brand, ref, city="North End", point=(-90.1, 40.2)):
    return {
        "type": "Feature",
        "properties": {"brand": brand, "addr:country": "US", "addr:city": city, "addr:state": "IL", "ref": ref},
        "geometry": {"type": "Point", "coordinates": point},
    }


class Source(io.BytesIO):
    status = 200

    def __init__(self, data, size=None):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data) if size is None else size)}


class ImportTests(SimpleTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.enterContext(self.settings(PRIVATE_DIR=self.folder))
        self.csv = self.folder / "prices.csv"
        self.result = self.folder / "catalog.json"
        self.http = self.enterContext(patch("planner.catalog.urlopen", side_effect=self.reference))
        self.examples = [
            (1, "Pilot #0007", "A, exit 3", "North End", "IL", 9, "3.999"),
            (1, "Road Stop", "A, exit 3", "North End", "IL", 9, "3.010"),
            (2, "Love’s", "B", "North End", "IL", 8, "4.20"),
        ]

    def reference(self, request, timeout):
        self.assertGreater(timeout, 0)
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.data)
        if request.full_url == catalog.POSTAL_URL:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as archive:
                archive.writestr("US.txt", "\n".join([
                    "US\t01002\tEast View\tMassachusetts\tMA\t\t\t\t\t42\t-72\t4",
                    "US\t10002\tNorth End\tIllinois\tIL\t\t\t\t\t41\t-91\t4",
                    "US\t10001\tNorth End\tIllinois\tIL\t\t\t\t\t40\t-90\t4",
                    "US\t10003\tNorth End\tOhio\tOH\t\t\t\t\t40\t-82\t4",
                    "US\t99999\tIsland\tPuerto Rico\tPR\t\t\t\t\t18\t-66\t4",
                ]))
            return Source(buf.getvalue())
        self.assertIn(request.full_url, [catalog.PLACES_URL + name + ".geojson" for name in catalog.SOURCES])
        features = [feature("Maverik", "12", "Elsewhere")]
        if request.full_url.endswith("pilot_flying_j.geojson"):
            features = [feature("Pilot", "7"), feature("Pilot", "08"), feature("Pilot", "8"),
                        feature("Pilot", "9", "Other Town"), feature("Flying J", "10")]
        if request.full_url.endswith("loves_us.geojson"):
            features = [feature("Love's", "url", point=(-90.3, 40.4)), feature("Speedco", "5")]
        return Source(json.dumps({"type": "FeatureCollection", "features": features}).encode())

    def prepare(self, rows, header=catalog.COLUMNS):
        with self.csv.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            writer.writerows(rows)
        call_command("prepare_prices", str(self.csv), stdout=io.StringIO())
        return catalog.Catalog(json.loads(self.result.read_text()))

    def test_aliases_conflicts_prices_and_coverage_counts(self):
        rows = self.examples + [
            (3, "Pilot #08", "C", "North End", "IL", 1, "3.00"),
            (4, "Pilot #09", "D", "North End", "IL", 1, "3.00"),
            (5, "Flying J #11", "E", "North End", "IL", 1, "3.00"),
            (6, "Pilotage", "F", "North End", "IL", 1, "3.00"),
            (7, "Speedco", "G", "North End", "IL", 1, "3.00"),
            (8, "Pilot #7", "H", "North End", "IL", 1, "2.00"),
            (8, "Pilot #7", "Different", "North End", "IL", 1, "1.00"),
        ] + [(i, "Pilot", "I", "North End", "IL", 1, price)
             for i, price in enumerate(("NaN", "Infinity", "-1", "0", "bad"), 9)]
        source = self.prepare(rows)
        self.assertEqual(source.counts, {"rows": 15, "unique": 8, "matched": 2, "unmatched": 2,
                                         "duplicate": 1, "ambiguous": 3, "invalid": 7})
        pilot, loves = source.stations
        self.assertEqual((pilot.station_id, pilot.address, str(pilot.price)), (1, "A, exit 3", "3.010"))
        self.assertEqual((pilot.coordinates, pilot.match_method), ((-90.1, 40.2), "brand_state_ref"))
        self.assertEqual((loves.coordinates, loves.match_method), ((-90.3, 40.4), "brand_city_state"))
        self.assertEqual(loves.price, Decimal("4.20"))
        self.assertNotEqual(loves.coordinates, source.resolve("North End, IL").coordinates)
        self.assertEqual(self.http.call_count, 9)
        self.prepare(self.examples)
        self.assertEqual(self.http.call_count, 9)

    def test_competing_quotes_block_fallback(self):
        result = self.prepare(self.examples + [(4, "Loves", "C", "North End", "IL", 2, "3.00")])
        self.assertEqual([s.station_id for s in result.stations], [1])
        self.assertEqual(result.counts["ambiguous"], 2)

    def test_zip_state_punctuation_and_ambiguity(self):
        source = self.prepare(self.examples)
        self.assertEqual(source.resolve("01002").coordinates, (-72, 42))
        self.assertEqual(source.resolve("east VIEW").label, "East View, MA")
        self.assertEqual(source.resolve(" North-End,  i.l.").coordinates, (-90, 40))
        self.assertEqual(source.resolve("North End, illinois"), source.resolve("North End, IL"))
        with self.assertRaisesRegex(PlanError, "North End, IL; North End, OH"):
            source.resolve("North End")
        for value in ("", "Toronto, ON", "99999", "1002"):
            with self.assertRaises(PlanError):
                source.resolve(value)

    def test_invalid_or_empty_import_preserves_previous_catalog(self):
        self.prepare(self.examples)
        before = self.result.read_bytes()
        for rows, header in [([], catalog.COLUMNS[:-1]), ([], catalog.COLUMNS),
                             ([(7, "Unknown", "A", "East View", "MA", 1, "3.00")], catalog.COLUMNS)]:
            with self.assertRaises(CommandError):
                self.prepare(rows, header)
            self.assertEqual(self.result.read_bytes(), before)

    def test_corrupt_cache_and_truncated_or_invalid_source_fail_closed(self):
        self.prepare(self.examples)
        before = self.result.read_bytes()
        (self.folder / "loves_us.geojson").write_bytes(b"broken")
        bad = json.dumps({"type": "FeatureCollection", "features": [feature("Loves", "2", point=(0, float("nan")))]}).encode()
        self.http.side_effect = [Source(b"{}", size=12), Source(bad)]
        for _ in range(2):
            with self.assertRaisesRegex(CommandError, "loves_us.geojson"):
                self.prepare(self.examples)
            self.assertEqual(self.result.read_bytes(), before)
