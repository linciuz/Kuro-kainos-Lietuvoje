"""Scope and freshness regressions against captured operator and LEA data."""
import datetime as dt
import gzip
import io
import json
import pathlib
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import compare
import fetch_prices
import price_engine
import verify_sources


class ComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures = ROOT / "tests/fixtures"
        raw = gzip.decompress((fixtures / "lea-prices-20261006.json.gz").read_bytes()).decode()
        with patch("fetch_lea_portal.fetch_rows", return_value=json.loads(raw)["data"]):
            cls.publication = price_engine.from_portal()
            cls.stations = price_engine.merge([cls.publication])
        cls.saurida = json.loads((fixtures / "saurida-20261006.json").read_text(encoding="utf-8"))
        cls.circlek = json.loads((fixtures / "circlek-20261006.json").read_text(encoding="utf-8"))
        cls.now = price_engine._parse_ts(cls.saurida["fetched"])

    def test_real_per_station_prices_are_compared_only_at_matching_stations(self):
        pairs = price_engine.match_saurida_rows(self.saurida["prices"], self.stations)
        self.assertEqual(len(pairs), 34)
        self.assertEqual(len({id(s) for _, s in pairs}), len(pairs))
        stations = {p["name"]: s["address"] for p, s in pairs}
        self.assertIn("V. Kudirkos g. 18A,", stations["N.Akmenė"])
        self.assertIn("Plento g. 1,", stations["Akmenė"])
        self.assertIn("Gedimino g. 50C,", stations["Radviliškis"])
        self.assertIn("Radviliškio plentas 2,", stations["Velžiai"])
        items = compare.compare_source(self.saurida, self.stations, now=self.now)
        self.assertEqual(len(items), 2)
        for item in items:
            station = next(s for s in self.stations if "|".join(s[k] for k in
                           ("network", "address", "municipality")) == item["station_key"])
            self.assertEqual(item["lea_min"], station[item["fuel"]])
            self.assertEqual(item["scope"], "per_station")
            self.assertEqual(item["networks"], [station["network"]])

    def test_saurida_missing_station_cannot_reassign_a_price(self):
        rows = self.saurida["prices"]
        stations = [s for s in self.stations if s["network"] == "UAB Saurida"]

        def matches(prices, sites):
            return {(p["name"], s["address"]) for p, s in price_engine.match_saurida_rows(prices, sites)}

        baseline = matches(rows, stations)
        self.assertEqual(len(baseline), len(rows))
        self.assertEqual(matches(rows[::-1], stations[::-1]), baseline)
        for i, site in enumerate(stations):
            with self.subTest(address=site["address"]):
                subset = stations[:i] + stations[i+1:]
                remaining = {pair for pair in baseline if pair[1] != site["address"]}
                self.assertEqual(matches(rows, subset), remaining)
                self.assertEqual(matches(rows[::-1], subset), remaining)
                self.assertEqual(matches(rows, stations + [dict(site)]), remaining)
        for row in rows:
            remaining = {pair for pair in baseline if pair[0] != row["name"]}
            self.assertEqual(matches(rows + [dict(row)], stations), remaining)

    def test_saurida_requires_the_raw_address_municipality_and_operator(self):
        row = next(p for p in self.saurida["prices"] if p["name"] == "N.Akmenė")
        site = next(s for s in self.stations if s["network"] == "UAB Saurida"
                    and "V. Kudirkos g. 18A," in s["address"])
        for altered in (dict(site, municipality=""), dict(site, network=""),
                        dict(site, address=site["address"].replace("18A", "18"))):
            self.assertEqual(price_engine.match_saurida_rows([row], [altered]), [])
        self.assertEqual(price_engine.match_saurida_rows([dict(row, name="Akmenė")], [site]), [])
        self.assertEqual(price_engine.match_saurida_rows([row], [site]), [(row, site)])

    def test_saurida_overlay_rejects_failed_future_and_old_snapshots(self):
        for change in ({"stale_kept": True}, {"generated_stale_kept": True},
                       {"fetched": (self.now + dt.timedelta(seconds=1)).isoformat()},
                       {"fetched": (self.now - dt.timedelta(hours=49)).isoformat()},
                       {"scope": "network_lowest"}):
            payload = io.StringIO(json.dumps({**self.saurida, **change}))
            with self.subTest(change=change), patch.object(price_engine, "_now_utc", return_value=self.now), \
                    patch("builtins.open", return_value=payload), \
                    patch.object(price_engine, "match_saurida_rows") as match:
                self.assertEqual(price_engine.saurida_overlay(self.stations), 0)
                match.assert_not_called()

    def test_full_refresh_reads_the_new_operator_file_before_resolving_prices(self):
        full = (ROOT / ".github/workflows/update-fuel-prices.yml").read_text(encoding="utf-8")
        frequent = (ROOT / ".github/workflows/update-prices.yml").read_text(encoding="utf-8")
        fetch = "python scripts/fetch_saurida.py"
        self.assertEqual(full.count(fetch), 1)
        self.assertLess(full.index(fetch), full.index("python scripts/verify_freshness.py"))
        self.assertNotIn(fetch, frequent)

    def test_operator_after_midnight_cannot_rewrite_yesterdays_national_summary(self):
        # Withhold the LEA diesel quote to make the count change measurable.
        publication = dict(self.publication, stations=[
            dict(s, diesel=None) if s["network"] == "UAB Saurida" and "V. Kudirkos g. 18A," in s["address"]
            else s for s in self.publication["stations"]
        ])
        official = fetch_prices.summarize(price_engine.merge([publication]))
        for hour in (20, 21):  # 23:00 and 00:00 in Lithuania on October 6/7
            fetched = self.now.replace(hour=hour)
            source = {**self.saurida, "fetched": fetched.isoformat()}
            with self.subTest(hour=hour), patch.object(price_engine, "_now_utc", return_value=fetched), \
                    patch("builtins.open", return_value=io.StringIO(json.dumps(source))):
                stations, date, meta = price_engine.resolve([publication])
                self.assertEqual(date, "2026-10-06")
                self.assertEqual(meta["saurida_served"], 4)
                self.assertEqual(fetch_prices.summarize(stations)["diesel"]["count"], official["diesel"]["count"] + 1)
                if hour == 21:
                    self.assertEqual(meta.get("publication_summary"), official)
                else:
                    self.assertNotIn("publication_summary", meta)

    def test_old_failed_and_unstamped_operator_checks_cannot_warn_as_live(self):
        self.assertEqual(compare.compare_source(self.saurida, self.stations,
                         now=self.now + dt.timedelta(hours=49)), [])
        for field, value in (("stale_kept", True), ("fetched", None)):
            failed = {**self.saurida, field: value}
            self.assertEqual(compare.compare_source(failed, self.stations, now=self.now), [])

    def test_saurida_warning_excludes_an_exact_two_cent_gap(self):
        # 17 December 2026. Yesterday's €1.57 snapshot vs today's €1.55 minimum.
        source = {"fetched": "2026-12-16T21:56:19Z", "summary": {"petrol95": {"min": 1.57}}}
        now = dt.datetime.fromisoformat("2026-12-17T08:31:00Z")
        for price, expected in ((1.55, False), (1.54, True)):
            data = {"stations": [{"network": "UAB Saurida", "petrol95": price}]}
            with self.subTest(price=price), patch.object(verify_sources, "load", side_effect=[source, data]), \
                    patch.object(verify_sources, "WARNINGS", []) as warnings:
                verify_sources.check_saurida(now)
                self.assertEqual(bool(warnings), expected)
                if expected:
                    self.assertIn(source["fetched"], warnings[0])

    def test_network_lowest_remains_a_network_comparison(self):
        for item in compare.compare_source(self.circlek, self.stations, now=self.now):
            self.assertEqual(item["scope"], "network_lowest")
            self.assertNotIn("station_key", item)
            values = [s[item["fuel"]] for s in self.stations
                      if s["network"] in item["networks"] and s.get(item["fuel"]) is not None]
            self.assertEqual(item["lea_min"], min(values))

    def test_network_quotes_also_require_a_fresh_successful_fetch(self):
        fetched = price_engine._parse_ts(self.circlek["fetched"])
        self.assertEqual(compare.compare_source(self.circlek, self.stations,
                         now=fetched + dt.timedelta(hours=49)), [])
        with patch.object(compare, "lea_networks") as matching:
            for field, value in (("stale_kept", True), ("fetched", None)):
                failed = {**self.circlek, field: value}
                self.assertEqual(compare.compare_source(failed, self.stations, now=self.now), [])
            matching.assert_not_called()

    def test_app_rejects_old_dates_and_does_not_spread_a_station_flag_to_its_chain(self):
        items = compare.compare_source(self.saurida, self.stations, now=self.now)
        result = subprocess.run(["node", str(ROOT / "tests/test_comparison_ui.js")],
                 input=json.dumps({"items": items, "stations": self.stations, "date": "2026-10-06"}),
                 text=True, encoding="utf-8", capture_output=True, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
