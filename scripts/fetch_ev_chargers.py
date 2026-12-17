#!/usr/bin/env python3
"""
EV charging stations in Lithuania.

Sources, merged:
  * Lithuania's official AFIR National Access Point (Via Lietuva), OCPI 2.3.0
    https://ev.vialietuva.lt/ocpi/2.3.0/locations + /tariffs  — open (CC BY 4.0),
    no key. Gives official locations, connector power, and the €/kWh PRICE (via
    tariff_ids). Each charger keeps its `ocpi_id` so live occupancy can be looked
    up at runtime (the OCPI endpoint blocks browser CORS, so the app reads live
    status through the Cloudflare Worker proxy — see worker/).
  * For unresolved OCPI references only, Via Lietuva's DATEX II publication
    (uniform station rate) and the Ignitis ON map (exact physical connector).
  * Inbalance's published access restrictions for specific streetlight chargers.
    These describe operating conditions, never live availability.
  * OpenStreetMap (Overpass) — broader location coverage for chargers not yet on
    the NAP (location + power only, no price/status).

Writes data/sources/ev_chargers.json:
  {generated, count, with_price, ocpi_count, chargers:[{lat,lon,name,operator,
   power_kw,price,sockets,ocpi_id,source,connectors}]}
  price is a legacy feed-health signal only; connector rates drive the UI.
"""

import datetime as dt
import json
import math
import os
import re
import ssl
import sys
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import requests

if __package__:
    from .verify_sources import ev_price_problems
else:
    from verify_sources import ev_price_problems

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

OUT = os.path.join("data", "sources", "ev_chargers.json")
EV_OVERRIDES = os.path.join("data", "ev_overrides.json")
STREETLIGHTS = Path("data/ev_streetlights.json")
LT_BBOX = (53.7, 56.45, 20.8, 27.0)   # Lithuania's northernmost point is ~56.45N; 56.6 leaked LV chargers
OVERPASS_MIRRORS = [
    "https://ovp.dresel.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.vk.com/osm/tools/overpass/api/interpreter",
]
# Lithuania is OSM relation 72596. Narrow to charging nodes first so the
# expensive border test runs on a few hundred candidates, not an entire country.
OVERPASS_QUERY = (
    '[out:json][timeout:90];area(3600072596)["ISO3166-1"="LT"][admin_level=2]->.lt;'
    'node["amenity"="charging_station"]'
    f'({LT_BBOX[0]},{LT_BBOX[2]},{LT_BBOX[1]},{LT_BBOX[3]})->.stations;'
    'node.stations(area.lt);out;out count;'
)
OCPI_LOCATIONS = "https://ev.vialietuva.lt/ocpi/2.3.0/locations"
OCPI_TARIFFS = "https://ev.vialietuva.lt/ocpi/2.3.0/tariffs"
DATEX_TABLE = "https://ev.vialietuva.lt/publicdata/EnergyInfrastructureTablePublication"
IGNITIS_MAP = "https://ignitison.lt/zemelapis"
UA_BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
_CTX = ssl.create_default_context()   # verify TLS — ev.vialietuva.lt presents a valid cert


def in_lt(lat, lon):
    return LT_BBOX[0] <= lat <= LT_BBOX[1] and LT_BBOX[2] <= lon <= LT_BBOX[3]


# The official registry lists Elinta Charge's public network under its platform
# company "Stuart Energy, UAB" — relabel to the brand drivers actually recognize.
OPERATOR_ALIASES = {
    "stuart energy, uab": "Elinta Charge",
    "stuart energy": "Elinta Charge",
    "elinta": "Elinta Charge",
}


def norm_operator(op):
    return OPERATOR_ALIASES.get((op or "").strip().lower(), (op or "").strip())


def haversine(a, b, c, d):
    R = 6371.0
    dlat, dlon = math.radians(c - a), math.radians(d - b)
    h = math.sin(dlat / 2) ** 2 + math.cos(math.radians(a)) * math.cos(math.radians(c)) * math.sin(dlon / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def getj(url):
    req = urllib.request.Request(url,
                                 headers={"User-Agent": "KuroKainosLietuvoje/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=120, context=_CTX) as r:
        return json.load(r)


def getj_paged(url, page=1000):
    """Via Lietuva groups rows into locations after applying offset and limit."""
    offset, out, total, step = 0, [], None, None
    while True:
        sep = "&" if "?" in url else "?"
        req = urllib.request.Request(f"{url}{sep}offset={offset}&limit={page}",
                                     headers={"User-Agent": "KuroKainosLietuvoje/1.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=180, context=_CTX) as r:
            count = int(r.headers.get("X-Total-Count") or 0)
            limit = min(page, int(r.headers.get("X-Limit") or page))
            if count < 1 or limit < 1 or (total is not None and (count, limit) != (total, step)):
                raise ValueError(f"invalid OCPI pagination at offset {offset}")
            total, step = count, limit
            result = json.load(r)
            if result.get("status_code") != 1000 or not isinstance(result.get("data"), list):
                raise ValueError(f"invalid OCPI location page at offset {offset}")
            batch = result["data"]
        if not batch or len(batch) > min(total, step):
            raise ValueError(f"incomplete OCPI locations at offset {offset} of {total}")
        out.extend(batch)
        offset += step
        if offset >= total:
            return out


# --- Lithuania NAP OCPI (official: locations + power + price) -----------------

def numeric(value):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) and n >= 0 else None


CONNECTOR_TYPES = {
    "iec_62196_t2": "Type 2", "type2": "Type 2",
    "iec_62196_t2_combo": "CCS", "ccs2": "CCS", "ccs": "CCS",
    "chademo": "CHAdeMO", "iec_62196_t1": "Type 1",
    "iec_62196_t1_combo": "CCS1", "tesla_s": "Tesla", "tesla_r": "Tesla",
    "domestic_f": "Schuko",
}


def connector_type(value):
    return CONNECTOR_TYPES.get(str(value or "").lower())


def tariff_rates(tariff, now):
    """Return (raw energy coverage signal, comparable energy rate, expiry).

    A raw numeric energy component still counts for feed-health monitoring.
    Only unconditional EUR energy rates with a known tax basis are displayed.
    """
    elements = tariff.get("elements") or []
    components = [pc for el in elements for pc in (el.get("price_components") or [])]
    energy = [pc for pc in components if pc.get("type") == "ENERGY"]
    raw = min((n for pc in energy if (n := numeric(pc.get("price"))) is not None),
              default=None)
    if (raw is None or tariff.get("currency") != "EUR" or len(energy) != 1
            or tariff.get("min_price") is not None or tariff.get("max_price") is not None
            or tariff.get("type") or any(el.get("restrictions") for el in elements)
            or any(pc.get("type") != "ENERGY" and numeric(pc.get("price")) != 0
                   for pc in components)):
        return raw, None, None
    expiry = None
    try:
        for key in ("start_date_time", "end_date_time"):
            if not tariff.get(key):
                continue
            instant = dt.datetime.fromisoformat(tariff[key].replace("Z", "+00:00"))
            if instant.tzinfo is None or (key == "start_date_time" and now < instant):
                return raw, None, None
            if key == "end_date_time":
                if now >= instant:
                    return raw, None, None
                expiry = instant.astimezone(dt.timezone.utc).isoformat()
    except (ValueError, TypeError, AttributeError):
        return raw, None, None

    tax = tariff.get("tax_included")
    vat_field = energy[0].get("vat")
    vat = numeric(vat_field)
    if tax in ("YES", "N/A"):
        gross = raw
    elif tax == "NO" and (vat_field is None or vat is not None):
        # OCPI 2.3.0: an omitted PriceComponent.vat means no VAT applies.
        gross = raw * (1 + (vat or 0) / 100)
    else:
        return raw, None, None
    return raw, round(gross, 3) if math.isfinite(gross) else None, expiry


def connector_groups(rows):
    counts = {}
    for key in rows:
        counts[key] = counts.get(key, 0) + 1
    return [
        {"standard": standard, "power_kw": kw, "price_kwh": price, "count": counts[key],
         **({"price_source": source} if source else {}),
         **({"valid_until": expiry} if expiry else {})}
        for key in sorted(counts, key=lambda x: (x[0] or "", x[1] or 0,
                                                x[2] is None, x[2] or 0, x[3] or "", x[4] or ""))
        for standard, kw, price, expiry, source in [key]
    ]


def fetch_datex(now=None):
    """Keep only recent, unconditional public rates uniform across every socket."""
    req = urllib.request.Request(DATEX_TABLE, headers={"User-Agent": "KuroKainosLietuvoje/1.0"})
    with urllib.request.urlopen(req, timeout=120, context=_CTX) as r:
        body = r.read(48 * 1024 * 1024)
    if len(body) >= 48 * 1024 * 1024 or b"<!DOCTYPE" in body:
        raise ValueError("unexpected DATEX table")
    root = ET.fromstring(body)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    now = now or dt.datetime.now(dt.timezone.utc)
    published = dt.datetime.fromisoformat(root.findtext("publicationTime"))
    if not dt.timedelta(minutes=-5) <= now - published <= dt.timedelta(hours=96):
        raise ValueError("DATEX publication outside the freshness window")
    table, seen = {}, set()
    for site in root.iter("energyInfrastructureStation"):
        if not site.get("id", "").startswith("EGI-ST-"):
            continue
        oid = site.get("id").removeprefix("EGI-ST-")
        if oid in seen:
            table.pop(oid, None)
            continue
        seen.add(oid)
        rates = site.findall("electricEnergyMix/rates")
        if len(rates) != 1:
            continue
        rate = rates[0]
        period = rate.find("overallPeriod")
        policy = rate.find("energyPricingPolicy")
        # Accept the simple published shape only. An extra policy, time window
        # or unfamiliar fee field must not silently become an all-day rate.
        if (sorted(x.tag for x in rate) != ["applicableCurrency", "energyPricingPolicy", "overallPeriod"]
                or rate.findtext("applicableCurrency") != "EUR"
                or sorted(x.tag for x in policy) != ["additionalInformation", "pricingPolicy"]
                or policy.findtext("pricingPolicy") != "pricePerDeliveryUnit"
                or sorted(x.tag for x in period) != ["overallStartTime", "validPeriod"]
                or len(period.find("validPeriod")) or (period.findtext("validPeriod") or "").strip()):
            continue
        values = policy.findall("additionalInformation/values/value")
        # A list of rates has no individual connector IDs. Never infer their
        # order, a VAT percentage, or the energy portion of a combined fee.
        points = site.findall("refillPoint")
        if (not values or len(values) != len(site.findall("refillPoint/connector"))
                or any(not point.get("id") for point in points)
                or len({point.get("id") for point in points}) != len(points)
                or len({v.text for v in values}) != 1):
            continue
        match = re.fullmatch(r"(\d+(?:[.,]\d+)?) €/kWh", values[0].text or "")
        if not match:
            continue
        try:
            updated = dt.datetime.fromisoformat(site.findtext("lastUpdated"))
            start = dt.datetime.fromisoformat(period.findtext("overallStartTime"))
            coords = (float(site.findtext(".//latitude")), float(site.findtext(".//longitude")))
            expires = min(published, updated) + dt.timedelta(hours=96)
            if not start <= now < expires or updated > now + dt.timedelta(minutes=5):
                continue
        except (ValueError, TypeError):
            continue
        price = numeric(match[1].replace(",", "."))
        if not price or not in_lt(*coords):
            continue
        sockets = {(point.get("id"), c.findtext("connectorType"), numeric(c.findtext("maxPowerAtSocket")))
                   for point in points for c in point.findall("connector")}
        table[oid] = (site.findtext("energyProvider/name/values/value"), coords, sockets, price,
                      expires.astimezone(dt.timezone.utc).isoformat())
    return table


def address_key(row):
    return re.sub(r"[.\s]+", "", (row.get("address") or "").split(",")[0].casefold())


def active_locations(locations):
    """Match the live Worker's retirement rule, even on overlapping pages."""
    def key(loc, point):
        uid = point.get("uid") or point.get("evse_id")
        if loc.get("id") is not None and uid:
            return loc.get("country_code"), loc.get("party_id"), str(loc["id"]), str(uid)

    # This feed uses local ISO timestamps. Removal wins ties, but a newer
    # reading can put a point back in service. Keep all active tariff evidence.
    retired = {}
    for loc in locations:
        for point in loc.get("evses") or []:
            if point.get("status") == "REMOVED" and (k := key(loc, point)):
                retired[k] = max(retired.get(k, ""), point.get("last_updated") or "")
    for loc in locations:
        points = []
        for point in loc.get("evses") or []:
            if point.get("status") == "REMOVED":
                continue
            cutoff = retired.get(key(loc, point))
            if cutoff is None or (point.get("last_updated") or "") > cutoff:
                points.append(point)
        if points:
            yield {**loc, "evses": points}


def ignitis_site_status(site, pages, labels, services):
    """Match the entire public station. Service state never implies a free socket."""
    points = {}
    for loc in pages:
        coords = loc.get("coordinates") or {}
        lat, lon = numeric(coords.get("latitude")), numeric(coords.get("longitude"))
        if (loc.get("publish") is not True or (loc.get("operator") or {}).get("name") != "Ignitis, UAB"
                or not lat or not lon or (round(lat, 6), round(lon, 6)) != (site["lat"], site["lon"])
                or address_key(loc) != address_key(site)):
            return None
        for e in loc["evses"]:
            uid = e.get("uid") or e.get("evse_id")
            ref = e.get("physical_reference")
            connectors = e.get("connectors") or []
            if not uid or not ref or len(labels.get(ref, ())) != 1 or len(connectors) != 1:
                return None
            c = connectors[0]
            watts = numeric(c.get("max_electric_power"))
            if not watts or not c.get("id"):
                return None
            point = (ref, connector_type(c.get("standard")), watts / 1000)
            if points.setdefault(uid, point) != point:
                return None
    match = services.get(frozenset(points.values()))
    if match and len(points) == site["sockets"]:
        address, coords, status = match
        if address == address_key(site) and haversine(site["lat"], site["lon"], *coords) < 0.001:
            return status
    return None


def fetch_ocpi(ignitis_rates=None, datex=None, services=None):
    now = dt.datetime.now(dt.timezone.utc)
    expiry_limit = (now + dt.timedelta(hours=96)).replace(microsecond=0).isoformat()
    tariffs = {}
    response = getj(OCPI_TARIFFS)
    if response.get("status_code", 1000) != 1000 or not response.get("data"):
        raise ValueError("OCPI tariff feed unavailable")
    for t in response["data"]:
        if t.get("id") is not None and t.get("country_code") and t.get("party_id"):
            key = (t.get("country_code"), t.get("party_id"), str(t["id"]))
            tariffs.setdefault(key, []).append(t)
    if not tariffs:
        raise ValueError("OCPI tariffs have no operator identifiers")

    locations = list(active_locations(getj_paged(OCPI_LOCATIONS)))
    labels = {}
    owners = {}
    ignitis_pages = {}
    for loc in locations:
        owner = (loc.get("country_code"), loc.get("party_id"))
        owners.setdefault(str(loc.get("id")), set()).add(owner)
        if owner == ("LT", "IGN"):
            ignitis_pages.setdefault(str(loc.get("id")), []).append(loc)
            for e in loc.get("evses") or []:
                for c in e.get("connectors") or []:
                    labels.setdefault(e.get("physical_reference"), set()).add(
                        (loc.get("id"), e.get("uid") or e.get("evse_id"), c.get("id")))

    def fallback(loc, e, standard, kw, lat, lon):
        country, party = loc.get("country_code"), loc.get("party_id")
        operator = ((loc.get("operator") or {}).get("name") or "").strip()
        if (country != "LT" or not party or not operator or not standard or not kw
                or loc.get("publish") is not True or e.get("status") == "REMOVED"
                or len(owners[str(loc.get("id"))]) != 1):
            return None, None, None
        if party == "IGN":
            label = e.get("physical_reference")
            item = (ignitis_rates or {}).get(label)
            if label and item and len(labels[label]) == 1 and operator.casefold() == "ignitis, uab":
                address, coords, kind, power, price = item
                if (address and address == address_key(loc) and (kind, power) == (standard, kw)
                        and haversine(lat, lon, *coords) < 0.001):
                    return price, expiry_limit, "ignitis"
            return None, None, None
        item = (datex or {}).get(str(loc["id"]))
        if item:
            name, coords, sockets, price, expiry = item
            # DATEX point LT-IBG-P-A9MY corresponds to EVSE IBG-P-A9MY-A/B.
            point, _, suffix = (e.get("evse_id") or "").rpartition("-")
            kind = "CCS (Combo 2)" if standard == "CCS" else standard
            if (point.startswith(party + "-") and re.fullmatch("[A-Z]", suffix)
                    and name and name.strip() == operator and haversine(lat, lon, *coords) < 0.001
                    and ("LT-" + point, kind, kw) in sockets):
                return price, expiry, "datex"
        return None, None, None

    def rates_for(loc, e, connector, standard, kw, lat, lon):
        ids = connector.get("tariff_ids") or connector.get("tariff_id") or []
        if not isinstance(ids, list):
            ids = [ids]
        if any(tid is None or not str(tid).strip() for tid in ids):
            return None, None, None, None
        ids = list(dict.fromkeys(str(tid) for tid in ids))
        rates = []
        owner = (loc.get("country_code"), loc.get("party_id"))
        for tid in ids:
            candidates = tariffs.get((*owner, tid), [])
            # An ambiguous, expired or conditional same-owner tariff is never
            # replaced. A single unresolved reference can be checked elsewhere.
            if not candidates and len(ids) == 1:
                price, expiry, source = fallback(loc, e, standard, kw, lat, lon)
                return price, price, expiry, source
            unique_rates = {tariff_rates(t, now) for t in candidates}
            rates.append(next(iter(unique_rates)) if len(unique_rates) == 1 else (None, None, None))
        raw = min((r[0] for r in rates if r[0] is not None), default=None)
        if not rates or any(r[1] is None for r in rates) or len({r[1] for r in rates}) != 1:
            return raw, None, None, None
        return raw, rates[0][1], min((r[2] for r in rates if r[2]), default=None), None

    # Location IDs repeat across pages. Merge within each operator and union
    # the EVSEs so multi-EVSE sites aren't pinned multiple times.
    by_id = {}
    for loc in locations:
        co = loc.get("coordinates") or {}
        try:
            lat, lon = float(co["latitude"]), float(co["longitude"])
        except (KeyError, ValueError, TypeError):
            continue
        if not in_lt(lat, lon):
            continue
        oid = str(loc.get("id")) if loc.get("id") is not None else None
        key = (loc.get("country_code"), loc.get("party_id"), oid or f"{round(lat, 6)},{round(lon, 6)}")
        rec = by_id.get(key)
        if rec is None:
            rec = {
                "lat": round(lat, 6), "lon": round(lon, 6),
                "name": (loc.get("name") or (loc.get("operator") or {}).get("name") or "").strip(),
                "operator": norm_operator((loc.get("operator") or {}).get("name") or ""),
                "address": (loc.get("address") or "").strip(),
                "city": (loc.get("city") or "").strip(),
                "power_kw": None, "price": None, "sockets": None,
                "ocpi_id": oid if oid and len(owners[oid]) == 1 else None, "source": "vialietuva-ocpi",
                "_evses": set(), "_connectors": {}, "_unkeyed": [],
            }
            by_id[key] = rec
        for e in loc.get("evses") or []:
            eid = e.get("uid") or e.get("evse_id")
            rec["_evses"].add(eid or ("unkeyed", len(rec["_evses"])))
            connectors = e.get("connectors") or []
            if not connectors:
                rec["_unkeyed"].append((None, None, None, None, None))
            for c in connectors:
                mp = numeric(c.get("max_electric_power"))
                kw = round(mp / 1000, 1) if mp else None
                standard = connector_type(c.get("standard"))
                if oid and eid not in (None, "") and c.get("id") not in (None, ""):
                    raw, price, expiry, source = rates_for(loc, e, c, standard, mp / 1000 if mp else None, lat, lon)
                    if raw is not None and not source:
                        rec["price"] = raw if rec["price"] is None else min(raw, rec["price"])
                    row = (standard, kw, price if standard else None, expiry if standard else None, source)
                    rec["_connectors"].setdefault((eid, str(c["id"])), set()).add(row)
                else:
                    # An unidentifiable connector cannot claim a tariff.
                    rec["_unkeyed"].append((standard, kw, None, None, None))
    out = []
    for rec in by_id.values():
        rows = rec.pop("_unkeyed")
        for options in rec.pop("_connectors").values():
            # Repeated pages for the same connector are fine; contradictory
            # readings are not resolved by whichever page came first.
            rows.append(next(iter(options)) if len(options) == 1 else (None, None, None, None, None))
        rec["connectors"] = connector_groups(rows)
        # A conflicting observation drops the connector. Do not let a discarded
        # fallback rate count toward the station's coverage either.
        for group in rec["connectors"]:
            if group.get("price_source"):
                p = group["price_kwh"]
                rec["price"] = p if rec["price"] is None else min(p, rec["price"])
        rec["power_kw"] = max((row[1] for row in rows if row[1]), default=None)
        rec["sockets"] = len(rec.pop("_evses")) or None
        pages = ignitis_pages.get(rec["ocpi_id"])
        if services and pages:
            status = ignitis_site_status(rec, pages, labels, services)
            if status:
                rec["ignitis_service"] = status
        out.append(rec)
    return out


# --- Ignitis ON (largest LT network; per-connector €/kWh on its public map) ----

def fetch_ignitis(rates=None, hidden=None, services=None):
    req = urllib.request.Request(IGNITIS_MAP, headers={"User-Agent": UA_BROWSER, "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=120, context=_CTX) as r:
        html = r.read().decode("utf-8", "replace")
    m = re.search(r'data-drupal-selector="drupal-settings-json">(.*?)</script>', html, re.S)
    if not m:
        return []
    locs = ((json.loads(m.group(1)).get("ignitisChargingMap") or {}).get("locations")) or []
    # Even hidden or foreign stations can make a connector label ambiguous.
    label_counts = Counter(c.get("label") for loc in locs for c in loc.get("connectors") or [])
    out = []
    for loc in locs:
        ll = loc.get("latlng") or []
        try:
            lat, lon = float(ll[0]), float(ll[1])
        except (IndexError, ValueError, TypeError):
            continue
        addr = (loc.get("address") or "").strip()
        al = addr.lower()
        # Map is Baltic-wide; keep Lithuania only.
        if not (("lietuv" in al) or (in_lt(lat, lon) and not any(x in al for x in ("latvij", "latvia", "eesti", "estonia")))):
            continue
        # Partner and promotional prices may depend on the app or offer terms.
        partner = loc.get("is_partner") is True
        comparable = (loc.get("is_partner") is False and not loc.get("is_sale")
                      and loc.get("visible", True) is True and loc.get("status", "in_operation") == "in_operation")
        conns = loc.get("connectors") or []
        if (services is not None and loc.get("visible") is True and in_lt(lat, lon)
                and loc.get("status") in ("in_operation", "under_repair") and address_key(loc) and conns):
            points = frozenset((c.get("label"), connector_type(c.get("type")), numeric(c.get("power")))
                               for c in conns)
            if all(ref and label_counts[ref] == 1 and kind and kw for ref, kind, kw in points):
                services[points] = (address_key(loc), (lat, lon), loc["status"])
        prices = [n for c in conns if (n := numeric(c.get("price"))) is not None]
        powers = [n for c in conns if (n := numeric(c.get("power")))]
        rows = []
        for c in conns:
            standard = connector_type(c.get("type"))
            price = numeric(c.get("price"))
            kw = numeric(c.get("power")) or None
            rate = round(price, 3) if comparable and standard and price is not None else None
            rows.append((standard, kw, rate, None, None))
            label = c.get("label")
            if rates is not None and label:
                if (label in rates or not rate or not kw or loc.get("is_sale") is not False
                        or loc.get("status") != "in_operation" or loc.get("visible") is not True):
                    rates[label] = None
                else:
                    rates[label] = (address_key(loc), (lat, lon), standard, kw, rate)
        # Hidden sites can share a connector label, so let them invalidate
        # ambiguous matches above, but never offer navigation to them.
        if loc.get("visible") is False:
            if hidden is not None:
                hidden.append({"lat": lat, "lon": lon})
            continue
        out.append({
            "lat": round(lat, 6), "lon": round(lon, 6),
            "name": (loc.get("label") or "Ignitis ON").strip(),
            "operator": "Ignitis ON · Partner" if partner else "Ignitis ON",
            "address": addr.split(",")[0].strip() if addr else "",
            "city": "",
            "power_kw": round(max(powers), 1) if powers else None,
            "price": round(min(prices), 3) if prices else None,
            "sockets": len(conns) or None,
            "connectors": connector_groups(rows),
            "ocpi_id": None,
            "source": "ignitis",
        })
    return out


# --- OpenStreetMap (broader coverage; location + power) ----------------------

def overpass(now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    last = None
    for url in OVERPASS_MIRRORS:
        try:
            response = requests.post(url, data={"data": OVERPASS_QUERY}, timeout=(10, 110),
                                     headers={"User-Agent": "KuroKainosLietuvoje/1.0", "Accept": "application/json"})
            response.raise_for_status()
            payload = response.json()
            # Some mirrors serve daily extracts. A stalled extract must not
            # indefinitely reset the seven-day source freshness check.
            stamp = dt.datetime.fromisoformat(payload["osm3s"]["timestamp_osm_base"])
            if not dt.timedelta(minutes=-5) <= now - stamp <= dt.timedelta(days=7):
                raise ValueError("unexpected Overpass dataset timestamp")
            # Overpass can return HTTP 200 after aborting a query. Only accept
            # a complete list followed by the server's own count.
            rows = payload["elements"]
            if (payload.get("remark") or len(rows) < 2 or rows[-1].get("type") != "count"
                    or int(rows[-1]["tags"]["nodes"]) != len(rows) - 1
                    or int(rows[-1]["tags"]["total"]) != len(rows) - 1
                    or len({row["id"] for row in rows[:-1]}) != len(rows) - 1
                    or any(row.get("type") != "node" or not in_lt(row["lat"], row["lon"])
                           or row["tags"].get("amenity") != "charging_station" for row in rows[:-1])):
                raise ValueError("incomplete or unexpected Overpass charging-station response")
            return rows[:-1]
        except Exception as e:
            print(f"[warn] overpass mirror failed ({url}): {e}")
            last = e
    raise last


def osm_power_kw(tags):
    best = 0.0
    for k, v in tags.items():
        if "output" in k or k in ("maxpower", "charging_station:output"):
            m = re.search(r"(\d+(?:\.\d+)?)", str(v))
            if m:
                val = float(m.group(1))
                if val >= 1000:
                    val /= 1000.0
                if 1 <= val <= 400:
                    best = max(best, val)
    return round(best, 1) if best else None


def fetch_osm(hidden=()):
    out = []
    for el in overpass():
        t = el.get("tags", {})
        # A map pin with no access information must not reintroduce a
        # hidden Ignitis site previously caught by proximity deduplication.
        if t.get("access") in ("private", "no") or (not t.get("access") and near_any(el, hidden)):
            continue
        operator = t.get("operator") or t.get("network") or t.get("brand") or ""
        if re.search(r"ignitis", operator, re.I):
            operator = "Ignitis ON"
        operator = norm_operator(operator)
        sockets = sum(int(re.search(r"\d+", str(v)).group()) for k, v in t.items()
                      if k.startswith("socket:") and not k.endswith(("output", "voltage", "current"))
                      and re.search(r"\d", str(v))) or None
        street = " ".join(p for p in (t.get("addr:street", ""), t.get("addr:housenumber", "")) if p).strip()
        city = (t.get("addr:city") or "").strip()
        out.append({
            "lat": round(el["lat"], 6), "lon": round(el["lon"], 6),
            "name": (t.get("name") or operator or "Įkrovimo stotelė").strip(),
            "operator": operator.strip(),
            "address": street, "city": city,
            "power_kw": osm_power_kw(t),
            "price": None, "sockets": sockets, "ocpi_id": None, "source": "osm",
        })
    return out


def committed(source):
    """Last-committed chargers for one source, to fall back on if a fetch fails."""
    try:
        return [c for c in json.loads(Path(OUT).read_bytes()).get("chargers", [])
                if c.get("source") == source]
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def near_any(c, others, km=0.15):
    return any(haversine(c["lat"], c["lon"], o["lat"], o["lon"]) < km for o in others)


def separate_ignitis(official, ignitis):
    official_ignitis = [
        o for o in official if (o.get("operator") or "").strip().casefold()
        in {"ignitis on", "ignitis, uab", "uab ignitis", "ignitis"}
    ]
    return [
        g for g in ignitis
        if not any(address_key(g) and address_key(g) == address_key(o)
                   and haversine(g["lat"], g["lon"], o["lat"], o["lon"]) < 0.15
                   for o in (official if g.get("operator") == "Ignitis ON · Partner" else official_ignitis))
    ]


def prev_source_health():
    """Previously-committed per-source health, for carry-forward on fallback runs."""
    try:
        p = json.loads(Path(OUT).read_bytes())
        return p.get("source_health") or {}, p.get("generated")
    except (FileNotFoundError, json.JSONDecodeError):
        return {}, None


def prices_due(health, now):
    """Recheck after the observed :07 and :37 changes, once per window."""
    try:
        last = dt.datetime.fromisoformat(health["ocpi"]["last_success_utc"])
        window = now.replace(second=0, microsecond=0) - dt.timedelta(minutes=(now.minute - 10) % 30)
        return last > now or last < window
    except (KeyError, TypeError, ValueError):
        return True


def apply_streetlights(ocpi, sites):
    """Recheck the reviewed operator notices even when reusing cached OCPI data."""
    for c in ocpi:
        c.pop("streetlight_only", None)
        key = c.get("ocpi_id")
        if (key in sites and c.get("source") == "vialietuva-ocpi"
                and c.get("operator") == "In Balance grid, UAB" and c.get("sockets") == 1
                and sites[key] == [c.get(k) for k in ("name", "address", "lat", "lon", "power_kw")]):
            c["streetlight_only"] = True


def covered_by_registry(manual, ocpi):
    """Retire a manual pin when the same operator publishes that site."""
    operator = norm_operator(manual["operator"])
    for c in ocpi:
        if c.get("operator") != operator:
            continue
        km = haversine(manual["lat"], manual["lon"], c["lat"], c["lon"])
        if km < 0.001 or (km < 0.05 and address_key(manual) and address_key(c) == address_key(manual)):
            return True
    return False


def main(prices_only=False):
    prev, prev_gen = prev_source_health()
    if prices_only and not prices_due(prev, dt.datetime.now(dt.timezone.utc)):
        print("[ok] EV prices already checked for this half-hour window")
        return
    live = {}   # source -> did THIS run fetch it from the live upstream?
    ignitis_rates = {}
    services = {}
    hidden = []
    try:
        ignitis = fetch_ignitis(ignitis_rates, hidden, services)
    except Exception as e:
        print(f"[warn] Ignitis fetch failed: {e}")
        ignitis = []
    live["ignitis"] = bool(ignitis)
    if not ignitis:
        ignitis_rates.clear()
        services.clear()
        hidden.clear()
        ignitis = committed("ignitis")
        print(f"[warn] Ignitis empty — keeping {len(ignitis)} previously-committed Ignitis sites")
    else:
        print(f"[ok] Ignitis ON: {len(ignitis)} LT sites")

    try:
        datex = fetch_datex()
    except Exception as e:
        print(f"[warn] DATEX fetch failed: {e}")
        datex = {}
    live["datex"] = bool(datex)
    try:
        ocpi = fetch_ocpi(ignitis_rates, datex, services)
        print(f"[ok] OCPI (official, live+price): {len(ocpi)} sites, "
              f"{sum(1 for c in ocpi if c['price'] is not None)} with €/kWh")
        for source in ("datex", "ignitis"):
            matched = sum(any(c.get("price_source") == source for c in site["connectors"]) for site in ocpi)
            print(f"[ok] {source}: {matched} sites with verified fallback rates")
    except Exception as e:
        print(f"[warn] OCPI fetch failed: {e}")
        ocpi = []
    live["ocpi"] = len(ocpi) > 0
    if prices_only and not all(live.values()):
        raise ValueError("incomplete EV price refresh, keeping previous snapshot")
    if not ocpi:
        ocpi = committed("vialietuva-ocpi")
        for site in ocpi:
            site.pop("ignitis_service", None)
        if ocpi:
            print(f"[warn] OCPI empty — keeping {len(ocpi)} previously-committed OCPI sites")

    if prices_only:
        # Map-only pins do not carry prices. Keep the last full map check.
        osm = committed("osm")
        if not osm or not (prev.get("osm") or {}).get("last_success_utc"):
            raise ValueError("no prior OSM directory, full refresh required")
    else:
        try:
            osm = fetch_osm(hidden)
            print(f"[ok] OSM: {len(osm)} chargers")
        except Exception as e:
            print(f"[warn] OSM fetch failed: {e}")
            osm = []
        live["osm"] = bool(osm)
        if not osm:
            osm = committed("osm")
            print(f"[warn] OSM empty — keeping {len(osm)} previously-committed OSM chargers")

    # Optional access notes must never block status or price refreshes.
    try:
        sites = json.loads(STREETLIGHTS.read_bytes())["sites"]
        if not isinstance(sites, dict):
            raise ValueError("invalid site mapping")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"[warn] skipping streetlight notices: {exc}")
        sites = {}
    apply_streetlights(ocpi, sites)

    # Locations may be co-located but their tariff identities are independent.
    # Address/proximity is only used for deduplication, never tariff assignment.
    chargers = list(ocpi) + separate_ignitis(ocpi, ignitis)
    ign_added = len(chargers) - len(ocpi)
    for o in osm:
        if not near_any(o, chargers):
            chargers.append(o)
    print(f"[ok] merged: {len(ocpi)} OCPI + {ign_added} new Ignitis + "
          f"{len(chargers) - len(ocpi) - ign_added} OSM")

    # Manually-verified stations the public feeds miss (e.g. Elinta's own HQ
    # charger). A nearby fuzzy OSM node is dropped in favour of the verified point.
    try:
        overrides = json.loads(Path(EV_OVERRIDES).read_bytes()).get("stations", [])
    except (FileNotFoundError, json.JSONDecodeError):
        overrides = []
    overrides = [m for m in overrides if not covered_by_registry(m, ocpi)]
    for m in overrides:
        chargers = [c for c in chargers
                    if not (c.get("source") == "osm" and haversine(m["lat"], m["lon"], c["lat"], c["lon"]) < 0.4)]
        chargers.append({
            "lat": round(m["lat"], 6), "lon": round(m["lon"], 6),
            "name": (m.get("name") or m.get("operator") or "").strip(),
            "operator": norm_operator(m.get("operator") or ""),
            "address": (m.get("address") or "").strip(), "city": (m.get("city") or "").strip(),
            "power_kw": m.get("power_kw"), "price": m.get("price"),
            "sockets": m.get("sockets"), "ocpi_id": None, "source": "manual",
        })
    if overrides:
        print(f"[ok] applied {len(overrides)} manual override station(s)")

    # Don't clobber the committed file with an empty result if sources fail.
    if len(chargers) < 30:
        print(f"[error] only {len(chargers)} chargers collected — aborting WITHOUT "
              f"writing so the last good file survives.")
        sys.exit(2)

    # Per-source health: last_success_utc advances ONLY on a live fetch, so a
    # dead upstream can't hide behind carried-forward data + a fresh run stamp
    # (verify_sources warns >7 days since last success, fails >21).
    now_iso = dt.datetime.now(dt.timezone.utc).replace(microsecond=0, tzinfo=None).isoformat() + "Z"
    health = dict(prev)
    for name in live:
        carried = (prev.get(name) or {}).get("last_success_utc") or prev_gen or now_iso
        health[name] = {"live": bool(live.get(name)),
                        "last_success_utc": now_iso if live.get(name) else carried}
    payload = {
        "generated": now_iso,
        "source": "Via Lietuva (OCPI + DATEX II) + Ignitis ON + OpenStreetMap",
        "attribution": "Via Lietuva (https://ev.vialietuva.lt/atviri-duomenys-1, "
                       "https://creativecommons.org/licenses/by/4.0/). Records filtered, "
                       "grouped and matched with Ignitis ON connector rates and site status. "
                       "OpenStreetMap contributors (https://www.openstreetmap.org/copyright).",
        "count": len(chargers),
        "ocpi_count": len(ocpi),
        "with_price": sum(1 for c in chargers if c["price"] is not None),
        "source_health": health,
        "chargers": chargers,
    }
    if prices_only:
        issues = list(ev_price_problems(payload, dt.datetime.now(dt.timezone.utc)))
        if issues:
            raise ValueError(", ".join(issues))
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    # A timeout during serialization must not leave the publisher a partial file.
    tmp = Path(OUT).with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(OUT)
    finally:
        tmp.unlink(missing_ok=True)
    print(f"[ok] wrote {OUT}: {len(chargers)} chargers "
          f"({payload['with_price']} with €/kWh, {len(ocpi)} support live status)")


if __name__ == "__main__":
    main(prices_only="--prices-if-due" in sys.argv)
