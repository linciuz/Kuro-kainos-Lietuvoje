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
LEA = os.path.join("data", "sources", "lea_portal.json")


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


# LEA publishes operator-registered locations including franchisees. These are
# directory records, not an independent correction for the same LEA map pin.
LEA_BRANDS = {"Baltic Petroleum": {"baltic petroleum"}, "Viada": {"viada", "viada lt"}}


def lea_directory(name, doc, previous, now):
    if __package__:
        from .merge_chain_coords import haversine, match_chain_addresses
    else:
        from merge_chain_coords import haversine, match_chain_addresses

    checked = timestamp(doc["generated"])
    stations = doc["stations"]
    if (doc["source_url"] != "https://degalukainos.ena.lt/" or len(stations) != doc["count"]
            or len(stations) < 500 or not dt.timedelta(0) <= now - checked <= dt.timedelta(minutes=30)):
        raise ValueError("incomplete or stale LEA map")
    selected = [s for s in stations if s["brand"].strip().casefold() in LEA_BRANDS[name]]
    if len(selected) < max(FSCC[name][2], len(previous) * 0.9):
        raise ValueError(f"only {len(selected)} LEA brand listings")

    identities, points, recent = set(), set(), []
    for s in selected:
        key = tuple(" ".join(s[k].casefold().split()) for k in ("company", "address", "municipality"))
        xy = s["lat"], s["lon"]
        if (not all(key) or key in identities or xy in points
                or not all(type(n) in (float, int) for n in xy) or not in_lt(*xy)):
            raise ValueError("invalid or duplicate LEA location")
        identities.add(key)
        points.add(xy)
        if s.get("submitted_at"):
            stamp = timestamp(s["submitted_at"])
            if stamp > checked:
                raise ValueError("future LEA observation")
            if checked - stamp <= dt.timedelta(hours=96):
                recent.append(stamp)
    if len(recent) < len(selected) * 0.9:
        raise ValueError("insufficient recent submissions for this brand")

    # Rebuild LEA-only additions each time. Do not lose franchisees listed
    # under another brand, or move a reviewed point onto a bad LEA coordinate.
    operator = [s for s in previous if s["source"] != "lea-portal"]
    matches, stats = match_chain_addresses(selected, operator)
    if stats["ambiguous"] or stats["collision"]:
        raise ValueError("conflicting station identities")
    matched = {i for i, _ in matches}
    additions = []
    for i, s in enumerate(selected):
        if i in matched:
            continue
        # A nearby site with a different spelling is for review only. Never
        # join by distance or use such a point as new address evidence.
        if any(haversine(s["lat"], s["lon"], e["lat"], e["lon"]) < 0.15 for e in operator):
            continue
        additions.append({"network": name, "address": s["address"], "city": "",
                          "company": s["company"], "municipality": s["municipality"],
                          "lat": s["lat"], "lon": s["lon"], "source": "lea-portal"})
    return operator + additions, {
        "lea_checked_utc": iso(checked), "lea_submitted_utc": iso(max(recent)),
        "lea_count": len(selected), "lea_exact": len(matched), "lea_added": len(additions),
        "lea_nearby_unconfirmed": len(selected) - len(matched) - len(additions),
    }


def collect(name, fetch, previous, prior, now):
    try:
        rows = require_complete(fetch(), previous)
        return rows, {"mode": "direct", "last_success_utc": iso(now)}
    except Exception as exc:
        print(f"[warn] {name} direct: {exc}")

    last = prior.get("last_success_utc")
    if name in LEA_BRANDS:
        try:
            with open(LEA, encoding="utf-8") as f:
                rows, evidence = lea_directory(name, json.load(f), previous, now)
            if any(prior.get(k) and timestamp(evidence[k]) < timestamp(prior[k])
                   for k in ("lea_checked_utc", "lea_submitted_utc")):
                raise ValueError("older LEA observation")
            return rows, {"mode": "lea", "last_success_utc": last, **evidence}
        except Exception as exc:
            print(f"[warn] {name} LEA: {exc}")
    return previous, {**prior, "mode": "cached", "last_success_utc": last}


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
        prior = old.get("source_health", {}).get(name, {})
        now = dt.datetime.now(dt.timezone.utc)
        rows, state = collect(name, fetch, prev, prior, now)
        health[name] = {**state, "count": len(rows)}
        stations.extend(rows)
        mode = state["mode"]
        level = "warn" if mode == "cached" else "ok"
        print(f"[{level}] {name}: {len(rows)} stations, {mode}, last direct {state['last_success_utc']}")
        if mode == "lea":
            print(f"[ok] {name} LEA: {state['lea_count']} listed, {state['lea_exact']} exact, "
                  f"{state['lea_nearby_unconfirmed']} nearby only, {state['lea_added']} new, "
                  f"checked {state['lea_checked_utc']}")

    if len(stations) < 50:
        sys.exit(f"[error] only {len(stations)} chain stations, leaving directory untouched")
    # Use the time of the actual observation, even if a cached response was
    # delivered now. A change to another network never advances this chain.
    observed = [h["last_success_utc"] for h in health.values() if h["last_success_utc"]]
    payload = {
        "generated": iso(dt.datetime.now(dt.timezone.utc)),
        "last_success_utc": max(observed, default=old.get("last_success_utc")),
        "chains_live": sum(h["mode"] == "direct" for h in health.values()),
        "chains_via_lea": sum(h["mode"] == "lea" for h in health.values()),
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
