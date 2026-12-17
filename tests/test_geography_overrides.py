"""Station identity, location corrections and preservation of reported prices."""
import copy
import gzip
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import merge_chain_coords


def station_key(station):
    return "|".join(station.get(field) or "" for field in ("network", "address", "municipality"))


class GeographyOverrideTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.override = next(row for row in json.loads(
            (ROOT / "data/coord_overrides.json").read_text(encoding="utf-8"))["overrides"]
            if row.get("display_address"))
        baseline = json.loads(gzip.decompress(
            (ROOT / "tests/fixtures/fuelis-stations-20261006.json.gz").read_bytes()))
        cls.rows = [row for row in baseline["stations"] if row["network"] == "UAB Baltic Petroleum"]

    def apply(self, rows, override):
        with patch.object(merge_chain_coords.json, "load", return_value={"overrides": [override]}):
            return merge_chain_coords.apply_overrides(rows)

    def test_attributed_address_changes_only_the_exact_record_without_changing_identity_or_prices(self):
        rows = copy.deepcopy(self.rows)
        self.assertEqual(self.apply(rows, self.override), 1)
        for before, after in zip(self.rows, rows):
            self.assertEqual(station_key(before), station_key(after))
            for field in ("petrol95", "diesel", "lpg", "price_updated", "price_src", "municipality", "address"):
                self.assertEqual(before.get(field), after.get(field))
            if station_key(after) == self.override["station_key"]:
                self.assertEqual(after["display_address"], self.override["display_address"])
                self.assertEqual(after["display_address_source"], self.override["display_address_source"])
            else:
                self.assertEqual(before, after)

    def test_december_municipality_and_legacy_pins_keep_the_source_rows(self):
        records = json.loads(gzip.decompress(
            (ROOT / "tests/fixtures/fuelis-stations-20261006.json.gz").read_bytes()))["stations"]
        targets = ("Vandžiogalos pl. 86A", "V. Striogos g. 4A", "Gavaltuvos k., Sodo g. 11",
                   "Kreivalaužių k., Taikos g. 1", "Nekrūnų k. 1,", "Pikelių k. 1,",
                   "Ramučių g.43,  Barzdūnų k.")
        before = []
        for address in targets:
            station, = [s for s in records if address in s["address"]]
            before.append(station)
        rows = copy.deepcopy(before)
        self.assertEqual(merge_chain_coords.apply_overrides(rows), len(targets))
        self.assertEqual(rows[0]["display_municipality"], "Kauno m. sav.")
        self.assertEqual(rows[0]["municipality"], "Kauno r. sav.")
        self.assertEqual(rows[1]["display_address"], "Dusetos, Vytauto Striogos g. 4A, 32312")
        self.assertIn("Padustėlio", rows[1]["address"])
        self.assertTrue(rows[1]["display_address_source"].endswith("#dusetos"))
        expected = [(55.739841, 25.852163), (54.67677, 23.418013), (54.835696, 25.460297),
                    (54.22686, 23.525304), (55.461443, 22.693344), (55.358795, 21.50334)]
        self.assertEqual([(s["lat"], s["lon"]) for s in rows[1:]], expected)
        for old, new in zip(before, rows):
            self.assertEqual(station_key(new), station_key(old))
            for field in ("petrol95", "diesel", "lpg", "price_updated", "price_src", "no_price"):
                self.assertEqual(old.get(field), new.get(field))
        self.assertTrue(all(not s["approx"] and s["coord_source"] == "verified" for s in rows[1:]))

    def test_missing_identity_or_attribution_refuses_the_entire_address_override(self):
        for omitted in ("station_key", "display_address_source"):
            with self.subTest(omitted=omitted):
                override = copy.deepcopy(self.override)
                override.pop(omitted)
                rows = copy.deepcopy(self.rows)
                self.assertEqual(self.apply(rows, override), 0)
                self.assertEqual(rows, self.rows)

    def test_non_http_or_hostless_attribution_refuses_the_override(self):
        url = self.override["display_address_source"]
        for invalid in (url.replace("https://", "ftp://", 1), "https:", ""):
            with self.subTest(source=invalid):
                override = copy.deepcopy(self.override)
                override["display_address_source"] = invalid
                rows = copy.deepcopy(self.rows)
                self.assertEqual(self.apply(rows, override), 0)
                self.assertEqual(rows, self.rows)


if __name__ == "__main__":
    unittest.main()
