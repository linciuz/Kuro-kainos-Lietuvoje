#!/usr/bin/env python3
"""Collect verified operator directories for merge_chain_coords.py.

Each network carries its own source and observation time. An incomplete
download never replaces the last good directory. Only exact address matches
are candidates for snapping, and reviewed overrides still take priority.
"""

import datetime as dt
import gzip
import json
import os
import re
import sys
import urllib.request

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

OUT = os.path.join("data", "sources", "chain_stations.json")
UA_API = "Fuelis.lt/1.0 (+https://fuelis.lt/)"
UA_WEB = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
LT_BBOX = (53.7, 56.6, 20.8, 27.0)   # lat_min, lat_max, lon_min, lon_max


def http_json(url, ua):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)


def http_text(url, ua):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Language": "lt"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return raw.decode("utf-8", "replace")


def in_lt(lat, lon):
    return LT_BBOX[0] <= lat <= LT_BBOX[1] and LT_BBOX[2] <= lon <= LT_BBOX[3]


# Public station lists used by the two chains' mobile maps. Never publish
# the entire response. Only station identities and positions belong here.
FSCC = {
    "Baltic Petroleum": ("bp", "111703588", 80),
    "Viada": ("viadalt", "178715423", 120),
}
DIRECTORY_URL = "https://kk-reports.fuelis.workers.dev/directories/"


def parse_fscc(name, payload):
    _, code, floor = FSCC[name]
    rows = payload["data"]
    if (not isinstance(rows, list) or type(payload["total"]) is not int
            or len(rows) != payload["total"] or not floor <= len(rows) <= 500):
        raise ValueError("incomplete directory")
    out, addresses, points = [], set(), set()
    for row in rows:
        loc = row["location"]
        lat, lon = loc["latitude"], loc["longitude"]
        if (row["brand"]["code"] != code or type(lat) not in (float, int)
                or type(lon) not in (float, int) or not in_lt(lat, lon)):
            raise ValueError("unexpected brand or coordinates")
        point = round(lat, 6), round(lon, 6)
        address = row["address"].strip()
        city = (row.get("city") or "").strip()
        key = " ".join(address.casefold().split())
        if not key or key in addresses or point in points:
            raise ValueError("empty or duplicate station")
        addresses.add(key)
        points.add(point)
        out.append({"network": name, "address": address, "city": city,
                    "lat": point[0], "lon": point[1], "source": "fscc-api"})
    return out


def fetch_fscc(name):
    slug = FSCC[name][0]
    url = f"https://mobileapi.fscc.lt/{slug}/api/stations?pageSize=500"
    return parse_fscc(name, http_json(url, UA_API))


def timestamp(value):
    stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("missing timezone")
    return stamp.astimezone(dt.timezone.utc)


def iso(stamp):
    return stamp.isoformat(timespec="seconds").replace("+00:00", "Z")


def require_complete(rows, previous):
    if not rows or len(rows) < len(previous) * 0.9:
        raise ValueError(f"received only {len(rows)} stations after {len(previous)}")
    return rows


def collect(name, fetch, previous, last_success, now):
    try:
        return require_complete(fetch(), previous), "direct", iso(now)
    except Exception as exc:
        print(f"[warn] {name} direct: {exc}")

    if name in FSCC:
        try:
            doc = http_json(DIRECTORY_URL + FSCC[name][0], UA_API)
            stamp = timestamp(doc["fetched_utc"])
            if (doc["status"] != "ok" or timestamp(doc["checked_utc"]) != stamp
                    or not dt.timedelta(0) <= now - stamp <= dt.timedelta(hours=24)
                    or (last_success and stamp < timestamp(last_success))):
                raise ValueError("stale or unsuccessful operator snapshot")
            rows = require_complete(parse_fscc(name, doc), previous)
            return rows, "cloudflare", iso(stamp)
        except Exception as exc:
            print(f"[warn] {name} snapshot: {exc}")

    return previous, "cached", last_success


def fetch_emsi():
    data = http_json("https://emsi.lt/wp-json/wpgmza/v1/markers", UA_WEB)
    out, seen = [], set()
    for m in data:
        try:
            lat, lon = float(m.get("lat")), float(m.get("lng"))
        except (TypeError, ValueError):
            continue
        if not in_lt(lat, lon):
            continue
        key = (round(lat, 5), round(lon, 5))     # the feed has duplicate markers
        if key in seen:
            continue
        seen.add(key)
        out.append({"network": "Emsi", "address": (m.get("address") or "").strip(), "city": "",
                    "lat": round(lat, 6), "lon": round(lon, 6), "source": "wpgmza"})
    return out


def fetch_neste():
    # degalines.neste.lt is a Next.js app; station markers are embedded in the
    # flight payload as {"position":{lat,lng},"data":{name,address,hasFuels,...}}.
    html = http_text("https://degalines.neste.lt/", UA_WEB).replace(chr(92), "")
    out = []
    for m in re.finditer(r'"position":\{"lat":(5[3-6]\.\d+),"lng":(2[0-7]\.\d+)\}', html):
        lat, lon = float(m.group(1)), float(m.group(2))
        if not in_lt(lat, lon):
            continue
        win = html[m.end():m.end() + 700]          # the marker's data object
        if '"hasFuels":false' in win:              # skip EV-charging-only points
            continue
        name = re.search(r'"name":"([^"]{2,90})"', win)
        if name and "Elektromobil" in name.group(1):
            continue
        addr = re.search(r'"address":"([^"]{3,160})"', win)
        muni = re.search(r'"municipality":"([^"]{2,60})"', win)
        out.append({"network": "Neste", "address": (addr.group(1).strip() if addr else ""),
                    "city": (muni.group(1).strip() if muni else ""),
                    "lat": round(lat, 6), "lon": round(lon, 6), "source": "neste-locator"})
    return out


def fetch_circle_k():
    # Circle K is a Drupal site; all 99 stations (name + PHYSICAL address + coords)
    # are in the drupal-settings-json blob under ck_sim_search.station_results.
    html = http_text("https://www.circlek.lt/degaliniu-sarasas", UA_WEB)
    m = re.search(r'<script type="application/json" data-drupal-selector="drupal-settings-json">(.*?)</script>',
                  html, re.S)
    if not m:
        return []
    results = (json.loads(m.group(1)).get("ck_sim_search") or {}).get("station_results") or {}
    out = []
    # The per-station keys are LITERAL template strings, not f-string-substituted.
    for st in results.values():
        loc = st.get("/sites/{siteId}/location") or {}
        try:
            lat, lon = float(loc["lat"]), float(loc["lng"])
        except (KeyError, ValueError, TypeError):
            continue
        if not in_lt(lat, lon):
            continue
        phys = (st.get("/sites/{siteId}/addresses") or {}).get("PHYSICAL") or {}
        street, city = (phys.get("street") or "").strip(), (phys.get("city") or "").strip()
        addr = ", ".join(p for p in (street, city) if p)
        out.append({"network": "Circle K", "address": addr, "city": city,
                    "lat": round(lat, 6), "lon": round(lon, 6), "source": "circlek-web"})
    return out


CHAINS = [
    ("Baltic Petroleum", lambda: fetch_fscc("Baltic Petroleum")),
    ("Emsi", fetch_emsi),
    ("Neste", fetch_neste),
    ("Circle K", fetch_circle_k),
    ("Viada", lambda: fetch_fscc("Viada")),
]


def main():
    try:
        with open(OUT, encoding="utf-8") as f:
            old = json.load(f)
    except FileNotFoundError:
        old = {}
    existing = {}
    for row in old.get("stations", []):
        existing.setdefault(row["network"], []).append(row)

    stations, health = [], {}
    for name, fetch in CHAINS:
        prev = existing.get(name, [])
        last = old.get("source_health", {}).get(name, {}).get("last_success_utc")
        now = dt.datetime.now(dt.timezone.utc)
        rows, mode, observed = collect(name, fetch, prev, last, now)
        health[name] = {"mode": mode, "count": len(rows), "last_success_utc": observed}
        stations.extend(rows)
        level = "warn" if mode == "cached" else "ok"
        print(f"[{level}] {name}: {len(rows)} stations, {mode}, operator observation {observed}")

    if len(stations) < 50:
        sys.exit(f"[error] only {len(stations)} chain stations, leaving directory untouched")
    # Use the time of the actual observation, even if a cached response was
    # delivered now. A change to another network never advances this chain.
    observed = [h["last_success_utc"] for h in health.values() if h["last_success_utc"]]
    payload = {
        "generated": iso(dt.datetime.now(dt.timezone.utc)),
        "last_success_utc": max(observed, default=old.get("last_success_utc")),
        "chains_live": sum(h["mode"] != "cached" for h in health.values()),
        "count": len(stations),
        "networks": sorted({s["network"] for s in stations}),
        "source_health": health,
        "stations": stations,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT + ".tmp", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(OUT + ".tmp", OUT)
    print(f"[ok] wrote {OUT}: {len(stations)} stations from {len(payload['networks'])} networks")


if __name__ == "__main__":
    main()
