#!/usr/bin/env python3
"""Fill only gaps between recorded Lithuanian business days.

The old Power BI history table stopped at 2026-06-10. The LEA workbook
contains 10:00 prices, never a replacement for observed intraday reports.
"""

import datetime as dt
import os
import re
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

import requests

import append_history
import fetch_prices
import lea_archive
from verify_sources import history_gaps, now_vilnius


class Calendar(HTMLParser):
    """Map dated buttons in the LEA archive to their own news releases."""

    def __init__(self, content):
        super().__init__()
        self.link = None
        self.urls = {}
        self.feed(content.decode("utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href") or ""
            self.link = ("https://www.ena.lt/" + href.lstrip("/")
                         if re.fullmatch(r"/?Naujiena/[a-zA-Z0-9_-]+/?", href) else None)

    def handle_data(self, text):
        day = text.strip()
        if self.link and re.fullmatch(r"20\d\d-\d\d-\d\d", day):
            if self.urls.setdefault(day, self.link) != self.link:
                raise ValueError("conflicting LEA release links")

    def handle_endtag(self, tag):
        if tag == "a":
            self.link = None


def release_summary(content, day):
    """Use only the current day's three explicit price ranges and averages."""
    text = " ".join(unescape(re.sub(r"<[^>]+>", " ", content.decode("utf-8"))).split())
    if re.findall(r"\b20\d\d \d\d \d\d\b", text) != [day.strftime("%Y %m %d")]:
        raise ValueError("wrong or ambiguous LEA release date")
    price = r"(\d,\d{1,3}) Eur/l"
    summary = {}
    for label, fuel in (("benzino", "petrol95"), ("dyzelino", "diesel"), ("SND", "lpg")):
        matches = re.findall(
            rf"\b{label} kainos [^.!?]{{1,70}}svyravo nuo {price} iki {price}, "
            rf"o vidutinė {label} kaina (?:sudarė|siekė|buvo) {price}", text, re.I)
        if len(matches) != 1:
            raise ValueError(f"missing or ambiguous {fuel} range")
        low, high, avg = (float(x.replace(",", ".")) for x in matches[0])
        if not 0.3 < low <= avg <= high < 3.5:
            raise ValueError(f"invalid {fuel} range")
        summary[fuel] = {"min": low, "avg": avg, "max": high}
    return summary


def recover(days, today):
    """Keep only requested dates and validate each complete day independently."""
    batches = {d: [] for d in days}
    for day, row in lea_archive._rows(lea_archive.workbook(), today):
        if day in batches:
            if len(batches[day]) >= 10000:
                raise ValueError("too many rows for one LEA archive day")
            batches[day].append(row)

    with requests.Session() as session:
        cache = os.getenv("LEA_JOB_WORKBOOK")
        index = (Path(cache).with_suffix(".html").read_bytes() if cache
                 else lea_archive._get(session, lea_archive.ARCHIVE_PAGE))
        links = Calendar(index).urls
        requests_left = 5
        for day, rows in sorted(batches.items(), reverse=True):
            try:
                stations = lea_archive._stations(rows)
                lea_archive._check_coverage(stations)
                url = links.get(day.isoformat())
                if not url:
                    raise ValueError("dated release not listed")
                if not requests_left:
                    print("::warning::Further LEA history checks deferred to the next full run")
                    break
                requests_left -= 1
                reported = release_summary(lea_archive._get(session, url), day)
                computed = fetch_prices.summarize(stations)
                if any(computed[f][k] != v for f, stats in reported.items() for k, v in stats.items()):
                    raise ValueError("workbook and daily release disagree")
            except ValueError as exc:
                print(f"::warning::LEA history {day} left unchanged ({exc})")
                continue
            except RuntimeError as exc:
                print(f"::warning::Stopping LEA history checks after {exc}")
                break
            yield {"date": day.isoformat(), **reported}


def main():
    history = append_history.read_history()
    today = now_vilnius().date()
    if history and dt.date.fromisoformat(history[-1]["date"]) > today:
        raise ValueError("Future price history date")
    gaps = history_gaps(history)
    if not gaps:
        print("[history] No gaps between published dates. Skipping archive download.")
        return
    added = list(recover(gaps, today))
    if added:
        append_history.write_history(history + added)
        print("[history] Restored LEA morning summaries for", ", ".join(d["date"] for d in added))


if __name__ == "__main__":
    main()
