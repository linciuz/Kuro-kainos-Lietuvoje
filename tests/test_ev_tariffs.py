"""Connector tariffs must not leak between tabs, power levels or operators."""
import datetime as dt
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from scripts import fetch_ev_chargers as ev


def tariff(tid, price, **fields):
    return {
        "id": tid, "country_code": "LT", "party_id": "ELD", "currency": "EUR", "tax_included": "YES",
        "elements": [{"price_components": [{"type": "ENERGY", "price": price, "vat": 21}]}],
        **fields,
    }


def location(evses, **fields):
    return {
        "id": "15842", "country_code": "LT", "party_id": "ELD",
        "coordinates": {"latitude": "54.74", "longitude": "25.20"},
        "operator": {"name": "Eldrive"}, "evses": evses, **fields,
    }


def connector(uid, standard, watts, tariff_id, **fields):
    return {"uid": uid, "connectors": [{
        "id": "1", "standard": standard, "max_electric_power": watts,
        "tariff_ids": [tariff_id], **fields,
    }]}


class EvTariffTests(unittest.TestCase):
    def fetch(self, locations, tariffs):
        with patch.object(ev, "getj", return_value={"data": tariffs}), \
             patch.object(ev, "getj_paged", return_value=locations):
            return ev.fetch_ocpi()

    def test_orders_pages_and_connector_power(self):
        ac = connector("ac", "IEC_62196_T2", 22000, "ac")
        dc = connector("dc", "IEC_62196_T2_COMBO", 200000, "dc")
        tariffs = [tariff("ac", .29), tariff("dc", .37)]
        a, = self.fetch([location([ac, dc]), location([ac])], tariffs)
        b, = self.fetch([location([ac]), location([dc, ac])], tariffs[::-1])
        self.assertEqual(a, b)
        self.assertEqual(a["sockets"], 2)
        self.assertEqual(a["power_kw"], 200)
        self.assertEqual([(c["standard"], c["power_kw"], c["price_kwh"]) for c in a["connectors"]],
                         [("CCS", 200, .37), ("Type 2", 22, .29)])

    def test_missing_and_conflicting_connector_prices(self):
        ac = connector("ac", "IEC_62196_T2", 22000, "missing")
        dc = connector("dc", "IEC_62196_T2_COMBO", 200000, "dc")
        changed_dc = connector("dc", "IEC_62196_T2_COMBO", 200000, "other")
        tariffs = [tariff("dc", .37), tariff("other", .33)]
        a, = self.fetch([location([ac, dc]), location([changed_dc])], tariffs)
        self.assertTrue(all(c["price_kwh"] is None for c in a["connectors"]))
        self.assertEqual(a["price"], .33)  # legacy source-health flag only

    def test_duplicate_tariff_id_belongs_to_correct_party(self):
        dc = connector("dc", "IEC_62196_T2_COMBO", 200000, "dc")
        site = location([dc], country_code="LT", party_id="ELD")
        a, = self.fetch([site], [tariff("dc", .37, country_code="LT", party_id="ELD"),
                                tariff("dc", .21, country_code="LT", party_id="ABC")])
        self.assertEqual(a["connectors"][0]["price_kwh"], .37)
        b, = self.fetch([site], [tariff("dc", .21, country_code="LT", party_id="ABC")])
        self.assertIsNone(b["connectors"][0]["price_kwh"])

    def test_tax_expiry_restrictions_and_extra_charges(self):
        now = dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc)
        self.assertEqual(ev.tariff_rates(tariff("x", .31, tax_included="NO"), now)[:2], (.31, .375))
        self.assertEqual(ev.tariff_rates(tariff("x", .31), now)[:2], (.31, .31))
        for fields in ({"tax_included": None}, {"type": "PROFILE_CHEAP"}, {"currency": "USD"},
                       {"start_date_time": "2027-01-01T00:00:00Z"},
                       {"end_date_time": "2026-01-01T00:00:00Z"},
                       {"min_price": {"after_taxes": 2}}):
            with self.subTest(fields=fields):
                self.assertIsNone(ev.tariff_rates(tariff("x", .31, **fields), now)[1])
        for extra in ({"restrictions": {"max_kwh": 10}}, {}):
            t = tariff("x", .31)
            t["elements"][0].update(extra)
            if not extra:
                t["elements"][0]["price_components"].append({"type": "TIME", "price": 1})
            self.assertIsNone(ev.tariff_rates(t, now)[1])
        self.assertEqual(ev.tariff_rates(
            tariff("x", .31, end_date_time="2027-01-01T00:00:00Z"), now)[2],
            "2027-01-01T00:00:00+00:00")

    def test_ignitis_prices_stay_with_connector_and_own_location(self):
        from io import BytesIO
        doc = {"ignitisChargingMap": {"locations": [{
            "latlng": [54.74, 25.20], "address": "A g. 2, Vilnius", "is_partner": False, "connectors": [
                {"type": "type2", "power": 22, "price": .29},
                {"type": "ccs2", "power": 200, "price": .37},
            ],
        }]}}
        with patch.object(ev.urllib.request, "urlopen", return_value=BytesIO(
                ('<script data-drupal-selector="drupal-settings-json">' + json.dumps(doc)
                 + '</script>').encode())):
            ignitis, = ev.fetch_ignitis()
        self.assertEqual([(r["power_kw"], r["price_kwh"]) for r in ignitis["connectors"]],
                         [(200, .37), (22, .29)])
        same = {**ignitis, "source": "vialietuva-ocpi", "operator": "Ignitis, UAB",
                "address": "A g. 2, Vilnius, Lithuania", "price": None}
        other = {**same, "operator": "Eldrive"}
        self.assertEqual(ev.separate_ignitis([other], [ignitis]), [ignitis])
        self.assertEqual(ev.separate_ignitis([same], [ignitis]), [])
        self.assertIsNone(same["price"])
        for flag in ("is_partner", "is_sale"):
            doc["ignitisChargingMap"]["locations"][0][flag] = True
            with patch.object(ev.urllib.request, "urlopen", return_value=BytesIO(
                    ('<script data-drupal-selector="drupal-settings-json">' + json.dumps(doc)
                     + '</script>').encode())):
                restricted, = ev.fetch_ignitis()
            self.assertTrue(all(c["price_kwh"] is None for c in restricted["connectors"]))
            doc["ignitisChargingMap"]["locations"][0][flag] = False

    def test_actual_list_map_and_sort_renderers(self):
        subprocess.run(["node", str(Path(__file__).with_name("test_ev_tariffs_ui.js"))], check=True)

    def test_worker_charging_point_totals(self):
        subprocess.run(["node", str(Path(__file__).with_name("test_ev_status.js"))], check=True)
