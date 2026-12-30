"""Seasonal absence must have two successful, independent official checks."""
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import fetch_viada_promos as promo
import should_commit
import verify_sources as gate


class ViadaSeasonalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (Path(__file__).parent / 'fixtures/viada_listing_20261006.html').read_text(encoding='utf-8')

    def test_wednesday_prices_above_two_euros_are_not_dropped(self):
        # ViadaPLUS offers for 18 and 25 November, in the website's dated format.
        # https://www.autoyas.com/LT/Unknown/385539654932956/VIADA-Lietuva
        url = promo.BASE + promo.WED_SLUG + '/'
        for day, diesel, petrol, lpg in (
            ('2026-11-18', '2,069', '1,599', '0,979'),
            ('2026-11-25', '2,049', '1,579', '0,959'),
        ):
            with self.subTest(day=day):
                text = (f'Pasiūlymas galioja: {day}<br>'
                        f'Dyzelinas – {diesel}&nbsp;Eur/l; '
                        f'Visas benzinas – {petrol} Eur/l; '
                        'Žymėtas dyzelinas (Dž) – 1,499 Eur/l; '
                        f'Dujos (LPG) – {lpg} Eur/l')
                offer = promo.parse_wednesday(text, url)
                self.assertEqual(offer['valid_date'], day)
                self.assertEqual(offer['prices'], {
                    'diesel': float(diesel.replace(',', '.')),
                    'petrol95': float(petrol.replace(',', '.')),
                    'lpg': float(lpg.replace(',', '.')),
                })
                active = self.refresh(day + 'T10:00:00Z', (offer, False), prior=False)
                self.assertEqual(active['wednesday'], offer)
                expired = self.refresh(day + 'T22:00:00Z', (offer, False), prior=False)
                self.assertNotIn('wednesday', expired)
                self.assertIsNone(promo.parse_wednesday(text.split('<br>')[1], url))

    def test_marked_diesel_or_out_of_range_prices_cannot_complete_an_offer(self):
        url = promo.BASE + promo.WED_SLUG + '/'
        text = ('Pasiūlymas galioja: 2026-11-25<br>Dyzelinas – 2,049 Eur/l; '
                'Žymėtas dyzelinas (Dž) – 1,499 Eur/l; ')
        for extra in ('', 'Benzinas – 3,500 Eur/l', 'Dujos (LPG) – 0,300 Eur/l'):
            with self.subTest(extra=extra):
                self.assertIsNone(promo.parse_wednesday(text + extra, url))

    def test_actual_listing_is_recognized_and_has_no_wednesday_offer(self):
        with patch.object(promo, '_http_get', return_value=(200, self.html)):
            slugs, verified = promo.discover_listing_slugs()
        self.assertTrue(verified)
        self.assertIn('nuolaidu-savaitgaliai', slugs)
        self.assertNotIn('super-treciadieniai', slugs)

    def test_cached_listing_cannot_prove_offer_absence(self):
        with patch.object(promo, '_http_get', side_effect=OSError('direct unavailable')), patch.object(promo, 'http_text', return_value=(200, self.html)):
            slugs, verified = promo.discover_listing_slugs()
        self.assertTrue(slugs)
        self.assertFalse(verified)

    def test_unrecognized_listing_identity_is_not_a_successful_check(self):
        with patch.object(promo, '_http_get', return_value=(200, self.html.replace('Akcijos | VIADA LT', 'Unavailable'))):
            _, verified = promo.discover_listing_slugs()
        self.assertFalse(verified)
        with patch.object(promo, '_http_get', return_value=(503, self.html)):
            self.assertFalse(promo.discover_listing_slugs()[1])

    def test_direct_404_confirms_removal_without_fallback(self):
        error = urllib.error.HTTPError(promo.BASE + 'super-treciadieniai/', 404, 'Not Found', {}, None)
        with patch.object(promo, '_http_get', side_effect=error), patch.object(promo, 'http_text') as fallback:
            self.assertEqual(promo.read_wednesday(), (None, True))
        fallback.assert_not_called()

    def test_fallback_404_does_not_confirm_direct_removal(self):
        error = urllib.error.HTTPError(promo.BASE + 'super-treciadieniai/', 404, 'Not Found', {}, None)
        with patch.object(promo, '_http_get', side_effect=OSError('direct unavailable')), patch.object(promo, 'http_text', side_effect=error):
            self.assertEqual(promo.read_wednesday(), (None, False))

    def test_loyalty_exclusions_and_fallback_error_pages_are_not_offers(self):
        # Text fragments from Viada's terms and standing offers on December 17.
        for text, expected in (("buitinių dujų balionus", False), ("Page not found", False),
                               ("-10 ct/l", True), ("-10 ct litrui", True),
                               ("degalams taikoma -10ct/l dydžio nuolaida", True)):
            with self.subTest(text=text), patch.object(promo, 'http_text', return_value=(200, text)):
                self.assertEqual(bool(promo.probe_promo(*promo.STANDING[0], "standing")), expected)
                self.assertEqual(bool(promo.probe_promo(*promo.STANDING[0], "listed")), expected)
                self.assertIsNone(promo.probe_promo(*promo.SEASONAL[0], "seasonal"))

    def test_listed_lidl_plus_deal_is_a_link_only(self):
        slug = "viada-klientams-nuolaidos-su-lidl-plus"
        title = "„VIADA“ KLIENTAMS - NUOLAIDOS SU „LIDL PLUS“"
        page = f"<title>{title} | VIADA LT</title>degalams taikoma -10ct/l dydžio nuolaida"
        with patch.object(promo, "http_text", return_value=(200, page)):
            self.assertEqual(promo.probe_promo(slug, slug, "listed"),
                             promo.pointer(slug, title, "listed"))
        self.assertIsNone(promo.parse_wednesday(page, promo.BASE + slug + "/"))

    def refresh(self, now, checked, *, listed=False, prior=True, links=True):
        # Dec 16 offer as published by the 21:56 UTC refresh.
        old = {"generated": "2026-12-16T21:56:30Z",
               "promos": [promo.pointer(s, t, "standing") for s, t in promo.STANDING] +
                         [promo.pointer(s, t, "seasonal") for s, t in promo.SEASONAL],
               "wednesday": {"valid_date": "2026-12-16", "url": promo.BASE + promo.WED_SLUG + "/",
                             "prices": {"diesel": 1.899, "petrol95": 1.529, "lpg": .899}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'viada.json'
            if prior:
                path.write_text(json.dumps(old), encoding="utf-8")
            with patch.object(promo, "OUT", str(path)), \
                    patch.object(promo, "discover_listing_slugs", return_value=([], listed)), \
                    patch.object(promo, "probe_promo", side_effect=promo.pointer if links else None,
                                 return_value=None), \
                    patch.object(promo, "read_wednesday", return_value=checked) as read:
                promo.main(dt.datetime.fromisoformat(now))
                read.assert_called_once()
            return json.loads(path.read_bytes())

    def test_repeated_viada_checks_do_not_replace_a_pages_build(self):
        # A repeat check 44 seconds later superseded Pages build 52682794791.
        path = 'data/sources/viada_promos.json'

        def changed(a, b, file=path):
            return should_commit.meaningful(json.dumps(a).encode(), json.dumps(b).encode(), file)

        offer = {"valid_date": "2026-12-30", "prices": {"diesel": 1.899, "petrol95": 1.519, "lpg": .899}}
        early = self.refresh("2026-12-30T04:56:12Z", (offer, False), prior=False)
        again = self.refresh("2026-12-30T04:56:56Z", (offer, False), prior=False)
        self.assertFalse(changed(early, again))
        self.assertTrue(changed(early, again, 'data/stations.json'))
        self.assertTrue(changed(early, dict(again, generated=early['generated'])))
        self.assertTrue(changed(early, dict(again, generated_stale_kept=True)))
        unknown = dict(again['wednesday_check'], status='unavailable')
        self.assertTrue(changed(early, dict(again, wednesday_check=unknown)))
        invalid = dict(again['wednesday_check'], checked='2026-12-30')
        self.assertTrue(changed(early, dict(again, wednesday_check=invalid)))
        self.assertTrue(changed(early, dict(again, wednesday=dict(offer, prices={'diesel': 1.899}))))

    def test_confirmed_absence_publishes_again_at_vilnius_midnight(self):
        def absent(when):
            return json.dumps(self.refresh(when, (None, True), prior=False, listed=True)).encode()

        for day, hour in (('2026-12-29', 22), ('2026-10-06', 21)):
            before = absent(f'{day}T{hour-1}:59:58Z')
            midnight = absent(f'{day}T{hour}:00:00Z')
            repeat = absent(f'{day}T{hour}:00:45Z')
            path = 'data/sources/viada_promos.json'
            self.assertTrue(should_commit.meaningful(before, midnight, path))
            self.assertFalse(should_commit.meaningful(midnight, repeat, path))

    def test_stale_wednesday_and_missing_seasonal_link_not_advertised_as_active(self):
        now = "2026-12-16T22:01:00Z"  # already Thursday in Lithuania
        expired = {"valid_date": "2026-12-16", "prices": {"diesel": 1.899, "petrol95": 1.529}}
        data = self.refresh(now, (expired, False))
        self.assertNotIn("wednesday", data)
        self.assertEqual(data["wednesday_check"]["status"], "unavailable")
        self.assertEqual([p["slug"] for p in data["promos"]], [s for s, _ in promo.STANDING])
        absent = self.refresh(now, (None, True), listed=True)
        self.assertEqual(absent["wednesday_check"]["status"], "no_announcement")

    def test_valid_december_offer_is_available_only_until_vilnius_midnight(self):
        source = promo.BASE + promo.WED_SLUG + "/"
        offer = {"valid_date": "2026-12-16", "url": source,
                 "prices": {"diesel": 1.899, "petrol95": 1.529, "lpg": .899}}
        data = self.refresh("2026-12-16T21:59:59Z", (offer, False), prior=False)
        self.assertEqual(data["wednesday"], offer)
        self.assertEqual(data["wednesday_check"]["status"], "announced")
        self.assertEqual(sum(p["slug"] == promo.WED_SLUG for p in data["promos"]), 1)
        next_day = self.refresh("2026-12-16T22:00:00Z", (offer, False), prior=False)
        self.assertNotIn("wednesday", next_day)
        self.assertFalse(any(p["slug"] == promo.WED_SLUG for p in next_day["promos"]))

    def test_outage_retains_only_current_dated_offer_and_original_success_time(self):
        current = self.refresh("2026-12-16T21:58:00Z", (None, False), links=False)
        self.assertEqual(current["wednesday"]["valid_date"], "2026-12-16")
        self.assertIn(promo.WED_SLUG, [p["slug"] for p in current["promos"]])
        later = self.refresh("2026-12-17T07:45:00Z", (None, False), links=False)
        self.assertNotIn("wednesday", later)
        self.assertEqual(later["count"], len(promo.STANDING))
        self.assertEqual(later["wednesday_check"]["status"], "unavailable")
        for data in (current, later):
            self.assertTrue(data["generated_stale_kept"])
            self.assertEqual(data["generated"], "2026-12-16T21:56:30Z")
        with self.assertRaises(RuntimeError):
            self.refresh("2026-12-17T07:45:00Z", (None, False), links=False, prior=False)

    def check_wednesday(self, payload):
        with patch.object(gate, 'load', return_value=payload), patch.object(gate, 'FAILURES', []), patch.object(gate, 'WARNINGS', []):
            gate.check_viada(dt.datetime(2026, 10, 7, 13, tzinfo=gate.VILNIUS))
            return list(gate.FAILURES)

    def test_same_day_proven_absence_passes_and_failed_or_old_checks_fail(self):
        payload = {'generated': '2026-10-07T09:30:00Z', 'promos': [], 'wednesday_check': {
            'status': 'no_announcement', 'checked': '2026-10-07T09:30:00Z',
            'listing_url': promo.LISTING, 'source_url': promo.BASE + 'super-treciadieniai/'}}
        self.assertEqual(self.check_wednesday(payload), [])
        for changes in ({'generated_stale_kept': True}, {'generated': '2026-10-06T09:30:00Z'}, {'wednesday_check': dict(payload['wednesday_check'], status='unavailable')}):
            with self.subTest(changes=changes):
                self.assertTrue(self.check_wednesday(dict(payload, **changes)))


if __name__ == '__main__':
    unittest.main()
