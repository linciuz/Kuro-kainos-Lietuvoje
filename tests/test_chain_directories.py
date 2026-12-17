"""Real 2026-12-17 FSCC directory contracts, reduced to public map fields."""
import copy
import datetime as dt
import gzip
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_chain_stations as chains
import verify_sources as verify


class ChainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = ROOT / "tests/fixtures/fscc_directories_20261217.json.gz"
        cls.docs = json.loads(gzip.decompress(fixture.read_bytes()))
        cls.now = chains.timestamp("2026-12-17T13:45:00Z")

    def test_worker_projection_and_dispatch(self):
        subprocess.run(["node", str(Path(__file__).with_suffix(".js"))], check=True)

    def test_direct_and_snapshot_preserve_identity_and_observation_time(self):
        for name, (slug, _, _) in chains.FSCC.items():
            raw = self.docs[slug]
            with patch.object(chains, "http_json", return_value=raw) as request:
                rows, source, stamp = chains.collect(
                    name, lambda: chains.fetch_fscc(name), [], None, self.now)
                self.assertIn(f"/{slug}/api/stations?pageSize=500", request.call_args.args[0])
            self.assertEqual((len(rows), source, stamp), (raw["total"], "direct", chains.iso(self.now)))
            self.assertTrue(all(r["network"] == name for r in rows))
            observed = "2026-12-17T11:30:51Z"
            doc = dict(raw, status="ok", fetched_utc=observed, checked_utc=observed)
            with patch.object(chains, "http_json", side_effect=[OSError("403"), doc]) as request:
                result = chains.collect(name, lambda: chains.fetch_fscc(name), [], None, self.now)
                self.assertEqual(request.call_args.args[0], chains.DIRECTORY_URL + slug)
            self.assertEqual(result, (rows, "cloudflare", observed))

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

    def test_failure_does_not_refresh_or_shrink_previous_directory(self):
        raw = self.docs["bp"]
        previous = chains.parse_fscc("Baltic Petroleum", raw)
        last = "2026-12-17T04:00:00Z"
        stamp = "2026-12-17T11:30:00Z"
        doc = dict(raw, status="ok", fetched_utc=stamp, checked_utc=stamp)
        for response in (
            OSError("timeout"), {}, dict(doc, status="HTTP 403"),
            dict(doc, data=doc["data"][1:]), dict(doc, checked_utc=last),
            dict(doc, total=84, data=doc["data"][:84]),
            *(dict(doc, checked_utc=value, fetched_utc=value) for value in (
                "2026-12-15T12:00:00Z", "2026-12-17T02:00:00Z",
                "2026-12-17T14:00:00Z", "2026-12-17T13:00:00", "")),
        ):
            with patch.object(chains, "http_json", side_effect=[response]), patch("builtins.print"):
                result = chains.collect("Baltic Petroleum", lambda: previous[:83], previous, last, self.now)
            self.assertEqual(result, (previous, "cached", last))

    def test_three_successes_do_not_hide_two_outages(self):
        data = json.loads((ROOT / "data/sources/chain_stations.json").read_bytes())
        stamp = chains.iso(self.now)
        data["generated"] = data["last_success_utc"] = stamp
        for name, info in data["source_health"].items():
            info.update(mode="direct", last_success_utc=stamp)
            if name in chains.FSCC:
                info.update(mode="cached", last_success_utc="2026-11-17T04:00:00Z")
        with patch.object(verify, "load", return_value=data), patch.object(verify, "FAILURES", []):
            verify.check_chain(self.now)
            self.assertEqual(len(verify.FAILURES), 2)
            for name in chains.FSCC:
                self.assertTrue(any(name in f for f in verify.FAILURES))
