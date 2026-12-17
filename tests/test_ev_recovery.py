"""Exercise EV tariff identity and location refreshes with public December 2026 records."""
import datetime as dt
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import fetch_ev_chargers as ev
from scripts import verify_sources as gate
from tools.audit.review_ev_streetlights import reviewed_sites


FIXTURES = Path(__file__).with_name("fixtures")
NOW = dt.datetime.fromisoformat("2026-12-16T20:45:00+00:00")


class StreetlightTests(unittest.TestCase):
    # Kintų g. 13 in the 17 Dec public operator map and national registry.
    point = {"ocpi_id": "3682", "source": "vialietuva-ocpi", "operator": "In Balance grid, UAB",
             "name": "Kintų g. 13 (2) | Vilniaus apšvietimas | Inbalance grid",
             "address": "Kintų g. 13", "city": "Vilnius", "lat": 54.701895, "lon": 25.277332,
             "sockets": 1, "power_kw": 4.0, "price": 0.29}
    row = {"id": "dec5cc52-6bed-11f0-979b-067d641d3eb5", "publicity": 1, "totalPoints": 1,
           "name": "Kintų g. 13 (2) | Vilniaus apšvietimas", "availablePoints": 0,
           "location": {"city": "Vilnius", "street": "Kintų g. 13", "country": "LT",
                        "coordinates": {"latitude": 54.701895, "longitude": 25.277332}},
           "additionalInfo": "Svarbu žinoti: ši įkrovimo stotelė veikia tik tamsiuoju paros metu, "
                             "kai įjungtas gatvės apšvietimas."}

    def test_require_explicit_public_notice_and_unique_match(self):
        reviewed = reviewed_sites([self.row], [self.point])
        self.assertIn("3682", reviewed)
        self.assertEqual(reviewed_sites([{**self.row, "availablePoints": 1}], [self.point]), reviewed)
        for change in ({"additionalInfo": None}, {"publicity": 0}, {"totalPoints": 2}, {"name": ""}):
            self.assertEqual(reviewed_sites([{**self.row, **change}], [self.point]), {})
        self.assertEqual(reviewed_sites([self.row, self.row], [self.point]), {})
        self.assertEqual(reviewed_sites([self.row], [self.point, self.point]), {})

    def test_recheck_identity_without_altering_status_or_tariff(self):
        sites = reviewed_sites([self.row], [self.point])
        c = dict(self.point)
        ev.apply_streetlights([c], sites)
        self.assertEqual(c, {**self.point, "streetlight_only": True})
        for change in ({"source": "osm"}, {"operator": "Ignitis, UAB"}, {"name": "Kintų g. 13"},
                       {"lat": 54.702005}, {"sockets": 2}, {"power_kw": 22}, {"ocpi_id": "3683"}):
            other = {**c, **change}
            ev.apply_streetlights([other], sites)
            self.assertEqual(other, {**self.point, **change})
        ev.apply_streetlights([c], {})
        self.assertEqual(c, self.point)


class PriceRefreshTests(unittest.TestCase):
    def test_map_only_pin_yields_to_the_same_registered_site(self):
        manual = {"operator": "Enefit, UAB", "address": "Taikos g. 9", "city": "Radviliškis",
                  "lat": 55.8012095, "lon": 23.562891}
        registered = {**manual, "address": "Taikos g. 9, Radviliškis", "lat": 55.80121}
        self.assertTrue(ev.covered_by_registry(manual, [registered]))
        self.assertFalse(ev.covered_by_registry(manual, [{**registered, "operator": "Ignitis, UAB"}]))
        self.assertFalse(ev.covered_by_registry(manual, [{**registered, "lat": 55.80713, "lon": 23.541904}]))

    def test_only_one_success_per_tariff_window_including_midnight(self):
        health = {"ocpi": {"last_success_utc": "2026-12-17T06:13:49Z"}}
        self.assertFalse(ev.prices_due(health, dt.datetime.fromisoformat("2026-12-17T06:39:59Z")))
        self.assertTrue(ev.prices_due(health, dt.datetime.fromisoformat("2026-12-17T06:40:00Z")))
        health["ocpi"]["last_success_utc"] = "2026-12-17T06:40:00Z"
        self.assertFalse(ev.prices_due(health, dt.datetime.fromisoformat("2026-12-17T07:09:59Z")))
        self.assertTrue(ev.prices_due(health, dt.datetime.fromisoformat("2026-12-17T07:10:00Z")))
        self.assertTrue(ev.prices_due({}, NOW))
        self.assertTrue(ev.prices_due({"ocpi": {"last_success_utc": "bad"}}, NOW))
        midnight = {"ocpi": {"last_success_utc": "2026-12-16T23:59:00Z"}}
        self.assertFalse(ev.prices_due(midnight, dt.datetime.fromisoformat("2026-12-17T00:01:00Z")))
        self.assertTrue(ev.prices_due(midnight, dt.datetime.fromisoformat("2026-12-17T00:10:00Z")))
        with patch.object(ev, "prices_due", return_value=False), patch.object(ev, "fetch_ignitis") as get:
            ev.main(prices_only=True)
            get.assert_not_called()

    def test_price_refresh_preserves_map_and_rejects_bad_snapshots(self):
        # Replay the directory used by the app without contacting upstreams.
        original = json.loads((FIXTURES.parents[1] / "data/sources/ev_chargers.json").read_bytes())

        def sites(source):
            return [s for s in original["chargers"] if s["source"] == source]

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ev_chargers.json"
            out.write_text(json.dumps(original), encoding="utf-8")
            with patch.object(ev, "OUT", str(out)), patch.object(ev, "prices_due", return_value=True), \
                    patch.object(ev, "fetch_ignitis", return_value=sites("ignitis")), \
                    patch.object(ev, "fetch_datex"), \
                    patch.object(ev, "fetch_ocpi", return_value=sites("vialietuva-ocpi")) as ocpi, \
                    patch.object(ev, "fetch_osm") as osm, \
                    patch.object(ev, "ev_price_problems", return_value=[]) as gate_check:
                ev.main(prices_only=True)
                osm.assert_not_called()
                gate_check.assert_called_once()
                saved = out.read_bytes()
                refreshed = json.loads(saved)
                self.assertEqual(refreshed["source_health"]["osm"], original["source_health"]["osm"])
                self.assertEqual([s for s in refreshed["chargers"] if s["source"] == "osm"], sites("osm"))
                gate_check.return_value = ["incomplete"]
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    ev.main(prices_only=True)
                self.assertEqual(out.read_bytes(), saved)
                gate_check.return_value = []
                with patch.object(Path, "replace", side_effect=OSError("interrupted")):
                    with self.assertRaises(OSError):
                        ev.main(prices_only=True)
                self.assertEqual(out.read_bytes(), saved)
                self.assertFalse(out.with_suffix(".tmp").exists())
                ocpi.return_value = []
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    ev.main(prices_only=True)
                self.assertEqual(out.read_bytes(), saved)

    def test_full_refresh_does_not_redate_an_old_service_notice(self):
        data = json.loads((FIXTURES.parents[1] / "data/sources/ev_chargers.json").read_bytes())
        site = next(r for r in data["chargers"] if r.get("ocpi_id") and r["operator"] == "Ignitis, UAB")
        site["ignitis_service"] = "in_operation"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ev_chargers.json"
            out.write_text(json.dumps(data), encoding="utf-8")
            with patch.object(ev, "OUT", str(out)), patch.object(ev, "fetch_ignitis", return_value=[]), \
                    patch.object(ev, "fetch_datex", return_value={}), patch.object(ev, "fetch_osm", return_value=[]), \
                    patch.object(ev, "fetch_ocpi", return_value=[]):
                ev.main()
            refreshed = json.loads(out.read_bytes())
            self.assertFalse(refreshed["source_health"]["ocpi"]["live"])
            self.assertTrue(any(r.get("ocpi_id") == site["ocpi_id"] for r in refreshed["chargers"]))
            self.assertFalse(any("ignitis_service" in r for r in refreshed["chargers"]))


class OverpassTests(unittest.TestCase):
    # Two nodes from the 17 Dec 2026 Lithuania query, with nonessential tags omitted.
    nodes = [
        {"type": "node", "id": 1979357302, "lat": 54.7251076, "lon": 25.3421792,
         "tags": {"amenity": "charging_station", "access": "private"}},
        {"type": "node", "id": 3355421670, "lat": 54.6686506, "lon": 25.2345584,
         "tags": {"amenity": "charging_station", "name": "Fakto auto", "operator": "Fakto auto"}},
    ]
    count = {"type": "count", "id": 0, "tags": {"nodes": "2", "total": "2"}}

    @staticmethod
    def reply(rows, **fields):
        response = Mock()
        response.json.return_value = {"elements": rows, "osm3s": {
            "timestamp_osm_base": dt.datetime.now(dt.timezone.utc).isoformat()}, **fields}
        return response

    def test_bad_or_truncated_result_tries_the_next_mirror(self):
        complete = self.nodes + [self.count]
        for bad in (self.reply([]), self.reply(self.nodes), self.reply(complete[1:]),
                    self.reply([self.nodes[0], self.nodes[0], self.count]),
                    self.reply([{**self.nodes[0], "type": "way"}, *complete[1:]]),
                    self.reply([{**self.nodes[0], "lat": 56.6}, *complete[1:]]),
                    self.reply(complete, remark="runtime error"), ev.requests.Timeout()):
            with self.subTest(bad=bad), patch.object(ev.requests, "post",
                                                     side_effect=[bad, self.reply(complete)]) as post:
                public, = ev.fetch_osm()
                self.assertEqual(public["name"], "Fakto auto")
                self.assertEqual(public["source"], "osm")
                self.assertIsNone(public["price"])
                self.assertEqual([call.args[0] for call in post.call_args_list], ev.OVERPASS_MIRRORS[:2])
                query = post.call_args.kwargs["data"]["data"]
                self.assertIn('["ISO3166-1"="LT"]', query)
                self.assertTrue(query.endswith("node.stations(area.lt);out;out count;"))

    def test_old_or_future_extract_is_not_a_live_refresh(self):
        complete = self.nodes + [self.count]
        for age in (dt.timedelta(days=8), dt.timedelta(minutes=-6)):
            reply = self.reply(complete, osm3s={"timestamp_osm_base": (NOW - age).isoformat()})
            with self.subTest(age=age), patch.object(ev.requests, "post", return_value=reply):
                with self.assertRaisesRegex(ValueError, "timestamp"):
                    ev.overpass(NOW)

    def test_partial_responses_are_never_a_live_success(self):
        with patch.object(ev.requests, "post", return_value=self.reply(self.nodes[:1] + [self.count])):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                ev.fetch_osm()

    def test_hidden_ignitis_location_cannot_reappear_through_an_unmarked_osm_pin(self):
        # ABB at Parko g. 37 in Avižieniai, December 17 map snapshots.
        hidden = []
        loc = {"label": 'UAB "ABB" (Not public)', "visible": False,
               "latlng": ["54.762874", "25.1971619"]}
        doc = {"ignitisChargingMap": {"locations": [loc]}}
        html = '<script data-drupal-selector="drupal-settings-json">' + json.dumps(doc) + '</script>'
        node = {"id": 3571119693, "lat": 54.7627068, "lon": 25.1985082,
                "tags": {"amenity": "charging_station", "operator": "ABB"}}
        with patch.object(ev.urllib.request, "urlopen", return_value=BytesIO(html.encode())):
            self.assertEqual(ev.fetch_ignitis(hidden=hidden), [])
        with patch.object(ev, "overpass", return_value=[node, self.nodes[1]]):
            self.assertEqual([s["name"] for s in ev.fetch_osm(hidden)], ["Fakto auto"])
            node["tags"]["access"] = "yes"
            self.assertEqual(len(ev.fetch_osm(hidden)), 2)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        data = json.loads((FIXTURES / "ev_20261216.json").read_text(encoding="utf-8"))
        self.ibg, self.ign = data["locations"]
        self.tariffs = data["tariffs"]
        self.map_site = data["ignitis"]
        self.xml = (FIXTURES / "ev_datex_20261216.xml").read_text(encoding="utf-8")

    def datex(self, xml=None):
        with patch.object(ev.urllib.request, "urlopen", return_value=BytesIO((xml or self.xml).encode())):
            return ev.fetch_datex(NOW)

    def map_rates(self, sites=None):
        return self.map_data(sites)[1]

    def map_data(self, sites, services=None):
        obj = {"ignitisChargingMap": {"locations": sites or [self.map_site]}}
        html = '<script data-drupal-selector="drupal-settings-json">' + json.dumps(obj) + '</script>'
        rates = {}
        with patch.object(ev.urllib.request, "urlopen", return_value=BytesIO(html.encode())):
            locations = ev.fetch_ignitis(rates, services=services)
        return locations, rates

    def test_site_state_matches_every_connector_across_pages_without_changing_rates(self):
        first, *rest = self.ign["evses"]
        pages = [{**self.ign, "evses": points} for points in ([first], rest)]
        unchanged = self.fetch(self.ign)[0]
        for status in ("in_operation", "under_repair"):
            services = {}
            self.map_data([{**self.map_site, "status": status}], services)
            for records in ([self.ign], pages, pages[::-1] + pages):
                row, = self.fetch(*records, services=services)
                self.assertEqual(row.pop("ignitis_service"), status)
                self.assertEqual(row, unchanged)

    def test_service_rejects_ambiguous_incomplete_or_conflicting_data(self):
        direct = self.map_site
        one, *other = direct["connectors"]
        for records in (
                [direct, {**direct, "visible": False}], [{**direct, "visible": False}],
                [{**direct, "connectors": other}], [{**direct, "status": None}],
                [{**direct, "address": ""}], [{**direct, "address": self.ibg["address"]}],
                [{**direct, "latlng": direct["latlng"][::-1]}],
                *[[{**direct, "connectors": [{**one, **missing}] + other}]
                  for missing in ({"type": None}, {"power": None}, {"label": None})]):
            services = {}
            self.map_data(records, services)
            self.assertNotIn("ignitis_service", self.fetch(self.ign, services=services)[0])

        services = {}
        self.map_data([direct], services)
        first, *rest = self.ign["evses"]
        for page in (
                {"publish": False}, {"id": self.ibg["id"]}, {"party_id": "IBG"},
                {"operator": self.ibg["operator"]}, {"country_code": None},
                {"coordinates": {}}, {"address": ""}, {"coordinates": self.ibg["coordinates"]},
                {"evses": [{**first, "physical_reference": rest[0]["physical_reference"]}]},
                {"evses": [{**first, "uid": None, "evse_id": None}]},
                {"evses": [{**first, "connectors": []}]},
                {"evses": [{**first, "connectors": [{**first["connectors"][0], "max_electric_power": 0}]}]}):
            conflict = {**self.ign, **page}
            for records in ([self.ign, conflict], [conflict, self.ign]):
                for row in self.fetch(*records, services=services):
                    self.assertNotIn("ignitis_service", row)
        self.assertNotIn("ignitis_service", self.fetch({**self.ign, "evses": rest}, services=services)[0])

    def test_hidden_map_records_never_add_a_pin_or_allow_an_ambiguous_label(self):
        hidden = {**self.map_site, "visible": False}
        self.assertEqual(self.map_data([hidden])[0], [])
        for records in ([hidden, self.map_site], [self.map_site, hidden]):
            pins, rates = self.map_data(records)
            self.assertEqual(len(pins), 1)
            self.assertTrue(rates)
            self.assertTrue(all(rate is None for rate in rates.values()))

    def fetch(self, *sites, **kwargs):
        with patch.object(ev, "getj", return_value={"status_code": 1000, "data": self.tariffs}), \
             patch.object(ev, "getj_paged", return_value=sites):
            return ev.fetch_ocpi(**kwargs)

    def test_ocpi_pages_advance_before_location_grouping(self):
        def page(rows, total="2", limit="1"):
            response = BytesIO(json.dumps({"data": rows, "status_code": 1000}).encode())
            response.headers = {"X-Total-Count": total}
            if limit is not None:
                response.headers["X-Limit"] = limit
            return response

        with patch.object(ev.urllib.request, "urlopen", side_effect=[page([self.ibg]), page([])]):
            with self.assertRaisesRegex(ValueError, "1 of 2"):
                ev.getj_paged(ev.OCPI_LOCATIONS)
        with patch.object(ev.urllib.request, "urlopen", side_effect=[page([self.ibg]), page([self.ign])]):
            self.assertEqual(ev.getj_paged(ev.OCPI_LOCATIONS), [self.ibg, self.ign])
        # A page may contain several rows grouped into one location.
        replies = [page([self.ibg], "3", "2"), page([self.ign], "3", "2")]
        with patch.object(ev.urllib.request, "urlopen", side_effect=replies) as get:
            self.assertEqual(ev.getj_paged(ev.OCPI_LOCATIONS), [self.ibg, self.ign])
            self.assertIn("offset=2&", get.call_args.args[0].full_url)
        # Via Lietuva normally omits X-Limit.
        replies = [page([self.ibg], "3", None), page([self.ign], "3", None)]
        with patch.object(ev.urllib.request, "urlopen", side_effect=replies) as get:
            self.assertEqual(ev.getj_paged(ev.OCPI_LOCATIONS, page=2), [self.ibg, self.ign])
            self.assertIn("offset=2&", get.call_args.args[0].full_url)
        for bad in (page([self.ign], "3"), page([self.ign], "2", "0")):
            with patch.object(ev.urllib.request, "urlopen", side_effect=[page([self.ibg]), bad]):
                with self.assertRaises(ValueError):
                    ev.getj_paged(ev.OCPI_LOCATIONS)

    def test_retired_points_do_not_add_sockets_or_tariffs(self):
        # Via Lietuva, Vaitkaus g. 13 in Vilnius, 2026-12-17. One retired
        # point, one temporarily out of order. Neither has a verified rate.
        loc = {"id": 4179, "country_code": "LT", "party_id": "IBG",
               "coordinates": {"latitude": "54.6994650", "longitude": "25.2284300"}}
        plug = {"standard": "IEC_62196_T2", "max_electric_power": 4000,
                "tariff_ids": ["3c382124-6bed-11f0-be3b-06130e411a19"]}
        removed = {"uid": 72102, "status": "REMOVED", "last_updated": "2026-12-17T11:31:14",
                   "connectors": [{**plug, "id": 710050}]}
        down = {"uid": 72339, "status": "OUTOFORDER", "last_updated": "2026-11-25T02:56:17",
                "connectors": [{**plug, "id": 710288}]}
        site, = self.fetch({**loc, "evses": [removed, down]})
        self.assertEqual(site["sockets"], 1)
        self.assertEqual(site["connectors"], [
            {"standard": "Type 2", "power_kw": 4, "price_kwh": None, "count": 1}])
        self.assertEqual(self.fetch({**loc, "evses": [removed]}), [])

    def test_conflicting_retirement_at_same_time_is_order_independent(self):
        # Two readings from IKI Aleksotas on 2026-12-17.
        loc = {"id": 507, "country_code": "LT", "party_id": "IBG",
               "coordinates": {"latitude": "54.8626250", "longitude": "23.8861460"}}
        point = {"uid": 1680, "last_updated": "2026-12-16T17:13:07"}
        retired = {**loc, "evses": [{**point, "status": "REMOVED"}]}
        offline = {**loc, "evses": [{**point, "status": "OUTOFORDER"}]}
        self.assertEqual(self.fetch(retired, offline), [])
        self.assertEqual(self.fetch(offline, retired), [])
        self.assertEqual(self.fetch(offline)[0]["sockets"], 1)

    def test_foreign_party_ignored_then_exact_rates_recovered(self):
        rows = self.fetch(self.ibg, self.ign)
        self.assertTrue(all(o["price"] is None for o in rows))
        ibg, ign = self.fetch(self.ibg, self.ign, self.ign, datex=self.datex(), ignitis_rates=self.map_rates())
        self.assertEqual(ibg["connectors"], [{
            "standard": "Type 2", "power_kw": 4, "price_kwh": .29, "count": 1,
            "price_source": "datex", "valid_until": "2026-12-20T13:59:15+00:00",
        }])
        self.assertEqual([(c["standard"], c["power_kw"], c["price_kwh"]) for c in ign["connectors"]],
                         [("CCS", 45, .35), ("CHAdeMO", 45, .35), ("Type 2", 43, .29)])
        self.assertTrue(all(c["price_source"] == "ignitis" and c["valid_until"] for c in ign["connectors"]))

    def test_datex_rejects_mixed_incomplete_conditional_or_stale_tariffs(self):
        value = '<com:value lang="lt">0.29 €/kWh</com:value>'
        start = self.xml.index("<egi:connector>")
        connector = self.xml[start:self.xml.index("</egi:connector>") + len("</egi:connector>")]
        doubled = self.xml.replace(connector, connector * 2)
        self.assertTrue(self.datex(doubled.replace(value, value * 2)))
        self.assertFalse(self.datex(doubled))
        self.assertFalse(self.datex(doubled.replace(value, value + value.replace("0.29", "0.39"))))
        for before, after in [
            ("0.29 €/kWh", "6 €/val. parkavimo mokestis + 0.29 €/kWh"),
            ("<validPeriod/>", "<validPeriod><recurringTimePeriodOfDay/></validPeriod>"),
            ("2026-12-16T15:59", "2026-12-10T15:59"), ("2025-08-11", "2027-08-11"),
            ("EUR", "USD"), ("pricePerDeliveryUnit", "free"),
            ("</fac:energyPricingPolicy>", "<fee/></fac:energyPricingPolicy>"),
        ]:
            with self.subTest(field=after):
                self.assertFalse(self.datex(self.xml.replace(before, after)))
        with self.assertRaises(ValueError):
            self.datex(self.xml.replace("2026-12-16T22:27", "2026-12-08T22:27"))

    def test_datex_requires_the_same_station_point_operator_type_and_power(self):
        for before, after in [
            ("EGI-ST-3808", "EGI-ST-3809"), ("LT-IBG-E-0174", "LT-IBG-E-0175"),
            ("In Balance grid, UAB", "Ignitis, UAB"), ("54.7178030", "54.7188030"),
            ("Type 2", "CCS (Combo 2)"), (">4</egi:maxPowerAtSocket>", ">22</egi:maxPowerAtSocket>"),
        ]:
            with self.subTest(field=before):
                record, = self.fetch(self.ibg, datex=self.datex(self.xml.replace(before, after)))
                self.assertIsNone(record["price"])
                self.assertIsNone(record["connectors"][0]["price_kwh"])

    def test_ignitis_refuses_duplicates_other_operators_and_conditional_sites(self):
        for fields in ({"is_partner": True}, {"is_sale": True}, {"visible": False},
                       {"status": "under_repair"}, {"latlng": [54.696, 25.258]}, {"address": "K. Ulvydo g. 4"}):
            with self.subTest(fields=fields):
                rates = self.map_rates([{**self.map_site, **fields}])
                self.assertIsNone(self.fetch(self.ign, ignitis_rates=rates)[0]["price"])
        duplicate = self.map_rates([self.map_site, self.map_site])
        self.assertIsNone(self.fetch(self.ign, ignitis_rates=duplicate)[0]["price"])
        rates = self.map_rates()
        for fields in ({"party_id": "IBG"}, {"country_code": "LV"}, {"publish": False},
                       {"operator": self.ibg["operator"]}):
            self.assertIsNone(self.fetch({**self.ign, **fields}, ignitis_rates=rates)[0]["price"])
        two = self.fetch(self.ign, {**self.ign, "id": 322}, ignitis_rates=rates)
        self.assertTrue(all(s["price"] is None for s in two))

    def test_ignitis_requires_exact_physical_connector(self):
        for change in ({"label": "1002-04"}, {"power": 44.99}, {"type": "type2"}, {"price": None}):
            with self.subTest(change=change):
                first, *rest = self.map_site["connectors"]
                rates = self.map_rates([{**self.map_site, "connectors": [{**first, **change}, *rest]}])
                site, = self.fetch(self.ign, ignitis_rates=rates)
                self.assertEqual([c["price_kwh"] for c in site["connectors"]], [.35, None, .29])

    def test_existing_tariffs_are_never_overridden_or_deconditioned(self):
        rate = next(t for t in self.tariffs if t["id"] == "5")
        self.tariffs.append({**rate, "party_id": "IGN", "tax_included": "YES"})
        site, = self.fetch(self.ign, ignitis_rates=self.map_rates())
        self.assertEqual([c["price_kwh"] for c in site["connectors"]], [.27, .27, .29])
        self.tariffs[-1]["elements"][0]["restrictions"] = {"max_duration": 900}
        site, = self.fetch(self.ign, ignitis_rates=self.map_rates())
        self.assertEqual([c["price_kwh"] for c in site["connectors"]], [None, None, .29])
        self.ign["evses"][-1]["connectors"][0]["tariff_ids"].append("5")
        site, = self.fetch(self.ign, ignitis_rates=self.map_rates())
        self.assertTrue(all(c["price_kwh"] is None for c in site["connectors"]))

    def test_no_operator_or_empty_tariff_feed_cannot_be_used(self):
        self.tariffs = [{**t, "party_id": None} for t in self.tariffs]
        with self.assertRaises(ValueError):
            self.fetch(self.ign, ignitis_rates=self.map_rates())
        self.tariffs = []
        with self.assertRaises(ValueError):
            self.fetch(self.ibg, datex=self.datex())

    def test_conflicting_physical_readings_drop_the_supplement(self):
        changed = {**self.ibg, "evses": [{**self.ibg["evses"][0], "evse_id": "IBG-E-0175-A"}]}
        site, = self.fetch(self.ibg, changed, datex=self.datex())
        self.assertIsNone(site["price"])
        self.assertIsNone(site["connectors"][0]["price_kwh"])

    def test_coverage_gate_counts_official_records_only_and_requires_native_rates(self):
        def verify(priced, source, hours=96):
            ocpi = {"source": "vialietuva-ocpi", "price": .29,
                    "connectors": [{"price_kwh": .29, "price_source": source,
                                    "valid_until": (NOW + dt.timedelta(hours=hours)).isoformat()}]}
            chargers = ([ocpi] * priced + [{**ocpi, "price": None, "connectors": []}] * (1000 - priced)
                        + [{"source": "ignitis", "price": .35}] * 100)
            data = {"chargers": chargers, "generated": NOW.isoformat(), "ocpi_count": 1000,
                    "with_price": priced + 100}
            with patch.object(gate, "load", return_value=data), patch.object(gate, "FAILURES", []):
                gate.check_ev(NOW)
                return gate.FAILURES
        self.assertFalse(verify(500, None))
        self.assertIn("<50%", verify(499, None)[0])
        self.assertIn("native OCPI", verify(600, "datex")[0])
        self.assertIn("<50%", verify(600, "datex", hours=-1)[0])
