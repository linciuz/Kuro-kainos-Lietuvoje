"""Regression checks for the LEA annual workbook fallback, entirely offline."""

import datetime as dt
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import quote

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import lea_archive as archive
import append_history
import fetch_lea_history as history
import verify_sources

# Excerpts from the DK-2026 workbook on 2026-12-16. The Mažeikiai rows
# occur twice in that day's snapshot, with exactly the same prices.
ORLEN = ("AB Orlen Baltics Retail", "Mažeikių r. sav.", "Mažeikiai, Žemaitijos g. 42, 89239")
KARTENA = ("I.Stonkuvienės prekybos įmonė", "Kretingos r. sav.", "Kartena, Kretingos g. 51, 97351")
DAY = dt.datetime(2026, 12, 16)
# Source and viewer link on LEA's raw-data page on 2026-12-29.
ENA_FILE = "https://www.ena.lt/uploads/2026-EDAC/dk-degalinese-2026/DK-2026-12-29.xlsx"
VIEWER = "https://view.officeapps.live.com/op/view.aspx?src="
ROWS = [
    ("UAB Eniris", "Akmenės r. sav.", "Skabeikių k. 4, 85233", "SND", 0.889, dt.datetime(2026, 4, 8)),
    (*ORLEN, "SND", 0.989, DAY - dt.timedelta(days=1)),
    (*ORLEN, "Dyzelinas", 2.099, DAY - dt.timedelta(days=1)),
    (*ORLEN, "SND", 0.979, DAY),
    (*ORLEN, "Dyzelinas", 1.959, DAY),
    (*ORLEN, "95 benzinas", 1.589, DAY),
    (*KARTENA, "Dyzelinas", "nepateikė", DAY),
    (*KARTENA, "95 benzinas", "nepateikė", DAY),
]


def workbook(rows):
    wb = Workbook()
    wb.active.title = "DK-2026"
    for _ in range(6):  # LEA puts its header on row 7.
        wb.active.append([])
    wb.active.append(["Įmonė", "Savivaldybė", "Adresas", "Degalų tipas", "Kaina (EUR/l)", "Pateikimo data"])
    for row in rows:
        wb.active.append(row)
    stream = io.BytesIO()
    wb.save(stream)
    return stream.getvalue()


class ArchiveTests(unittest.TestCase):
    def test_non_excel_response_is_rejected(self):
        with patch.object(archive, "_download", return_value=b"<html>"):
            with self.assertRaisesRegex(ValueError, "non-Excel"):
                archive.latest()

    def test_only_final_day_with_exact_duplicates_and_unreported_fuels(self):
        rows = ROWS + ROWS[3:6]
        with patch.object(archive, "_check_coverage") as coverage:
            stations, date = archive._snapshot(workbook(rows), DAY.date())
        coverage.assert_called_once_with(stations)
        self.assertEqual(date, "2026-12-16")
        orlen, kartena = stations
        self.assertEqual((orlen["diesel"], orlen["lpg"], orlen["petrol95"]), (1.959, 0.979, 1.589))
        self.assertEqual(len(orlen["fuels"]), 3)
        self.assertEqual(kartena["fuels"], ["diesel", "petrol95"])
        self.assertIsNone(kartena["diesel"])

    def test_thin_day_conflicting_duplicates_future_and_bad_prices_refused(self):
        with self.assertRaisesRegex(ValueError, "incomplete"):
            archive._snapshot(workbook(ROWS), DAY.date())
        with self.assertRaisesRegex(ValueError, "conflicting"):
            archive._stations(ROWS[3:] + [(*ORLEN, "SND", 0.989, DAY)])
        with self.assertRaisesRegex(ValueError, "date"):
            archive._snapshot(workbook(ROWS), DAY.date() - dt.timedelta(days=1))
        for value in (True, -1.959, "nan", "inf", "unknown", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                archive._stations([(*ORLEN, "Dyzelinas", value, DAY)])

    def test_coverage_requires_broad_geography_and_all_fuels(self):
        fixture = ROOT / "tests/fixtures/fuelis-stations-20261006.json.gz"
        stations = json.loads(gzip.decompress(fixture.read_bytes()))["stations"]
        archive._check_coverage(stations)
        for partial in (stations[:399], stations[:500], *(
                [dict(s, **{fuel: None}) for s in stations] for fuel in archive.FUELS.values())):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                archive._check_coverage(partial)

    def test_discovery_only_accepts_the_single_official_excel_link(self):
        page = b'<a href="/dk-pr-pr-duomenys/">'
        share = b'<a href="https://ltenergagen.sharepoint.com/:x:/book?a=1&amp;b=2">'
        wrong = share.replace(b".com/", b".com.invalid/")
        with patch.object(archive, "_get", side_effect=[page, wrong + share, b""]) as get:
            archive._download()
        self.assertEqual(get.call_args.args[1], "https://ltenergagen.sharepoint.com/:x:/book?a=1&b=2&download=1")
        for links in (wrong, share + share.replace(b"/book", b"/other")):
            with patch.object(archive, "_get", side_effect=[page, links]), self.assertRaises(ValueError):
                archive._download()

    @patch.object(archive.dt, "datetime", wraps=dt.datetime)
    def test_ena_workbook_from_office_viewer_or_direct_link(self, clock):
        clock.now.return_value = dt.datetime(2026, 12, 29, 18)
        wrapper = VIEWER + quote(ENA_FILE, safe="")
        direct = ENA_FILE.removeprefix("https://www.ena.lt/")
        for href in (wrapper, ENA_FILE, direct, "/" + direct):
            with self.subTest(href=href):
                page = b'<a href="dk-pr-pr-duomenys/">'
                index = f'<a href="{href}">2026 m.</a>'.encode()
                with patch.object(archive, "_get", side_effect=[page, index, b"book"]) as get:
                    self.assertEqual(archive._download(), b"book")
                self.assertEqual([c.args[1] for c in get.call_args_list],
                                 [archive.fp.PAGE_URL, archive.ARCHIVE_PAGE, ENA_FILE])

    def test_compact_ena_date_published_on_december_30(self):
        compact = ENA_FILE.replace("2026-12-29", "20261230")
        # LEA linked the file through Office with a compact date and a viewer option.
        index = f'<a href="{VIEWER}{quote(compact, safe="")}&amp;wdOrigin=BROWSELINK">2026 m.</a>'
        links = archive._Links(index.encode()).urls | {ENA_FILE}
        day = dt.date(2026, 12, 30)
        self.assertEqual(archive._workbook_url(links, day), compact)
        self.assertEqual(archive._workbook_url(links, day.replace(day=29)), ENA_FILE)
        self.assertEqual(archive._workbook_url(links | {compact}, day), compact)
        with self.assertRaisesRegex(ValueError, "found 2"):
            archive._workbook_url(links | {compact.replace("20261230", "2026-12-30")}, day)
        for bad in ("20260230", "20261231", "2026-1230", "202612-30", "2026123"):
            with self.subTest(date=bad), self.assertRaises(ValueError):
                archive._workbook_url([compact.replace("20261230", bad)], day)

    def test_year_only_workbook_link_published_on_december_31(self):
        annual = ENA_FILE.replace("2026-12-29", "2026")
        today = dt.date(2026, 12, 31)
        viewer = VIEWER + quote(annual, safe="") + "&amp;wdOrigin=BROWSELINK"
        links = archive._Links(f'<a href="{viewer}">2026 m.</a>'.encode()).urls
        self.assertEqual(archive._workbook_url(links, today), annual)
        self.assertEqual(archive._workbook_url(links, dt.date(2027, 1, 1)), annual)
        self.assertEqual(archive._workbook_url(links | {annual}, today), annual)
        self.assertEqual(archive._workbook_url(links | {ENA_FILE}, today), ENA_FILE)
        first = ENA_FILE.replace("12-29", "01-01")
        self.assertEqual(archive._workbook_url(links | {first}, today), first)
        following = annual.replace("2026", "2027")
        options = links | {following, ENA_FILE}
        self.assertEqual(archive._workbook_url(options, today), ENA_FILE)
        self.assertEqual(archive._workbook_url(options, dt.date(2027, 1, 4)), following)
        with self.assertRaisesRegex(ValueError, "found 2"):
            archive._workbook_url(links | {annual.replace("EDAC", "duplicate")}, today)
        for bad in (following, annual.replace("www.ena.lt", "www.ena.lt.invalid"),
                    annual.replace("DK-2026", "DK-2026-12"), annual + "?other=1"):
            with self.subTest(link=bad), self.assertRaises(ValueError):
                archive._workbook_url([bad], today)

    def test_select_latest_distinct_ena_file_across_years(self):
        today = dt.date(2026, 12, 29)
        older = ENA_FILE.replace("2026", "2025")
        future = ENA_FILE.replace("2026", "2027")
        legacy = "https://ltenergagen.sharepoint.com/:x:/book"
        links = [older, ENA_FILE, VIEWER + quote(ENA_FILE, safe=""), legacy, future]
        self.assertEqual(archive._workbook_url(links, today), ENA_FILE)
        self.assertEqual(archive._workbook_url(links, today.replace(year=2027)), future)
        with self.assertRaises(ValueError):
            archive._workbook_url([ENA_FILE, ENA_FILE.replace("EDAC", "duplicate")], today)

    def test_unsafe_ambiguous_or_unrelated_excel_links_fail_closed(self):
        src = quote(ENA_FILE, safe="")
        for link in (VIEWER + src.replace("www.ena.lt", "www.ena.lt.invalid"),
                     VIEWER + src + "&src=" + src, VIEWER.replace(".com/", ".invalid/") + src,
                     VIEWER + src.replace("https", "http"), VIEWER + quote(src, safe=""),
                     ENA_FILE.replace("/uploads/", "/other/"), ENA_FILE.replace("EDAC", "EDAC/.."),
                     ENA_FILE.replace("www.", "guest@www."), ENA_FILE.replace(".lt/", ".lt:8000/"),
                     ENA_FILE.replace("DK-", "other-"), ENA_FILE.replace("12-29", "02-30"),
                     ENA_FILE.replace("12-29", "12-30")):
            with self.subTest(link=link), self.assertRaises(ValueError):
                archive._workbook_url([link], dt.date(2026, 12, 29))

    def test_reject_cross_site_redirect_without_following_it(self):
        session = MagicMock()
        response = session.get.return_value.__enter__.return_value
        response.is_redirect = True
        response.headers = {"Location": "https://example.invalid/"}
        with self.assertRaisesRegex(ValueError, "redirect"):
            archive._get(session, archive.ARCHIVE_PAGE)
        session.get.assert_called_once()


class HistoryTests(unittest.TestCase):
    # Dated values from www.ena.lt/Naujiena/ndk-20260622/ and ndk-20260623/.
    # The workbook disagrees on June 22 LPG. The following day agrees.
    calendar = (b'<a href="Naujiena/ndk-20260622/"><button>2026-06-22</button></a>'
                b'<a href="Naujiena/ndk-20260623"><button>2026-06-23</button></a>')
    fuel_values = {
        22: (("1,56", "1,839", "1,676"), ("1,659", "1,94", "1,757"), ("0,68", "0,959", "0,793")),
        23: (("1,569", "1,829", "1,720"), ("1,679", "1,94", "1,808"), ("0,68", "0,959", "0,799")),
    }

    @classmethod
    def setUpClass(cls):
        fixture = ROOT / "tests/fixtures/lea-morning-20260622-23.json.gz"
        raw = gzip.decompress(fixture.read_bytes())
        if hashlib.sha256(raw).hexdigest() != "5d5e64fce44fa6ddd6c18cd8a135951a0c60ca49683d53772db25817929919f4":
            raise AssertionError("LEA archive fixture changed")
        cls.content = workbook([(*r[:-1], dt.datetime.fromisoformat(r[-1])) for r in json.loads(raw)])

    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.trend = tmp / "history.json"
        self.enterContext(patch.object(append_history, "HIST", self.trend))
        self.enterContext(patch.dict(os.environ, {"LEA_JOB_WORKBOOK": str(tmp / "lea.xlsx")}))
        self.get = self.enterContext(patch.object(archive, "_get"))

    def release(self, day):
        parts = [f"2026&nbsp;06&nbsp;{day}"]
        for label, (low, high, avg) in zip(("Benzino", "Dyzelino", "SND"), self.fuel_values[day]):
            parts.append(f"{label} kainos degalinėse rytą svyravo nuo {low} Eur/l iki {high} Eur/l, "
                         f"o vidutinė {label} kaina siekė {avg} Eur/l.")
        return "<br/>".join(parts).encode()

    def test_recover_only_missing_consistent_days_reusing_the_price_download(self):
        self.get.side_effect = [
            b'<a href="/dk-pr-pr-duomenys/">',
            self.calendar + b'<a href="https://ltenergagen.sharepoint.com/:x:/book">',
            self.content, self.release(23), self.release(22),
        ]
        existing = [{"date": "2026-06-19"}, {"date": "2026-06-25"}]
        append_history.write_history(existing)
        self.assertEqual(archive.latest()[1], "2026-06-23")
        with patch("builtins.print") as log:
            history.main()
        self.assertTrue(any("workbook and daily release disagree" in str(c) for c in log.call_args_list))
        self.assertEqual(self.get.call_count, 5)
        restored = append_history.read_history()
        self.assertEqual([restored[0], restored[-1]], existing)
        self.assertEqual(len(restored), 3)
        self.assertEqual(restored[1]["date"], "2026-06-23")
        self.assertEqual(restored[1]["diesel"], {"avg": 1.808, "max": 1.94, "min": 1.679})
        self.assertEqual(verify_sources.history_gaps(restored), [dt.date(2026, 6, 22)])

    def test_no_download_on_complete_trend_including_weekends_and_lt_holidays(self):
        for dates in [("2026-06-19", "2026-06-22", "2026-06-23", "2026-06-25"),
                      ("2026-12-23", "2026-12-28")]:
            append_history.write_history([{"date": d} for d in dates])
            before = self.trend.read_bytes()
            with patch.object(history, "now_vilnius", return_value=dt.datetime(2026, 12, 28, 13)):
                history.main()
            self.assertEqual(self.trend.read_bytes(), before)
        self.get.assert_not_called()

    def test_published_history_gate_checks_the_actual_latest_entry(self):
        data = json.loads((ROOT / "data/price_history.json").read_bytes())
        stations = json.loads((ROOT / "data/stations.json").read_bytes())
        when = dt.datetime.fromisoformat(stations["updated"]).replace(tzinfo=verify_sources.VILNIUS)
        with patch.object(verify_sources, "FAILURES", []), patch.object(verify_sources, "WARNINGS", []), \
                patch.object(verify_sources, "load", side_effect=[data, stations] * 2):
            verify_sources.check_history(when)
            self.assertEqual(verify_sources.FAILURES, [])
            verify_sources.check_history(when - dt.timedelta(days=1))
            self.assertTrue(any("future date" in f for f in verify_sources.FAILURES))

    def test_history_gate_flags_gaps_and_rejects_bad_dates(self):
        data = {"history": [{"date": "2026-06-19"}, {"date": "2026-06-23"}]}
        stations = {"updated": "2026-06-23"}
        with patch.object(verify_sources, "FAILURES", []), patch.object(verify_sources, "WARNINGS", []), \
                patch.object(verify_sources, "load", side_effect=[data, stations] * 2):
            verify_sources.check_history(dt.datetime(2026, 6, 23))
            self.assertEqual(verify_sources.FAILURES, [])
            self.assertTrue(any("2026-06-22" in w for w in verify_sources.WARNINGS))
            data["history"][-1] = {}
            verify_sources.check_history(dt.datetime(2026, 6, 23))
            self.assertTrue(any("invalid" in f for f in verify_sources.FAILURES))

    def test_job_does_not_repeat_failed_workbook_request(self):
        self.get.side_effect = RuntimeError("archive unavailable")
        with self.assertRaises(RuntimeError):
            archive.latest()
        with self.assertRaisesRegex(RuntimeError, "already unavailable"):
            archive.workbook()
        self.get.assert_called_once()

    def test_wrong_date_ambiguous_summary_and_external_urls_rejected(self):
        day = dt.date(2026, 6, 23)
        with self.assertRaisesRegex(ValueError, "date"):
            history.release_summary(self.release(22), day)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            history.release_summary(self.release(23) + self.release(23).split(b"<br/>", 1)[1], day)
        self.assertFalse(history.Calendar(self.calendar.replace(b"Naujiena/", b"https://example.org/")).urls)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            history.Calendar(self.calendar.replace(b"2026-06-23", b"2026-06-22"))

    def test_invalid_history_is_preserved_instead_of_truncated(self):
        for original in (b'{', b'{"history":null}', b'{"history":[{"date":"2026-06-23"},{"date":"2026-06-22"}]}'):
            self.trend.write_bytes(original)
            with self.assertRaises(ValueError):
                history.main()
            self.assertEqual(self.trend.read_bytes(), original)
        self.get.assert_not_called()
