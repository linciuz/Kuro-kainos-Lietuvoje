"""Replay LEA's national map and the partial 2026-12-25 12:00:51 UTC response."""
import datetime as dt
import gzip
import hashlib
import io
import json
from email.utils import format_datetime
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import append_history
import build_opendata
import build_pages
import fetch_lea_portal as portal
import fetch_prices as prices
import lea_archive
import price_engine as engine
import verify_freshness as gate

NOW = dt.datetime.fromisoformat("2026-12-25T12:00:51Z")
DAY = "2026-12-16"


def response(status, content=b"", retry=None):
    r = requests.Response()
    r.status_code = status
    r._content = content
    if retry is not None:
        r.headers["Retry-After"] = retry
    return r


def read(path):
    return json.loads(Path(path).read_bytes())


def keyed(stations):
    return {(s["network"], s["address"], s["municipality"]): s for s in stations}


class ScheduleTests(unittest.TestCase):
    def test_worker_and_workflow_agree_on_lea_only_slots(self):
        config = tomllib.loads((ROOT / "worker/wrangler.toml").read_text(encoding="utf-8"))
        self.assertCountEqual(config["triggers"]["crons"], [
            "0 4,5 * * *", "*/15 6-11 * * *", "0 12-22 * * *",
        ])
        workflow = (ROOT / ".github/workflows/update-prices.yml").read_text(encoding="utf-8")
        self.assertIn("inputs.lea_only == true", workflow)
        # Exercise the actual cron fields, including the midnight gap. The
        # browser has a separate live path, independent of both schedulers.
        for schedule, first, budget in (
            ("23 0-3,13,15,17,19,21,23 * * 1-5", 4, 10),
            ("23 0-6,8,10,12,14,16,18-21,23 * * 0,6", 6, 17),
        ):
            hours = set()
            for field in schedule.split()[1].split(","):
                bounds = list(map(int, field.split("-")))
                hours.update(range(bounds[0], bounds[-1] + 1))
            self.assertEqual(len(hours), budget)
            self.assertEqual(hours | set(range(first, 23)), set(range(24)))
            self.assertIn(f'- cron: "{schedule}"', workflow)
            self.assertIn(f"github.event.schedule == '{schedule}'", workflow)
        subprocess.run(["node", str(ROOT / "tests/test_price_schedule.js")], check=True)

    def test_github_dispatch_accepts_both_success_responses_and_flags_rejection(self):
        for status in (200, 204, 422):
            payload = {"last_cron_fire": "2026-12-25T12:00:46.254Z",
                       "last_dispatch": {"status": status, "source": "cron-lea"}}
            with self.subTest(status=status), patch.object(gate.sources, "WARNINGS", []), \
                    patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
                gate.sources.check_scheduler(NOW.astimezone(gate.sources.VILNIUS))
                self.assertEqual(len(gate.sources.WARNINGS), int(status == 422))
                if status == 422:
                    self.assertIn("422", gate.sources.WARNINGS[0])


class RefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def capture(day):
            path = ROOT / f"tests/fixtures/lea-public-202612{day}.json.gz"
            return gzip.decompress(path.read_bytes())
        cls.full = capture(16)
        cls.holiday = capture(25)
        if hashlib.sha256(cls.holiday).hexdigest() != "62a85e741c481545becf17a0dbfaddf8a0c74ba1bb49a51a8f3698603e13d86e":
            raise AssertionError("LEA holiday fixture changed")
        with patch.object(portal, "_download", return_value=json.loads(cls.full)):
            cls.base = engine.from_portal()

    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stations = tmp / "stations.json"
        for module, name, path in (
            (prices, "OUT_PATH", self.stations), (gate, "STATIONS", self.stations),
            (append_history, "STATIONS", self.stations), (append_history, "HIST", tmp / "history.json"),
            (prices, "DEBUG_PATH", tmp / "debug.json"), (portal, "OUT", tmp / "map.json"),
            (portal, "COOLDOWN", tmp / "retry.json"), (gate, "GAP_MARKER", tmp / "gap.json"),
            (gate, "OBSERVATION", tmp / "observation.json"),
            (gate.sources, "GATE_VERDICT", tmp / "verdict.json"),
            (gate.sources, "LEA_OBSERVATION", tmp / "observation.json"),
        ):
            self.enterContext(patch.object(module, name, path))
        self.get = self.enterContext(patch.object(portal.requests, "get"))
        self.sleep = self.enterContext(patch.object(portal.time, "sleep"))
        self.archive = self.enterContext(patch.object(lea_archive, "latest", side_effect=ValueError("offline")))
        self.clock = self.enterContext(patch.object(engine, "_now_utc", return_value=NOW))
        self.enterContext(patch.object(engine, "saurida_overlay", return_value=0))

    def test_one_map_for_full_price_coordinates_and_post_commit_verification(self):
        self.clock.return_value = dt.datetime.fromisoformat("2026-12-16T09:15:06Z")
        self.get.return_value = response(200, self.full)
        self.assertEqual(gate.refresh(), 0)
        self.assertEqual(gate.check_only(recorded=True), 0)
        self.assertEqual(read(self.stations)["updated"], DAY)
        self.assertEqual(read(portal.OUT)["count"], 759)
        self.get.assert_called_once()
        self.archive.assert_not_called()
        self.sleep.assert_not_called()

    def test_bad_quote_keeps_own_price_and_time_while_sibling_and_freshness_advance(self):
        self.clock.return_value = dt.datetime.fromisoformat("2026-12-16T09:15:06Z")
        prices.main([self.base])
        before = keyed(read(self.stations)["stations"])
        payload = json.loads(self.full)
        first = payload["data"][0]
        key = first["company"]["name"].strip(), first["address"].strip(), first["municipality"].strip()
        # A newer record is available on the same station. Only its valid fuel may advance.
        first["prices"]["dyzelinas"]["submitted_at"] = None
        first["prices"]["benzinas_95"] = next(
            q for item in payload["data"] if (q := item["prices"].get("benzinas_95"))
            and q["price"] and q["price"] != before[key]["petrol95"] and q["submitted_at"][11:] > "10:00:00")
        self.get.return_value = response(200, json.dumps(payload).encode())
        self.assertEqual(gate.refresh(), 0)
        self.assertEqual(gate.check_only(recorded=True), 0)
        self.get.assert_called_once()
        self.archive.assert_not_called()
        self.sleep.assert_not_called()
        current = read(self.stations)
        self.assertEqual(current["updated"], DAY)
        self.assertEqual(current["price_engine"]["selected"], "portal")
        self.assertNotIn("map_unavailable_since_utc", read(prices.DEBUG_PATH))
        station = keyed(current["stations"])[key]
        self.assertEqual(station["diesel"], before[key]["diesel"])
        self.assertEqual(station["fuel_updated"]["diesel"], before[key]["price_updated"])
        sibling = first["prices"]["benzinas_95"]
        self.assertEqual(station["petrol95"], sibling["price"])
        self.assertEqual(station["fuel_updated"]["petrol95"], sibling["submitted_at"].replace(" ", "T") + "+02:00")
        self.assertEqual(station["price_updated"], station["fuel_updated"]["petrol95"])
        self.assertNotIn("diesel", next(s for s in read(portal.OUT)["stations"]
                                        if s["address"] == key[1] and s["company"] == key[0])["prices"])

    def test_clustered_triggers_reuse_without_redating_or_skipping_a_due_day(self):
        self.clock.return_value = dt.datetime.fromisoformat("2026-12-16T09:15:06Z")
        self.get.return_value = response(200, self.full)
        gate.refresh(reuse_recent=True)
        snapshot = read(portal.OUT)
        snapshot["generated"] = self.clock.return_value.isoformat()
        portal.OUT.write_text(json.dumps(snapshot))
        before = portal.OUT.read_bytes(), self.stations.read_bytes()
        self.clock.return_value += dt.timedelta(minutes=4)
        self.assertEqual(gate.refresh(reuse_recent=True), 0)
        self.assertEqual(gate.check_only(recorded=True), 0)
        self.get.assert_called_once()
        self.assertEqual(before, (portal.OUT.read_bytes(), self.stations.read_bytes()))
        self.assertFalse(gate.recent_map("2026-12-15"))
        gate._note_gap("2026-12-17", DAY)
        self.assertFalse(gate.recent_map(DAY))
        gate._clear_gap()
        self.clock.return_value += dt.timedelta(minutes=1)
        self.assertFalse(gate.recent_map(DAY))

    def test_single_retry_then_recovery(self):
        for first, delay in ((response(429, retry="12"), 12), (response(429), 60),
                             (response(503, retry="5"), 5), (requests.Timeout(), 30)):
            with self.subTest(delay=delay):
                self.get.reset_mock()
                self.sleep.reset_mock()
                self.get.side_effect = [first, response(200, self.full)]
                self.assertEqual(engine.from_portal()["date"], DAY)
                self.assertEqual(self.get.call_count, 2)
                self.sleep.assert_called_once_with(delay)
                self.assertFalse(portal.COOLDOWN.exists())
        date = format_datetime(NOW + dt.timedelta(seconds=47), usegmt=True)
        self.assertEqual(portal._retry_seconds(date, NOW), 47)
        self.assertEqual(portal._retry_seconds("bad value", NOW), 60)

    def test_long_cooldown_skips_another_run_and_uses_workbook_if_due(self):
        self.get.return_value = response(429, retry="900")
        self.archive.side_effect = None
        self.archive.return_value = self.base["stations"], DAY
        self.assertEqual(gate.refresh(), 0)
        self.assertEqual(gate.check_only(recorded=True), 0)
        self.assertEqual(read(self.stations)["price_engine"]["selected"], "sharepoint")
        self.assertFalse(portal.OUT.exists())
        self.archive.assert_called_once()
        self.sleep.assert_not_called()
        self.assertTrue(portal.COOLDOWN.exists())
        with self.assertRaisesRegex(RuntimeError, "Retry-After"):
            portal.fetch_rows()
        self.get.assert_called_once()
        portal.COOLDOWN.write_text(json.dumps({"until": "2026-01-01T00:00:00Z"}))
        self.get.return_value = response(200, self.full)
        self.assertEqual(engine.from_portal()["date"], DAY)
        self.assertFalse(portal.COOLDOWN.exists())

    def test_repeated_429_and_failed_archive_leave_prices_and_map_unchanged(self):
        prices.main([self.base])
        before = self.stations.read_bytes(), portal.OUT.read_bytes()
        self.get.side_effect = [response(429, retry="7"), response(429, retry="300")]
        with self.assertRaises(SystemExit):
            gate.refresh()
        self.assertEqual(gate.check_only(recorded=True), 0)
        self.assertEqual(self.get.call_count, 2)
        self.sleep.assert_called_once_with(7)
        self.archive.assert_called_once()
        self.assertTrue(portal.COOLDOWN.exists())
        self.assertEqual(before, (self.stations.read_bytes(), portal.OUT.read_bytes()))
        self.assertIn("429", read(prices.DEBUG_PATH)["sources"][0]["error"])
        since = read(prices.DEBUG_PATH)["map_unavailable_since_utc"]
        with self.assertRaises(SystemExit):
            gate.refresh()
        self.assertEqual(self.get.call_count, 2)  # cooldown also covers the next job
        self.assertEqual(read(prices.DEBUG_PATH)["map_unavailable_since_utc"], since)
        def diagnostics(path):
            return read(prices.DEBUG_PATH if "debug" in str(path) else portal.OUT)
        with patch.object(gate.sources, "load", side_effect=diagnostics), \
                patch.object(gate.sources, "FAILURES", []), patch.object(gate.sources, "WARNINGS", []), \
                patch.object(gate.sources, "LEA_OBSERVATION", self.stations.with_name("none")):
            first = gate.sources.parse_utc(since)
            gate.sources.check_portal(first + dt.timedelta(minutes=45))
            self.assertEqual(gate.sources.FAILURES, [])
            gate.sources.check_portal(first + dt.timedelta(minutes=46))
            self.assertEqual(len(gate.sources.FAILURES), 1)
            self.assertIn("Intraday updates", gate.sources.FAILURES[0])
        prices.main([self.base])
        self.assertNotIn("map_unavailable_since_utc", read(prices.DEBUG_PATH))

    def test_lea_only_refresh_keeps_the_daily_gate_without_polling_other_providers(self):
        with patch.dict(gate.os.environ, {"LEA_ONLY": "true"}), \
                patch.object(gate.sources, "check_portal") as check_map, \
                patch.object(gate.sources, "check_stations") as check_prices, \
                patch.object(gate.sources, "check_history") as check_history, \
                patch.object(gate.sources, "check_price_engine"), \
                patch.object(gate.sources, "check_viada") as other, \
                patch.object(gate.sources, "check_scheduler") as network:
            gate.sources.run_all_checks(NOW)
            for check in (check_map, check_prices, check_history):
                check.assert_called_once_with(NOW)
            other.assert_not_called()
            network.assert_not_called()

    def test_partial_exact_matches_preserve_nulls_dates_and_national_history(self):
        prices.main([self.base])
        append_history.main()
        history = read(append_history.HIST)
        before = read(self.stations)
        old = keyed(before["stations"])
        self.get.return_value = response(200, self.holiday)
        gate.refresh()
        self.assertEqual(gate.check_only(recorded=True), 0)
        self.get.assert_called_once()
        self.archive.assert_called_once()  # Dec 16 is older than the required Dec 23
        after = read(self.stations)
        current = keyed(after["stations"])
        self.assertEqual(current.keys(), old.keys())
        self.assertEqual(after["updated"], DAY)
        self.assertEqual(after["publication_summary"], before["summary"])
        self.assertEqual(read(portal.OUT)["priced"], 256)
        self.assertFalse(gate.GAP_MARKER.exists())
        matched = unmatched = 0
        for row in json.loads(self.holiday)["data"]:
            key = row["company"]["name"].strip(), row["address"].strip(), row["municipality"].strip()
            for code, fuel in portal.FUELS.items():
                quote = row["prices"].get(code) or {}
                if key not in old:
                    unmatched += int(quote.get("price") is not None)
                    continue
                s = current[key]
                if quote.get("price") is None:
                    self.assertEqual(s.get(fuel), old[key].get(fuel))
                    continue
                matched += 1
                self.assertEqual(s[fuel], quote["price"])
                stamp = s.get("fuel_updated", {}).get(fuel, s["price_updated"])
                self.assertEqual(engine._parse_ts(stamp), engine._parse_ts(portal._timestamp(quote["submitted_at"])))
        self.assertEqual((matched, unmatched), (731, 1))  # one different operator/address since Dec 16
        self.assertEqual(after["price_engine"]["reports_applied"], matched)
        # Compare the real holiday response with the browser, including every
        # retained price and per-fuel timestamp, without any network calls.
        subprocess.run(["node", str(ROOT / "tests/test_live_prices.js")], check=True,
                       input=json.dumps(dict(before=before, after=after, now=NOW.isoformat())).encode())
        append_history.main()
        self.assertEqual(read(append_history.HIST), history)
        mixed = next(s for s in current.values() if s.get("fuel_updated") and s["price_updated"].startswith("2026-12-25"))
        self.assertEqual(build_opendata.public_rows([mixed])[0]["fuel_updated"], mixed["fuel_updated"])
        for f, stamp in mixed["fuel_updated"].items():
            self.assertIn(stamp, build_pages.row_source_html(mixed, f))
        gate.refresh()
        self.assertEqual(read(self.stations)["stations"], after["stations"])
        prices.main([self.base])  # delayed full map cannot overwrite newer reports
        delayed = keyed(read(self.stations)["stations"])
        for key, station in current.items():
            for fuel in engine.FUELS:
                if fuel in old[key]["fuels"]:
                    self.assertEqual(delayed[key][fuel], station[fuel])

    def test_rolling_map_can_mix_a_full_day_and_newer_individual_changes(self):
        # Combine observed rows from the Dec 16 and Dec 25 responses. There
        # are enough Dec 16 prices for national coverage even with this swap.
        prices.main([self.base])
        before = read(self.stations)
        append_history.main()
        history = read(append_history.HIST)
        payload = json.loads(self.full)
        key = lambda s: (s["company"]["name"], s["address"], s["municipality"])
        holiday = {key(s): s for s in json.loads(self.holiday)["data"]}
        earlier = next(s for s in payload["data"] if key(s) in holiday
                       and (holiday[key(s)]["prices"].get("dyzelinas") or {}).get("price")
                       and (s["prices"].get("dyzelinas") or {}).get("price")
                       and s["prices"]["dyzelinas"]["price"] != holiday[key(s)]["prices"]["dyzelinas"]["price"])
        new_diesel = holiday[key(earlier)]["prices"]["dyzelinas"]
        earlier["prices"]["dyzelinas"] = new_diesel
        with patch.object(portal, "_download", return_value=payload):
            mixed = engine.from_portal()
        self.assertEqual(mixed["date"], DAY)
        prices.main([mixed])
        after = read(self.stations)
        self.assertEqual(after["updated"], DAY)
        self.assertEqual(after["publication_summary"], before["summary"])
        identity = tuple(v.strip() for v in key(earlier))
        row = keyed(after["stations"])[identity]
        self.assertEqual(row["diesel"], new_diesel["price"])
        self.assertTrue(row["price_updated"].startswith("2026-12-25"))
        append_history.main()
        self.assertEqual(read(append_history.HIST), history)

        # A previous publication can also be newer than the majority date.
        # It must survive while the later reports still reach users.
        previous = dict(before, updated="2026-12-23")
        merged, day, meta = engine.resolve([mixed], previous)
        self.assertEqual(day, previous["updated"])
        self.assertEqual(meta["publication_summary"], previous["summary"])
        self.assertEqual(keyed(merged)[identity]["diesel"], new_diesel["price"])
        self.assertEqual(meta["reports_applied"], 1)

    def test_partial_correction_with_unchanged_lea_time(self):
        # Pasūduonės on 2026-12-23. Map captures 82ac2ea5 and 8702ccf3
        # differ at 10:01 and 10:16 UTC but both retain the 08:00 UTC record.
        identity = dict(network="UAB VIRŠI Lietuva", municipality="Marijampolės sav.",
                        address="Pasūduonės k., L.Taunio g. 3, 69331")
        stamp = "2026-12-23T10:00:00+02:00"
        previous = dict(identity, price_updated=stamp, price_src="portal",
                        petrol95=1.724, diesel=2.204, lpg=1.064, fuels=list(engine.FUELS))
        station = previous.copy()
        report = dict(identity, petrol95=1.704, diesel=2.084, lpg=1.064,
                      _ts=dict.fromkeys(engine.FUELS, engine._parse_ts(stamp)))

        def apply(row):
            return engine.apply_reports([station], [row], "2026-12-23")

        self.assertEqual(apply(report), 2)
        corrected = dict(previous, petrol95=1.704, diesel=2.084)
        self.assertEqual(station, corrected)
        self.assertEqual(apply(report), 0)
        self.assertEqual(apply(previous), 0)  # stored data cannot undo a live correction
        self.assertEqual(station, corrected)
        station = dict(previous, price_src="saurida")
        self.assertEqual(apply(report), 0)  # no equal-time override of an operator quote
        self.assertEqual(station["diesel"], previous["diesel"])
        self.assertEqual(station["price_src"], "saurida")

    def test_current_publication_skips_archive_and_cannot_mask_processing_error(self):
        prices.main([self.base])
        current = read(self.stations)
        current["updated"] = "2026-12-23"
        self.stations.write_text(json.dumps(current), encoding="utf-8")
        self.get.return_value = response(200, self.holiday)
        gate.refresh()
        self.assertEqual(gate.check_only(recorded=True), 0)
        self.archive.assert_not_called()
        self.get.assert_called_once()
        with patch.object(prices, "main", side_effect=OSError("write failed")), self.assertRaises(OSError):
            gate.refresh()
        self.assertEqual(gate.check_only(recorded=True), 1)
        with patch.object(gate.sources, "FAILURES", []), patch.object(gate.sources, "WARNINGS", []):
            gate.sources.check_portal(gate.sources.now_vilnius())
            self.assertTrue(any("failed to publish usable LEA data" in m for m in gate.sources.FAILURES))
        gate.sources.GATE_VERDICT.write_text("{}")
        self.assertEqual(gate.check_only(recorded=True), 0)
        gate.OBSERVATION.unlink()
        self.assertEqual(gate.check_only(recorded=True), 1)
