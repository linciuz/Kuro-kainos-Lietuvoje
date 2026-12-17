#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Use LEA's live station map, falling back to its official morning workbook.

The map supplies per-fuel Vilnius timestamps. The annual workbook has one
10:00 snapshot per business day and no intraday updates. Never fill gaps in
one day's map with a different day's prices. Power BI adds registry entries
only. A newer verified Saurida price can still supersede the LEA quote.
"""

import datetime as dt
import json
import os
import re
import sys

import fetch_lea_portal as portal
from verify_sources import required_date

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

VILNIUS = portal.VILNIUS
FUELS = ("petrol95", "diesel", "lpg")
PORTAL_FUELS = portal.FUELS
PUBLISH_HOUR_LT = 10


def _now_utc():
    return dt.datetime.now(dt.timezone.utc)


def _parse_ts(s):
    """'2026-07-28T12:39:45.000000Z' / '2026-07-28 12:39:45' -> aware UTC."""
    if not s:
        return None
    t = str(s).strip().replace("Z", "+00:00")
    try:
        d = dt.datetime.fromisoformat(t)
    except ValueError:
        m = re.search(r"20\d\d-\d\d-\d\d", t)
        if not m:
            return None
        d = dt.datetime.fromisoformat(m.group(0))
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def snapshot_ts(date_str):
    """A file/snapshot dated D counts as published D at 10:00 Vilnius."""
    try:
        d = dt.date.fromisoformat(date_str)
    except (TypeError, ValueError):
        return None
    return dt.datetime.combine(d, dt.time(PUBLISH_HOUR_LT), tzinfo=VILNIUS).astimezone(dt.timezone.utc)


def _result(name, ok, stations=None, date=None, error=None):
    return {"source": name, "ok": ok, "stations": stations or [],
            "date": date, "error": error, "retired": False,
            "fetched_utc": _now_utc().replace(microsecond=0).isoformat().replace("+00:00", "Z")}


# ------------------------------------------------------------------ sources --

def from_portal():
    """Fetch prices without writing files, including unpriced stations for the map."""
    import fetch_prices as fp
    rows = portal.fetch_rows()
    date = portal.publication_date(rows)
    if not date:
        raise RuntimeError("no full dated LEA publication")
    st = {}
    for r in rows:
        if not r.get("is_active", True):
            continue
        net = (r.get("company_name") or "").strip()
        if not net:
            continue
        k = fp.station_key(net, (r.get("address") or "").strip(),
                           (r.get("municipality") or "").strip())
        s = st.setdefault(k, {"network": net, "address": (r.get("address") or "").strip(),
                              "municipality": (r.get("municipality") or "").strip(),
                               "locality": "", "petrol95": None, "diesel": None, "lpg": None,
                               "fuels": [],
                              "_ts": {}})
        fuel = PORTAL_FUELS.get(r.get("fuel_type"))
        if fuel and fuel not in s["fuels"]:
            s["fuels"].append(fuel)
        price = round(float(r["price"]), 3) if r.get("price") is not None else None
        if fuel and price and 0.3 < price < 3.5:
            s[fuel] = price
            ts = _parse_ts(r.get("submitted_at"))
            if ts:
                s["_ts"][fuel] = ts
    result = _result("portal", True, list(st.values()), date)
    result["rows"] = rows
    return result


def from_sharepoint():
    import lea_archive
    stations, date = lea_archive.latest()
    return _result("sharepoint", True, stations, date)


def needs_archive(date):
    """Retry through the annual workbook only if the map is missing or behind."""
    due = required_date(_now_utc().astimezone(VILNIUS), PUBLISH_HOUR_LT)
    return not date or date < due.isoformat()


# ------------------------------------------------------------------- merge ---

def merge(results):
    """Per station AND per fuel, keep the price with the newest timestamp."""
    import fetch_prices as fp
    merged, prov = {}, {}
    for res in results:
        if not res["ok"]:
            continue
        snap = snapshot_ts(res["date"])
        for s in res["stations"]:
            k = fp.station_key(s.get("network") or "", s.get("address") or "",
                               s.get("municipality") or "")
            tgt = merged.setdefault(k, {"network": s.get("network") or "",
                                        "address": s.get("address") or "",
                                        "municipality": s.get("municipality") or "",
                                        "locality": s.get("locality") or "",
                                         "petrol95": None, "diesel": None, "lpg": None,
                                         "fuels": []})
            if not tgt.get("locality") and s.get("locality"):
                tgt["locality"] = s["locality"]
            for f in FUELS:
                if f in (s.get("fuels") or []) and f not in tgt["fuels"]:
                    tgt["fuels"].append(f)
            for f in FUELS:
                price = s.get(f)
                if price is None:
                    continue
                ts = (s.get("_ts") or {}).get(f) or snap
                if ts is None:
                    continue
                cur = prov.get((k, f))
                if cur is None or ts > cur[0]:
                    prov[(k, f)] = (ts, res["source"])
                    tgt[f] = price
                    if f not in tgt["fuels"]:
                        tgt["fuels"].append(f)
    # attach provenance: newest stamp across the station's fuels
    for k, s in merged.items():
        s["fuels"] = [f for f in FUELS if f in s["fuels"]]
        if not any(s[f] is not None for f in FUELS):
            s["no_price"] = True
        stamps = [(prov[(k, f)][0], prov[(k, f)][1]) for f in FUELS if (k, f) in prov]
        if stamps:
            newest = max(stamps, key=lambda x: x[0])
            ts = newest[0]
            local = ts.astimezone(VILNIUS)
            s["price_updated"] = local.replace(microsecond=0).isoformat()
            s["price_src"] = newest[1]
            # INTRADAY = this RECORD carries a stamp later than the day's
            # official 10:00 snapshot. NOTE (measured 2026-08-02): submitted_at
            # is "record last touched", NOT "operator submitted a new price" —
            # all 2086 rows carried that day's stamp including 1897 with no
            # price at all, and priced rows arrived in batches (184 at 07:30).
            # So this flag means "fresher record than the morning list", which
            # is all we can honestly support; the UI wording says exactly that.
            # Computed here (not in the app) so the UI stays dumb and this stays
            # testable: the app just shows a clock when the flag is set.
            snap = snapshot_ts(local.date().isoformat())
            if snap and ts > snap:
                s["price_intraday"] = True
                s["price_time"] = local.strftime("%H:%M")
    return list(merged.values())


SAURIDA_PATH = os.path.join("data", "sources", "saurida.json")
SAURIDA_NETWORK = "UAB Saurida"
SAURIDA_MAX_AGE_H = 48        # fetched daily; older than this and we do not trust it
SAURIDA_MAX_GAP = 0.25        # a bigger median gap means a different price BASIS, not a move
SAURIDA_STOP = {"sav", "k", "g", "pr", "al", "r", "m", "kel", "plentas"}


def _deacc(x):
    import unicodedata
    x = unicodedata.normalize("NFKD", (x or "").lower())
    return "".join(c for c in x if not unicodedata.combining(c))


def _stems(x, n=5):
    """Lithuanian place names decline hard — the operator writes "Pasakarniai"
    where LEA writes "Pasakarniu k.". Comparing 5-char stems bridges that; whole
    words do not (measured: naive matching found 2/34, stems find 29/34)."""
    ws = re.sub(r"[^a-z0-9]+", " ", _deacc(x)).split()
    return {w[:n] for w in ws if len(w) > 3 and w not in SAURIDA_STOP}


def _nums(x):
    return set(re.findall(r"\b\d{1,3}[a-z]?\b", _deacc(x)))


def match_saurida_rows(rows, stations):
    """Join operator rows to individual stations; ties remain unmatched."""
    ours = [s for s in stations if s.get("network") == SAURIDA_NETWORK]
    pairs, used = [], set()
    for p in rows:
        ps, pn = _stems(p.get("name")), _nums(p.get("name"))
        cands = []
        for i, s in enumerate(ours):
            if i in used:
                continue
            overlap = ps & _stems(f"{s.get('address')} {s.get('municipality')}")
            if not overlap:
                continue
            score = len(overlap) + (2 if pn and pn & _nums(s.get("address")) else 0)
            cands.append((score, i))
        cands.sort(key=lambda t: -t[0])
        if cands and (len(cands) == 1 or cands[0][0] > cands[1][0]):
            used.add(cands[0][1])
            pairs.append((p, ours[cands[0][1]]))
    return pairs


def saurida_overlay(stations):
    """Serve Saurida's OWN published prices where they are newer than LEA's.

    Saurida is the only Lithuanian chain besides Circle K that publishes real
    per-station prices (surveyed 2026-08-11: Viada, Baltic Petroleum, Neste,
    Emsi and Orlen retail all decline to). It is therefore the only place we can
    beat LEA when LEA lags — and LEA does lag: measured 2026-08-11, LEA had this
    chain frozen at 1.650/1.850 since 08-06 while the operator showed 1.690/1.900.

    A MIS-JOIN WOULD BE THE WORST BUG THIS APP CAN HAVE — one station's price
    shown at another station's address — so a row is used ONLY when it has a
    single unambiguous winner. Validation that the joins are right, run against
    live data: every one of the 27 matched petrol95 pairs showed the identical
    +0.040 offset, and diesel 24/27 at +0.050. Random mis-joins cannot produce
    a constant offset; a scattered distribution here would mean the matcher is
    wrong, which is exactly what the basis guard below re-checks every run.
    """
    try:
        with open(SAURIDA_PATH, encoding="utf-8") as handle:
            d = json.load(handle)
        fetched = _parse_ts(d["fetched"])
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return 0
    if not fetched or (_now_utc() - fetched).total_seconds() / 3600 > SAURIDA_MAX_AGE_H:
        print("[engine] saurida: cross-check too old to serve — leaving LEA prices")
        return 0

    rows = d.get("prices") or []
    pairs = match_saurida_rows(rows, stations)

    # BASIS GUARD. The chain being a few cents off LEA is a price move; being far
    # off means we are reading a different KIND of number (ex-VAT, a promo, or a
    # shifted column) and must not publish it. Cheap, and it re-validates the
    # matcher every run rather than trusting a one-off measurement.
    gaps = [abs(p[f] - s[f]) for p, s in pairs for f in FUELS
            if p.get(f) is not None and isinstance(s.get(f), (int, float))]
    if gaps:
        gaps.sort()
        median_gap = gaps[len(gaps) // 2]
        if median_gap > SAURIDA_MAX_GAP:
            print(f"::warning::[engine] saurida median gap vs LEA is {median_gap:.3f} "
                  f"(>{SAURIDA_MAX_GAP}) — refusing to serve; wrong price basis or bad join.")
            return 0

    local = fetched.astimezone(VILNIUS)
    stamp = local.replace(microsecond=0).isoformat()
    applied = 0
    for p, s in pairs:
        prev = _parse_ts(s.get("price_updated"))
        if prev and fetched <= prev:
            continue            # LEA already has something newer — leave it alone
        touched = False
        for f in FUELS:
            v = p.get(f)
            if v is None or v == s.get(f):
                continue
            s[f] = v
            touched = True
        if touched:
            s.pop("no_price", None)
            s["price_updated"] = stamp
            s["price_src"] = "saurida"
            s.pop("price_intraday", None)   # not an LEA record stamp; wording differs
            s.pop("price_time", None)
            applied += 1
    print(f"[engine] saurida: {len(pairs)}/{len(rows)} rows joined, {applied} stations "
          f"served from the operator's own page")
    return applied


def poll_lea():
    """Do not download the entire annual workbook while the map is current."""
    results = []
    for name, fn in (("portal", from_portal), ("sharepoint", from_sharepoint)):
        try:
            r = fn()
            print(f"[engine] {name}: OK, date {r['date']}, {len(r['stations'])} stations")
        except Exception as e:
            r = _result(name, False, error=f"{type(e).__name__}: {e}")
            if name == "portal":
                print("::warning::LEA public map failed. Checking the daily archive for a usable publication.")
            print(f"[engine] {name}: FAILED — {r['error']}")
        results.append(r)
        if name == "portal" and not needs_archive(r["date"]):
            break

    return results


def resolve(results=None):
    """Use one complete LEA publication. Prefer the live map on equal dates."""
    if results is None:
        results = poll_lea()
    ok = [r for r in results if r["ok"]]
    if not ok:
        raise RuntimeError("every price source failed")
    best = max(ok, key=lambda r: r["date"])
    stations = merge([best])
    # Applied AFTER the LEA merge and only where it is strictly newer, so LEA
    # stays the default and the operator's own page only wins when it is ahead.
    saurida_served = saurida_overlay(stations)
    priced = [s for s in stations if any(s.get(f) is not None for f in FUELS)]
    if len(priced) < 400:
        raise RuntimeError(f"merged result has only {len(priced)} priced stations")

    updated = best["date"]
    by_src = {}
    for s in stations:
        src = s.get("price_src") or "unpriced"
        by_src[src] = by_src.get(src, 0) + 1
    meta = {
        "resolved_utc": _now_utc().replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "winner_counts": by_src,
        "selected": best["source"],
        "saurida_served": saurida_served,
        "sources": [{k: r.get(k) for k in ("source", "ok", "date", "error",
                                                   "retired", "fetched_utc")}
                    for r in results],
    }
    print(f"[engine] merged {len(stations)} stations ({len(priced)} priced), "
          f"date {updated}, winners: {by_src}")
    return stations, updated, meta


if __name__ == "__main__":
    st, upd, meta = resolve()
    print(json.dumps(meta, ensure_ascii=False, indent=1))
