"""Real 2026-12-17 FSCC directory contracts, reduced to public map fields."""
import copy
import gzip
import json
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_chain_stations as chains
import verify_sources as verify
import fetch_lea_portal as portal
import merge_chain_coords


class ChainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = ROOT / "tests/fixtures/fscc_directories_20261217.json.gz"
        cls.docs = json.loads(gzip.decompress(fixture.read_bytes()))
        cls.now = chains.timestamp("2026-12-17T13:45:00Z")

        cls.last = "2026-12-17T04:00:00Z"
        cls.prior = {"last_success_utc": cls.last}
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.temp_map = Path(temp.name) / "lea.json"
        raw = ROOT / "tests/fixtures/lea-public-20261216.json.gz"
        with patch.object(portal.requests, "get") as get, patch.object(portal, "OUT", cls.temp_map):
            get.return_value.json.return_value = json.loads(gzip.decompress(raw.read_bytes()))
            portal.write_snapshot(portal.fetch_rows())
        cls.portal = json.loads(cls.temp_map.read_bytes())
        cls.portal["generated"] = "2026-12-17T13:40:00Z"
        cls.temp_map.write_text(json.dumps(cls.portal), encoding="utf-8")

    def test_forecourt_corrections_use_the_reviewed_source_for_each_exact_site(self):
        # The LEA pin is better for four sites. For the Viada franchise in
        # Elektrėnai, LEA places the pin on the road and the app is closer.
        targets = ("Gėlių g. 1A, 53335", "Pavilnės g. 1, 11236", "Margavos k., 54471",
                   "Sodų g. 1, 71136", "Dubijos g. 36, 26130")
        viada = chains.parse_fscc("Viada", self.docs["viadalt"])
        boost, = [s for s in viada if s["address"] == "Elektrėnai, Dubijos g. 36"]
        rows, expected = [], []
        for suffix in targets:
            lea, = [s for s in self.portal["stations"] if s["address"].endswith(suffix)]
            rows.append({"network": lea["company"], "address": lea["address"],
                         "municipality": lea["municipality"], **lea["prices"]})
            point = boost if lea["company"] == "UAB Boost Petrol" else lea
            expected.append({**rows[-1], "lat": point["lat"], "lon": point["lon"],
                             "coord_source": "verified", "approx": False})
        for _ in range(2):
            self.assertEqual(merge_chain_coords.apply_overrides(rows), len(targets))
            self.assertEqual(rows, expected)

    def test_direct_preserves_identity_and_observation_time(self):
        for name, (slug, _, _) in chains.FSCC.items():
            raw = self.docs[slug]
            with patch.object(chains, "http_json", return_value=raw) as request:
                rows, state = chains.collect(
                    name, lambda: chains.fetch_fscc(name), [], {}, self.now)
                self.assertIn(f"/{slug}/api/stations?pageSize=500", request.call_args.args[0])
            self.assertEqual(len(rows), raw["total"])
            self.assertEqual(state, {"mode": "direct", "last_success_utc": chains.iso(self.now)})
            self.assertTrue(all(r["network"] == name for r in rows))

    def test_reject_partial_duplicate_wrong_brand_or_bad_point(self):
        for slug, name in (("viadalt", "Viada"), ("bp", "Baltic Petroleum")):
            for field in ("partial", "duplicate", "brand", "city", "bounds", "empty", "wrong_type"):
                with self.subTest(slug=slug, field=field):
                    doc = copy.deepcopy(self.docs[slug])
                    row = doc["data"][0]
                    if field == "partial":
                        doc["data"].pop()
                    if field == "duplicate":
                        doc["data"][1] = row
                    if field == "brand":
                        row["brand"]["code"] = self.docs["viadalt" if slug == "bp" else "bp"]["data"][0]["brand"]["code"]
                    if field == "city":
                        row["city"] = [row["city"]]
                    if field == "bounds":
                        row["location"]["latitude"] = row["location"]["longitude"]
                    if field == "empty":
                        row["address"] = " "
                    if field == "wrong_type":
                        row["location"]["longitude"] = str(row["location"]["longitude"])
                    with self.assertRaises((ValueError, AttributeError)):
                        chains.parse_fscc(name, doc)

    def test_lea_fallback_keeps_operator_points_and_does_not_restamp_them(self):
        for name, (slug, _, _) in chains.FSCC.items():
            previous = chains.parse_fscc(name, self.docs[slug])
            with patch.object(chains, "LEA", self.temp_map), patch.object(
                    chains, "http_json", side_effect=OSError("403")), patch("builtins.print"):
                rows, state = chains.collect(name, lambda: chains.fetch_fscc(name),
                                             previous, self.prior, self.now)
            self.assertEqual(rows, previous)
            self.assertEqual((state["mode"], state["last_success_utc"]), ("lea", self.last))
            expected = (94, 74, 20) if slug == "bp" else (140, 132, 8)
            self.assertEqual((state["lea_count"], state["lea_exact"], state["lea_nearby_unconfirmed"]),
                             expected)
            self.assertEqual(state["lea_added"], 0)

    def test_missing_operator_entry_is_listed_once_without_becoming_a_chain_pin(self):
        from merge_chain_coords import match_chain_addresses
        previous = chains.parse_fscc("Baltic Petroleum", self.docs["bp"])
        lea = [s for s in self.portal["stations"] if s["brand"] == "Baltic Petroleum"]
        index, removed = match_chain_addresses(lea[:1], previous)[0][0]
        previous.remove(removed)
        rows, evidence = chains.lea_directory("Baltic Petroleum", self.portal, previous, self.now)
        self.assertEqual(evidence["lea_added"], 1)
        self.assertEqual(rows[:-1], previous)
        self.assertEqual(rows[-1]["source"], "lea-portal")
        self.assertEqual(rows[-1]["address"], lea[index]["address"])
        again, _ = chains.lea_directory("Baltic Petroleum", self.portal, rows, self.now)
        self.assertEqual(again, rows)
        with patch.object(chains, "LEA", self.temp_map):
            restored, state = chains.collect("Baltic Petroleum", lambda: previous + [removed],
                                             rows, self.prior, self.now)
        self.assertEqual(state["mode"], "direct")
        self.assertEqual(len(restored), len(rows))
        self.assertTrue(all(s["source"] == "fscc-api" for s in restored))

    def test_failed_or_old_sources_do_not_refresh_or_shrink_previous_directory(self):
        previous = chains.parse_fscc("Baltic Petroleum", self.docs["bp"])
        for case in ("truncated", "partial", "duplicate", "stale", "future", "no_time_zone",
                     "coordinates", "stale_brand", "missing", "wrong_source"):
            with self.subTest(case=case):
                doc = copy.deepcopy(self.portal)
                bp = [s for s in doc["stations"] if s["brand"] == "Baltic Petroleum"]
                if case == "truncated":
                    doc["stations"].pop()
                if case == "partial":
                    for s in bp[:14]:
                        s["brand"] = ""
                if case == "duplicate":
                    bp[1].update(bp[0])
                if case == "stale":
                    doc["generated"] = self.last
                if case == "future":
                    doc["generated"] = "2026-12-17T14:00:00Z"
                if case == "no_time_zone":
                    doc["generated"] = doc["generated"].rstrip("Z")
                if case == "coordinates":
                    bp[0]["lat"] = bp[0]["lon"]
                if case == "stale_brand":
                    for s in bp:
                        s["submitted_at"] = "2026-12-10T08:00:00Z"
                if case == "wrong_source":
                    doc["source_url"] = ""
                path = self.temp_map.with_name("damaged.json")
                if case == "missing":
                    path = path.with_name("absent.json")
                else:
                    path.write_text(json.dumps(doc), encoding="utf-8")
                with patch.object(chains, "LEA", path), patch("builtins.print"):
                    rows, state = chains.collect("Baltic Petroleum", lambda: previous[:83],
                                                 previous, self.prior, self.now)
                self.assertEqual(rows, previous)
                self.assertEqual(state, dict(self.prior, mode="cached"))

    def test_gate_requires_real_recent_lea_coverage_even_if_direct_snapshot_exists(self):
        data = json.loads((ROOT / "data/sources/chain_stations.json").read_bytes())
        stamp = chains.iso(self.now)
        data["generated"] = data["last_success_utc"] = stamp
        for name, state in data["source_health"].items():
            state.update(mode="direct", last_success_utc=stamp)
            if name in chains.FSCC:
                previous = chains.parse_fscc(name, self.docs[chains.FSCC[name][0]])
                _, evidence = chains.lea_directory(name, self.portal, previous, self.now)
                state.update(evidence, mode="lea", last_success_utc="2026-11-17T04:00:00Z")
        with patch.object(verify, "load", return_value=data), patch.object(verify, "FAILURES", []), \
                patch.object(verify, "WARNINGS", []):
            verify.check_chain(self.now)
            self.assertEqual(verify.FAILURES, [])
            self.assertEqual(len(verify.WARNINGS), 2)
            data["source_health"]["Viada"]["lea_checked_utc"] = "2026-12-08T11:00:00Z"
            data["source_health"]["Baltic Petroleum"]["lea_count"] -= 1
            verify.check_chain(self.now)
            self.assertEqual(len(verify.FAILURES), 2)

    def test_three_successes_do_not_hide_two_outages(self):
        data = json.loads((ROOT / "data/sources/chain_stations.json").read_bytes())
        stamp = chains.iso(self.now)
        data["generated"] = data["last_success_utc"] = stamp
        for name, info in data["source_health"].items():
            info = {"mode": "direct", "last_success_utc": stamp, "count": info["count"]}
            data["source_health"][name] = info
            if name in chains.FSCC:
                info.update(mode="cached", last_success_utc="2026-11-17T04:00:00Z")
        with patch.object(verify, "load", return_value=data), patch.object(verify, "FAILURES", []):
            verify.check_chain(self.now)
            self.assertEqual(len(verify.FAILURES), 2)
            for name in chains.FSCC:
                self.assertTrue(any(name in f for f in verify.FAILURES))
