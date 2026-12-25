"""Regression checks for the LEA annual workbook fallback, entirely offline."""

import datetime as dt
import gzip
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import lea_archive as archive

# Excerpts from the DK-2026 workbook on 2026-12-16. The Mažeikiai rows
# occur twice in that day's snapshot, with exactly the same prices.
ORLEN = ("AB Orlen Baltics Retail", "Mažeikių r. sav.", "Mažeikiai, Žemaitijos g. 42, 89239")
KARTENA = ("I.Stonkuvienės prekybos įmonė", "Kretingos r. sav.", "Kartena, Kretingos g. 51, 97351")
DAY = dt.datetime(2026, 12, 16)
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

    def test_reject_cross_site_redirect_without_following_it(self):
        session = MagicMock()
        response = session.get.return_value.__enter__.return_value
        response.is_redirect = True
        response.headers = {"Location": "https://example.invalid/"}
        with self.assertRaisesRegex(ValueError, "redirect"):
            archive._get(session, archive.ARCHIVE_PAGE)
        session.get.assert_called_once()
