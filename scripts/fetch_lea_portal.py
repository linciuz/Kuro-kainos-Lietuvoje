#!/usr/bin/env python3
"""LEA's public station map, shared by the price, coordinate and freshness jobs."""

import datetime as dt
import json
import math
import os
import re
import sys
import time
from collections import defaultdict
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

SITE = "https://degalukainos.ena.lt/"
API = "https://api-degalukainos.ena.lt/api/v1/public/prices/latest"
OUT = os.path.join("data", "sources", "lea_portal.json")
UA = "fuelis-lt/1.0 (+https://fuelis.lt; Lithuanian fuel price app)"
FUELS = {"benzinas_95": "petrol95", "dyzelinas": "diesel", "snd": "lpg"}
LT_BBOX = (53.8, 56.5, 20.9, 26.9)
VILNIUS = ZoneInfo("Europe/Vilnius")
MIN_PUBLICATION_STATIONS = 400
COOLDOWN = Path("data/_lea_retry.json")
MAX_WAIT = 120


def _retry_seconds(value, now):
    """Retry-After may be delay seconds or an HTTP date."""
    try:
        if value and len(value.strip()) <= 10 and value.strip().isdigit():
            return max(1, int(value))
        return max(1, math.ceil((parsedate_to_datetime(value) - now).total_seconds()))
    except (ValueError, TypeError, AttributeError, OverflowError):
        return 60


def _download():
    """Respect LEA's cooldown even across scheduled runs. Retry at most once."""
    try:
        until = dt.datetime.fromisoformat(json.loads(COOLDOWN.read_bytes())["until"])
        if until > dt.datetime.now(dt.timezone.utc):
            raise RuntimeError(f"LEA Retry-After still active until {until.isoformat()}")
        COOLDOWN.unlink(missing_ok=True)
    except (FileNotFoundError, ValueError, TypeError, KeyError):
        pass

    for attempt in range(2):
        try:
            response = requests.get(API, headers={"User-Agent": UA, "Accept": "application/json"}, timeout=45)
        except (requests.Timeout, requests.ConnectionError):
            if attempt:
                raise
            print("::warning::LEA connection interrupted. Retrying once in 30s.")
            time.sleep(30)
            continue
        print(f"[portal] request {attempt + 1}: HTTP {response.status_code}, "
              f"remaining {response.headers.get('X-RateLimit-Remaining', '?')}/"
              f"{response.headers.get('X-RateLimit-Limit', '?')}")
        if response.status_code not in (429, 502, 503, 504):
            response.raise_for_status()
            return response.json()
        now = dt.datetime.now(dt.timezone.utc)
        delay = _retry_seconds(response.headers.get("Retry-After"), now)
        print(f"::warning::LEA HTTP {response.status_code}. Waiting at least {delay}s "
              "before another map request.")
        if attempt or delay > MAX_WAIT:
            until = now + dt.timedelta(seconds=delay)
            COOLDOWN.parent.mkdir(parents=True, exist_ok=True)
            COOLDOWN.write_text(json.dumps({"until": until.isoformat()}), encoding="utf-8")
            response.raise_for_status()
            raise RuntimeError(f"LEA HTTP {response.status_code}")
        time.sleep(delay)


def _timestamp(value, now=None):
    # The public map shows these wall times in Lithuania. Preserve any explicit offset.
    if not value:
        return None
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:[0-5]\d)?", value):
        raise ValueError("invalid LEA timestamp")
    stamp = dt.datetime.fromisoformat(value)
    if not stamp.tzinfo:
        stamp = stamp.replace(tzinfo=VILNIUS)
        if stamp.astimezone(dt.timezone.utc).astimezone(VILNIUS) != stamp:
            raise ValueError("nonexistent LEA local time")
    utc = stamp.astimezone(dt.timezone.utc)
    if now and utc > now:
        raise ValueError("future LEA timestamp")
    return utc.isoformat().replace("+00:00", "Z")


def _quote(item, now):
    """Return price, stamp and the rejected field (if any), never an undated price."""
    if item is None:
        return None, None, None
    if not isinstance(item, dict) or "price" not in item:
        return None, None, "price"
    price = item["price"]
    if price is not None and (type(price) not in (int, float) or not 0.3 < price < 3.5):
        return None, None, "price"
    try:
        submitted = _timestamp(item.get("submitted_at"), now)
    except (ValueError, OverflowError):
        submitted = None
    if price is not None and not submitted:
        return None, None, "time"
    # A null price is a normal blank. A valid stamp still dates the directory entry.
    return price, submitted, None


def fetch_rows():
    """Unpack declared fuels, retaining a location-only row for empty listings."""
    payload = _download()
    stations = payload["data"]
    if (not isinstance(stations, list) or len(stations) < 500 or payload.get("next_page_url")
            or (payload.get("links") or {}).get("next")
            or (payload.get("meta") or {}).get("last_page", 1) > 1):
        raise ValueError("incomplete LEA public map")
    rows, seen = [], set()
    now = dt.datetime.now(dt.timezone.utc)
    undeclared = reported = rejected = 0
    examples = []
    for station in stations:
        company = station["company"]
        key = (company["name"].strip(), station["address"].strip(), station["municipality"].strip())
        if not all(key) or key in seen:
            raise ValueError("missing or duplicate LEA station identity")
        seen.add(key)
        prices = station["prices"]
        fuels = station["fuel_types"]
        if (not isinstance(fuels, list) or not isinstance(prices, dict)
                or not all(isinstance(code, str) for code in fuels)):
            raise ValueError("invalid LEA fuel listing")
        # LEA can retain a previous quote after removing the fuel (Topgas,
        # Kaišiadorys, 2026-12-17). Like the official map, use fuel_types
        # for availability. Keep the identity so the older registry cannot
        # reintroduce the station with a different set of fuels.
        undeclared += len(set(prices) - set(fuels))
        declared = [code for code in dict.fromkeys(fuels) if code in FUELS]
        for code in declared or [None]:
            price, submitted, field = _quote(prices.get(code), now)
            if price is not None or field:
                reported += 1
            if field:
                rejected += 1
                if len(examples) < 3:
                    examples.append(f"station #{len(seen)} {code} {field}")
            rows.append({
                "company_name": key[0], "address": key[1], "municipality": key[2],
                "gas_station_name": station.get("gas_station_name"),
                "latitude": station.get("latitude"), "longitude": station.get("longitude"),
                "logo_url": station.get("logo_url") or company.get("logo_url"),
                "fuel_type": code, "price": price, "submitted_at": submitted,
            })
    if len({r["municipality"] for r in rows if r["fuel_type"] is not None}) < 55:
        raise ValueError("incomplete LEA municipality coverage")
    if rejected:
        detail = f"{rejected}/{reported} invalid LEA quotes ({', '.join(examples)})"
        # Match lea-live.js. Keep isolated gaps, reject widespread format or clock failures.
        if rejected > max(1, reported // 100):
            raise ValueError(f"too many {detail}")
        print(f"::warning::Skipped {detail}")
    if undeclared:
        print(f"[portal] ignored {undeclared} quote(s) outside LEA's declared fuel lists")
    return rows


def publication_date(rows):
    """A few intraday updates or unpriced weekend stamps are not a national publication."""
    by_date = defaultdict(lambda: defaultdict(set))
    today = dt.datetime.now(VILNIUS).date()
    for row in rows:
        if row.get("price") is None or not row.get("is_active", True) or row["fuel_type"] not in FUELS:
            continue
        day = dt.datetime.fromisoformat(row["submitted_at"]).astimezone(VILNIUS).date()
        if day > today:
            raise ValueError("future LEA price date")
        key = (row["company_name"], row["address"], row["municipality"])
        by_date[day][FUELS[row["fuel_type"]]].add(key)
    for day in sorted(by_date, reverse=True):
        fuels = by_date[day]
        if (len(set.union(*fuels.values())) >= MIN_PUBLICATION_STATIONS
                and len(fuels["petrol95"]) >= 300 and len(fuels["diesel"]) >= 300
                and fuels["lpg"]):
            return day.isoformat()
    return None


def sane_coord(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if LT_BBOX[0] <= lat <= LT_BBOX[1] and LT_BBOX[2] <= lon <= LT_BBOX[3]:
        return round(lat, 6), round(lon, 6)
    return None


def write_snapshot(rows):
    """Keep the existing coordinate-cache format. The public map omits numeric IDs."""
    stations = {}
    for r in rows:
        key = (r["company_name"], r["address"], r["municipality"])
        s = stations.setdefault(key, {
            "company": key[0], "brand": (r.get("gas_station_name") or "").strip(),
            "municipality": key[2], "address": key[1],
            "lat": None, "lon": None, "fuels": [], "prices": {},
            "gas_station_id": r.get("gas_station_id"), "logo_url": r.get("logo_url"),
            "submitted_at": None,
        })
        xy = sane_coord(r.get("latitude"), r.get("longitude"))
        if xy:
            s["lat"], s["lon"] = xy
        if r["fuel_type"] is None:
            continue
        fuel = FUELS[r["fuel_type"]]
        s["fuels"].append(fuel)
        if r["price"] is not None:
            s["prices"][fuel] = round(float(r["price"]), 3)
        if r["submitted_at"] and r["submitted_at"] > (s["submitted_at"] or ""):
            s["submitted_at"] = r["submitted_at"]

    with_xy = sum(s["lat"] is not None for s in stations.values())
    if with_xy < 300:
        raise ValueError(f"only {with_xy} stations with usable coordinates")
    out = {
        "generated": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source": "LEA degalukainos.ena.lt (public map)", "source_url": SITE,
        "api_last_updated": max((s["submitted_at"] for s in stations.values() if s["submitted_at"]), default=None),
        "count": len(stations), "with_coords": with_xy,
        "priced": sum(bool(s["prices"]) for s in stations.values()),
        "stations": sorted(stations.values(), key=lambda s: (s["municipality"], s["company"], s["address"])),
    }
    path = Path(OUT)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    print(f"[ok] {OUT}: {len(stations)} stations, {with_xy} with coordinates, {out['priced']} priced")


if __name__ == "__main__":
    import fetch_prices as fp
    rows = fetch_rows()
    date = publication_date(rows)
    if not date or date < fp.committed_date():
        sys.exit("No current full publication, preserving the previous map")
    write_snapshot(rows)
