"""Replay the official map response captured December 16 at 09:15:06 UTC."""

import copy
import datetime as dt
import gzip
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_lea_portal as portal
import fetch_lea_powerbi as registry
import fetch_prices as fp
import lea_archive
import price_engine as engine
import verify_freshness as freshness

DAY = "2026-12-16"
NOW = dt.datetime.fromisoformat("2026-12-16T09:15:06Z")


class LeaPublicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = gzip.decompress((ROOT / "tests/fixtures/lea-public-20261216.json.gz").read_bytes())
        if hashlib.sha256(raw).hexdigest() != "6c379227579bfd144949589bfb63047a3135e98829b43d853e121de60335fcd5":
            raise AssertionError("LEA public map fixture changed")
        cls.payload = json.loads(raw)

    def setUp(self):
        self.payload = copy.deepcopy(self.payload)
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(portal, "COOLDOWN", tmp / "retry.json"))
        self.get = self.enterContext(patch.object(portal.requests, "get"))
        self.get.return_value.json.return_value = self.payload
        self.enterContext(patch.object(engine, "_now_utc", return_value=NOW))
        self.enterContext(patch.object(engine, "saurida_overlay", return_value=0))

    def test_map_identity_prices_clock_and_unpriced_fuels(self):
        with patch.object(lea_archive, "latest") as archive:
            stations, date, meta = engine.resolve()
            self.assertEqual(self.get.call_args.args[0], "https://api-degalukainos.ena.lt/api/v1/public/prices/latest")
            self.assertNotIn("Authorization", self.get.call_args.kwargs["headers"])
            self.assertEqual(freshness.lea_newest_price_date(), date)
            self.assertEqual(self.get.call_count, 2)
            archive.assert_not_called()
        self.assertEqual(date, DAY)
        self.assertEqual(meta["winner_counts"], {"portal": 746, "unpriced": 13})
        by_key = {(s["network"], s["address"], s["municipality"]): s for s in stations}
        self.assertEqual(len(by_key), 759)
        count = 0
        for item in self.payload["data"]:
            key = (item["company"]["name"].strip(), item["address"].strip(), item["municipality"].strip())
            station = by_key[key]
            self.assertEqual(set(station["fuels"]), {portal.FUELS[f] for f in item["fuel_types"]})
            times = []
            for code, quote in item["prices"].items():
                fuel = {"dyzelinas": "diesel", "benzinas_95": "petrol95", "snd": "lpg"}[code]
                self.assertEqual(station[fuel], quote["price"])
                if quote["price"] is not None:
                    times.append(quote["submitted_at"])
                    count += 1
            if times:
                self.assertEqual(station["price_updated"], max(times).replace(" ", "T") + "+02:00")
                self.assertEqual(bool(station.get("price_intraday")), max(times)[11:] > "10:00:00")
            else:
                self.assertTrue(station["no_price"])
                self.assertNotIn("price_updated", station)
        self.assertEqual(count, 2040)

    def test_coordinates_are_kept_separate_for_each_station(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "map.json"
            with patch.object(portal, "OUT", out):
                portal.write_snapshot(portal.fetch_rows())
            data = json.loads(out.read_bytes())
        self.assertEqual((data["count"], data["with_coords"], data["priced"]), (759, 759, 746))
        self.assertEqual(data["api_last_updated"], "2026-12-16T09:11:27Z")
        emsi = next(s for s in data["stations"] if "Ramygalos g. 186A" in s["address"])
        self.assertEqual((emsi["lat"], emsi["lon"], emsi["prices"]["diesel"]), (55.710171, 24.372473, 1.999))

    def test_removed_topgas_fuel_does_not_break_map_or_restore_old_registry_fuels(self):
        # 17 Dec 07:34 UTC. Only fuel_types changed for this station since
        # the 16 Dec capture. The LPG quote remained in the prices object.
        item = next(s for s in self.payload["data"] if s["address"] == "Kaišiadorys, Paukštininkų g. 13, 56161")
        self.assertEqual(item["prices"], {"snd": {"price": 1, "submitted_at": "2026-12-16 10:00:00"}})
        item["fuel_types"] = []
        with patch.object(lea_archive, "latest") as archive:
            results = engine.poll_lea()
            stations, date, meta = engine.resolve(results)
            self.assertEqual(freshness.lea_newest_price_date(), DAY)
            archive.assert_not_called()
        self.assertEqual((date, meta["selected"], len(stations)), (DAY, "portal", 759))
        self.assertEqual(meta["winner_counts"], {"portal": 745, "unpriced": 14})
        with tempfile.TemporaryDirectory() as tmp:
            out, cache = Path(tmp) / "stations.json", Path(tmp) / "map.json"
            out.write_text(json.dumps({"stations": stations}), encoding="utf-8")
            with patch.object(portal, "OUT", cache):
                portal.write_snapshot(results[0]["rows"])
            with patch.object(registry, "STATIONS", out), patch.object(sys, "argv", ["test", "--merge-only"]), \
                    patch.object(registry, "committed_pbi", return_value=[
                        {"address": item["address"], "company": item["company"]["name"],
                         "municipality": item["municipality"], "fuels": ["diesel", "petrol95", "lpg"]}]):
                registry.main()
            station, = [s for s in json.loads(out.read_bytes())["stations"] if s["address"] == item["address"]]
            loc, = [s for s in json.loads(cache.read_bytes())["stations"] if s["address"] == item["address"]]
        self.assertTrue(station["no_price"])
        self.assertEqual((station["fuels"], station["lpg"]), ([], None))
        self.assertNotIn("price_updated", station)
        self.assertEqual((loc["fuels"], loc["prices"], loc["submitted_at"]), ([], {}, None))
        self.assertEqual(loc["lat"], round(item["latitude"], 6))

    def test_only_declared_fuels_can_contribute_quotes_or_freshness(self):
        item = self.payload["data"][0]
        self.assertIn("benzinas_95", item["fuel_types"])
        item["fuel_types"].remove("dyzelinas")
        item["prices"]["dyzelinas"]["submitted_at"] = "2099-12-17 10:00:00"
        result = engine.from_portal()
        station = engine.merge([result])[0]
        self.assertEqual(result["date"], DAY)
        self.assertEqual(station["petrol95"], item["prices"]["benzinas_95"]["price"])
        self.assertIsNone(station["diesel"])
        self.assertNotIn("diesel", station["fuels"])

    def test_malformed_or_collapsed_fuel_list_is_not_a_valid_publication(self):
        for bad in (None, {}, "snd", [None]):
            self.payload["data"][0]["fuel_types"] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                portal.fetch_rows()
        for item in self.payload["data"]:
            item["fuel_types"] = []
        with self.assertRaises(ValueError):
            portal.fetch_rows()

    def test_summer_offsets_and_explicit_instants(self):
        self.assertEqual(portal._timestamp("2026-10-06 13:00:20"), "2026-10-06T10:00:20Z")
        self.assertEqual(portal._timestamp("2026-10-06T10:00:20Z"), "2026-10-06T10:00:20Z")
        self.assertEqual(portal._timestamp("2026-10-25 03:10:00"), "2026-10-25T00:10:00Z")
        for bad in ("2026-03-29 03:10:00", "2026-02-29 12:00:00", "2026-12-16x10:00:00",
                    "2026-12-16 10:00:00+02:65", "2026-12-16 11:15:07"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                portal._timestamp(bad, NOW)

    def test_mixed_days_and_missing_fuels_cannot_fake_a_full_publication(self):
        rows = portal.fetch_rows()
        for row in rows:
            if row["fuel_type"] == "snd":
                row["price"] = None
        with patch.object(portal, "fetch_rows", return_value=rows):
            self.assertIsNone(freshness.portal_newest_price_date())
            with self.assertRaises(RuntimeError):
                engine.from_portal()
        for item in self.payload["data"][300:]:
            for quote in item["prices"].values():
                quote["submitted_at"] = quote["submitted_at"].replace(DAY, "2026-12-15")
        self.assertEqual(freshness.portal_newest_price_date(), "2026-12-15")
        with patch.object(lea_archive, "latest", return_value=([], DAY)):
            self.assertEqual(freshness.lea_newest_price_date(), DAY)

    def test_missing_undated_and_invalid_quotes(self):
        first = self.payload["data"][0]
        quote = first["prices"].pop("dyzelinas")
        station = engine.merge([engine.from_portal()])[0]
        self.assertIn("diesel", station["fuels"])
        self.assertIsNone(station["diesel"])
        for bad in ([], 1, {}, dict(quote, price=True), dict(quote, price=-1), dict(quote, price=3.5),
                    dict(quote, price="1.939"), dict(quote, submitted_at=None), {"price": quote["price"]},
                    dict(quote, submitted_at="bad date"), dict(quote, submitted_at="2099-12-16 10:00:00")):
            first["prices"]["dyzelinas"] = bad
            with self.subTest(bad=bad), patch("builtins.print") as log:
                report = engine.from_portal()
                self.assertEqual(report["date"], DAY)
                self.assertEqual(engine.merge([report])[0], station)
                row = next(r for r in report["rows"] if r["fuel_type"] == "dyzelinas")
                self.assertIsNone(row["submitted_at"])
                self.assertIsNone(row["price"])
                self.assertTrue(any("Skipped 1/2040" in str(c) for c in log.call_args_list))

    def test_isolated_failures_are_bounded_and_systemic_damage_fails_closed(self):
        quotes = [q for item in self.payload["data"] for q in item["prices"].values() if q["price"] is not None]
        for q in quotes[:20]:
            q["submitted_at"] = None
        with patch("builtins.print") as log:
            self.assertEqual(engine.from_portal()["date"], DAY)
            warning, = [c.args[0] for c in log.call_args_list if c.args[0].startswith("::warning::")]
            self.assertIn("20/2040", warning)
            self.assertEqual(warning.count("station #"), 3)
        quotes[20]["submitted_at"] = None
        with self.assertRaisesRegex(ValueError, "21/2040"):
            portal.fetch_rows()

    def test_reject_partial_or_duplicate_map(self):
        rows = self.payload["data"]
        for payload in ({"data": rows[:200]}, {"data": rows, "links": {"next": "page2"}},
                        {"data": rows + [rows[0]]}):
            self.get.return_value.json.return_value = payload
            with self.assertRaises(ValueError):
                portal.fetch_rows()

    def test_rejected_dates_and_same_day_archive_preserve_both_files(self):
        result = engine.from_portal()
        with tempfile.TemporaryDirectory() as tmp, patch.object(portal, "write_snapshot") as snapshot, \
                patch.object(fp, "OUT_PATH", str(Path(tmp) / "stations.json")), \
                patch.object(fp, "DEBUG_PATH", str(Path(tmp) / "debug.json")):
            out = Path(fp.OUT_PATH)
            before = json.dumps({"updated": DAY}).encode()
            out.write_bytes(before)
            older = dict(result, date="2026-12-15")
            with patch.object(engine, "poll_lea", return_value=[older]), self.assertRaises(SystemExit) as exc:
                fp.main()
            self.assertEqual(exc.exception.code, 5)
            self.assertEqual(out.read_bytes(), before)
            with patch.object(engine, "poll_lea", return_value=[dict(result, source="sharepoint")]):
                fp.main()
            snapshot.assert_not_called()
            self.assertEqual(out.read_bytes(), before)

    def test_outage_and_failed_fallback_remain_visible(self):
        self.get.side_effect = TimeoutError()
        with patch.object(lea_archive, "latest", side_effect=ValueError("incomplete")):
            with patch("builtins.print") as log, self.assertRaisesRegex(RuntimeError, "every price source failed"):
                engine.resolve()
            self.assertTrue(any(str(c.args[0]).startswith("::warning::LEA public map") for c in log.call_args_list))
            self.assertIsNone(freshness.lea_newest_price_date())
