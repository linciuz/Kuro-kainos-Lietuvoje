"""Last-resort LEA daily snapshot from the annual workbook linked by ena.lt."""

import datetime as dt
import io
import os
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests
from openpyxl import load_workbook

import fetch_prices as fp

ARCHIVE_PAGE = urljoin(fp.PAGE_URL, "/dk-pr-pr-duomenys/")
HEADERS = ("Įmonė", "Savivaldybė", "Adresas", "Degalų tipas", "Kaina (EUR/l)", "Pateikimo data")
FUELS = {"95 benzinas": "petrol95", "Dyzelinas": "diesel", "SND": "lpg"}


class _Links(HTMLParser):
    def __init__(self, content):
        super().__init__()
        self.urls = set()
        self.feed(content.decode("utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href")
        if tag == "a" and href:
            self.urls.add(urljoin(fp.PAGE_URL, href))


def _get(session, url):
    # SharePoint redirects to the download on the same tenant. Keep share
    # parameters out of exceptions, which the price engine publishes verbatim.
    host = urlsplit(url).netloc
    for _ in range(4):
        if urlsplit(url).scheme != "https" or urlsplit(url).netloc != host:
            raise ValueError("unexpected LEA download redirect")
        try:
            with session.get(url, headers={"User-Agent": fp.BROWSER_UA}, timeout=60,
                              allow_redirects=False, stream=True) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["Location"])
                    continue
                response.raise_for_status()
                content = bytearray()
                for block in response.iter_content(65536):
                    content.extend(block)
                    if len(content) > 32 * 1024 * 1024:
                        raise ValueError("LEA archive download too large")
                return content
        except requests.RequestException as exc:
            raise RuntimeError(f"LEA archive download failed ({type(exc).__name__})") from None
    raise ValueError("too many LEA archive redirects")


def _download():
    with requests.Session() as session:
        if ARCHIVE_PAGE not in _Links(_get(session, fp.PAGE_URL)).urls:
            raise ValueError("LEA no longer links its raw-data page")
        index = _get(session, ARCHIVE_PAGE)
        if os.getenv("LEA_JOB_WORKBOOK"):
            Path(os.environ["LEA_JOB_WORKBOOK"]).with_suffix(".html").write_bytes(index)
        links = [url for url in _Links(index).urls
                 if url.startswith("https://ltenergagen.sharepoint.com/:x:/")]
        if len(links) != 1:
            raise ValueError(f"expected one LEA workbook, found {len(links)}")
        link = links[0].split("#", 1)[0]
        return _get(session, link + ("&" if "?" in link else "?") + "download=1")


def _stations(rows):
    stations = {}
    for net, muni, addr, label, value, _ in rows:
        if not all(isinstance(s, str) and s.strip() for s in (net, muni, addr)) or label not in FUELS:
            raise ValueError("unknown station or fuel in LEA archive")
        net, muni, addr = net.strip(), muni.strip(), addr.strip()
        fuel = FUELS[label]
        text = str(value).strip().lower()
        if text == "neprekiauja":
            continue
        if text == "nepateikė":
            price = None
        else:
            if not re.fullmatch(r"[0-9]+(?:[.,][0-9]+)?", text):
                raise ValueError("invalid LEA archive price")
            price = round(float(text.replace(",", ".")), 3)
            if not 0.3 < price < 3.5:
                raise ValueError("invalid LEA archive price")
        station = stations.setdefault(fp.station_key(net, addr, muni), {
            "network": net, "address": addr, "municipality": muni, "locality": "",
            "petrol95": None, "diesel": None, "lpg": None, "fuels": []})
        # LEA publishes some Orlen rows twice, with no station ID to disambiguate.
        if fuel in station["fuels"]:
            if station[fuel] != price:
                raise ValueError("conflicting duplicate LEA station price")
            continue
        station["fuels"].append(fuel)
        station[fuel] = price
    return list(stations.values())


def _check_coverage(stations):
    priced = sum(any(s[f] is not None for f in FUELS.values()) for s in stations)
    if (priced < 400 or len({s["municipality"] for s in stations}) < 55
            or any(sum(s[f] is not None for s in stations) < 300 for f in ("petrol95", "diesel"))
            or not any(s["lpg"] is not None for s in stations)):
        raise ValueError(f"incomplete LEA archive snapshot ({priced} priced stations)")


def _rows(content, today):
    """Validate the workbook structure and dates before accepting any batch."""
    book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    try:
        if len(book.worksheets) != 1 or not re.fullmatch(r"DK-20\d\d", book.active.title):
            raise ValueError("unexpected LEA archive sheets")
        rows = book.active.iter_rows(min_row=7, max_col=6, values_only=True)
        if next(rows, None) != HEADERS:
            raise ValueError("unexpected LEA archive columns")
        for row in rows:
            stamp = row[5]
            if not isinstance(stamp, dt.datetime) or stamp.date() > today:
                raise ValueError("invalid LEA archive date")
            yield stamp.date(), row
    finally:
        book.close()


def _snapshot(content, today):
    """Keep only the newest date in memory. An incomplete final day fails closed."""
    newest, batch = None, []
    for day, row in _rows(content, today):
        if newest is None or day > newest:
            newest, batch = day, []
        if day == newest:
            if len(batch) >= 10000:
                raise ValueError("too many rows for one LEA archive day")
            batch.append(row)
    stations = _stations(batch)
    _check_coverage(stations)
    return stations, newest.isoformat()


def workbook():
    """Share a single attempt across price and history steps of the same full job."""
    cache = os.getenv("LEA_JOB_WORKBOOK")
    path = Path(cache) if cache else None
    if path:
        if path.exists():
            if not path.stat().st_size:
                raise RuntimeError("LEA archive was already unavailable in this run")
            return path.read_bytes()
        path.touch()  # A failed request must not be repeated in the history step.
    content = _download()
    if not content.startswith(b"PK\x03\x04"):
        raise ValueError("LEA archive link returned a non-Excel response")
    if path:
        path.write_bytes(content)
    return content


def latest():
    return _snapshot(workbook(), dt.datetime.now(ZoneInfo("Europe/Vilnius")).date())
