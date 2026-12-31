#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Use LEA's live station map, falling back to its official morning workbook.

The map supplies per-fuel Vilnius timestamps. The annual workbook has one
10:00 snapshot per business day and no intraday updates. A full publication
replaces the previous day. Until then, individual later LEA reports can
update exact station/fuel matches without changing the publication date.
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

def from_portal(*, allow_partial=False):
    """Fetch prices without writing files, including unpriced stations for the map."""
    import fetch_prices as fp
    rows = portal.fetch_rows()
    date = portal.publication_date(rows)
    if not date and not allow_partial:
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
    result = _result("portal", bool(date), list(st.values()), date)
    if not date:
        result["partial"] = True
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
            if len({stamp for stamp, _ in stamps}) > 1:
                s["fuel_updated"] = {
                    f: prov[k, f][0].astimezone(VILNIUS).isoformat(timespec="seconds")
                    for f in FUELS if (k, f) in prov
                }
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

# Official operator labels paired with raw LEA identities on 2026-12-29.
# https://www.saurida.lt/kuro-kainos-degalinese/ and https://www.saurida.lt/degalines/
# Use LEA spellings here even where the display address differs. New and moved
# sites need a reviewed pair before their operator prices can be applied.
SAURIDA_SITES = {
    "Akmenė": ("Akmenės I k., Plento g. 1, 85380", "Akmenės r. sav."),
    "Alytus, Miškininkų g.": ("Alytus, Miškininkų g. 7, 62201", "Alytaus m. sav."),
    "Alytus, Pramonės g.": ("Alytus, Pramonės g. 5, 62323", "Alytaus m. sav."),
    "Babtai": ("Babtai, Vandžiogalos g. 3, 54328", "Kauno r. sav."),
    "Domeikava": ("Domeikava, Muitinės g. 2, 54359", "Kauno r. sav."),
    "Kalvarija": ("Kreivukės k., 69232", "Kalvarijos sav."),
    "Kaunas": ("Kaunas, Garažų g. 20, 50314", "Kauno m. sav."),
    "Klaipėda": ("Klaipėda, Jūrininkų pr. 29, 95225", "Klaipėdos r. sav."),
    "Kušliškiai": ("Kušliškių k. Suvalkijos g. 15, 69200", "Kalvarijos sav."),
    "Lazdijai": ("Panarvės k., 67168", "Lazdijų r. sav."),
    "Lekėčiai": ("Lėkėčių k., Šakių g. 3, 71229", "Šakių r. sav."),
    "Marijampolė": ("Marijampolė, Statybininkų g. 8, 68108", "Marijampolės sav."),
    "Mauručiai": ("Mauručiai, Liepų g. 20, 59290", "Prienų r. sav."),
    "N.Akmenė": ("Naujoji Akmenė, V. Kudirkos g. 18A, 85171", "Akmenės r. sav."),
    "Neveronys, Martinavos g.": ("Neveronių k., Martinavos g. 1, 54475", "Kauno m. sav."),
    "Pageležiai": ("Pageležių k, 20278", "Ukmergės r. sav."),
    "Pašakarniai": ("Pašakarnių k. Pašakarnių g. 1, 85271", "Akmenės r. sav."),
    "Pašvenčiai": ("Pašvenčio k., 74218", "Jurbarko r. sav."),
    "Prienai": ("Ignacavos k., Kauno pl. 18, 59149", "Prienų r. sav."),
    "Radviliškis": ("Radviliškis, Gedimino g. 50C, 82482", "Radviliškio r. sav."),
    "Rumšiškės": ("Rumšiškės, Lekavičiaus g. 71, 56337", "Kaišiadorių r. sav."),
    "Skuodas": ("Skuodas, Vytauto g. 20, 98123", "Skuodo r. sav."),
    "Ukmergė, Kareivinių g.": ("Ukmergė, Kareivinių g. 64, 20184", "Ukmergės r. sav."),
    "Ukmergė, Vilniaus g.": ("Ukmergė, Vilniaus g. 122, 20168", "Ukmergės r. sav."),
    "Velžiai": ("Velžių k., Radviliškio plentas 2, 82218", "Radviliškio r. sav."),
    "Vilnius, Jankiškių g.": ("Vilnius, Jankiškių g. 43a, 02300", "Vilniaus m. sav."),
    "Vilnius, Rygos g. 2B": ("Vilnius, Rygos g. 2, 05264", "Vilniaus m. sav."),
    "Vilnius, Stanevičiaus g. 3A": ("Vilnius, Stanevičiaus g. 3A, 07131", "Vilniaus m. sav."),
    "Visaginas": ("Visaginas, Kosmoso g. 1, 31142", "Visagino sav."),
    "Zujūnai": ("Zujūnai, Buivydiškių g. 1A, 14160", "Vilniaus r. sav."),
    "Čekoniškės": ("Čekoniškių k., 14207", "Vilniaus r. sav."),
    "Šiauliai, Pramonės g.": ("Šiauliai, Pramonės g. 7C, 78140", "Šiaulių m. sav."),
    "Šiauliai, Vilniaus g.": ("Šiauliai, Vilniaus g. 373A, 76326", "Šiaulių m. sav."),
    "Šilalė": ("Šilalė, Rytinio kelio g. 19, 75133", "Šilalės r. sav."),
}


def match_saurida_rows(rows, stations):
    """Match only one operator row to one complete, unambiguous LEA identity."""
    def clean(value):
        return " ".join((value or "").split())

    sites = {}
    for station in stations:
        if station.get("network") == SAURIDA_NETWORK:
            key = clean(station.get("address")), clean(station.get("municipality"))
            sites.setdefault(key, []).append(station)

    prices = {}
    for row in rows:
        key = SAURIDA_SITES.get(clean(row.get("name")))
        if key:
            prices.setdefault(key, []).append(row)
    return [(group[0], sites[key][0]) for key, group in prices.items()
            if len(group) == 1 and len(sites.get(key, ())) == 1]


def saurida_overlay(stations):
    """Serve the operator's own prices only for verified matches newer than LEA."""
    try:
        with open(SAURIDA_PATH, encoding="utf-8") as handle:
            d = json.load(handle)
        fetched = _parse_ts(d["fetched"])
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return 0
    age = _now_utc() - fetched if fetched else None
    if (d.get("source") != "Saurida" or d.get("scope") != "per_station"
            or d.get("stale_kept") or d.get("generated_stale_kept")
            or age is None or not dt.timedelta(0) <= age <= dt.timedelta(hours=SAURIDA_MAX_AGE_H)):
        print("[engine] saurida: no fresh per-station snapshot, keeping LEA prices")
        return 0

    rows = d.get("prices") or []
    pairs = match_saurida_rows(rows, stations)
    if len(pairs) != len(rows):
        print(f"::warning::[engine] saurida: skipped {len(rows) - len(pairs)} operator rows "
              "without a unique address match. Check SAURIDA_SITES against the directory.")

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
            s.pop("fuel_updated", None)
            s["price_updated"] = stamp
            s["price_src"] = "saurida"
            s.pop("price_intraday", None)   # not an LEA record stamp; wording differs
            s.pop("price_time", None)
            applied += 1
    print(f"[engine] saurida: {len(pairs)}/{len(rows)} rows joined, {applied} stations "
          f"served from the operator's own page")
    return applied


def poll_lea(committed=None):
    """The morning workbook cannot improve a current intraday publication."""
    results = []
    for name, fn in (("portal", from_portal), ("sharepoint", from_sharepoint)):
        try:
            r = fn(allow_partial=True) if name == "portal" else fn()
            if r["ok"]:
                print(f"[engine] {name}: OK, date {r['date']}, {len(r['stations'])} stations")
            else:
                print("[engine] LEA map has individual reports only")
        except Exception as e:
            r = _result(name, False, error=f"{type(e).__name__}: {e}")
            if name == "portal":
                print("::warning::LEA public map failed. Retaining last good prices unless a newer workbook is available.")
            print(f"[engine] {name}: FAILED — {r['error']}")
        results.append(r)
        if name == "portal" and not needs_archive(max(r["date"] or "", committed or "")):
            break

    return results


def apply_reports(stations, reports, publication):
    """Apply updates and explicit LEA corrections to exact station and fuel matches."""
    incoming = {(s["network"], s["address"], s["municipality"]): s for s in reports}
    accepted = 0
    now = _now_utc()
    for station in stations:
        row = incoming.get((station["network"], station["address"], station["municipality"]))
        if not row:
            continue
        stamps = {f: station.get("fuel_updated", {}).get(f, station.get("price_updated"))
                  for f in FUELS if station.get(f) is not None}
        updates = {}
        for fuel in FUELS:
            if row.get(fuel) is None:
                continue
            if "_ts" in row:
                instant = row["_ts"].get(fuel)
            else:
                # Replaying previously published LEA prices over a delayed map.
                # A fuel removed from LEA's catalogue must stay removed.
                if row.get("price_src") != "portal" or fuel not in station["fuels"]:
                    continue
                instant = _parse_ts(row.get("fuel_updated", {}).get(fuel, row.get("price_updated")))
            if not instant or instant > now:
                continue
            local = instant.astimezone(VILNIUS)
            if local.date().isoformat() < publication:
                continue
            previous = _parse_ts(stamps.get(fuel))
            if previous and instant < previous:
                continue
            if previous == instant:
                # LEA sometimes corrects a price without changing its 10:00 stamp.
                # Only a current map quote can win a tie, never a stored replay.
                if ("_ts" not in row or station.get("price_src") not in ("portal", "sharepoint")
                        or station[fuel] == row[fuel]):
                    continue
            updates[fuel] = local.isoformat(timespec="seconds")
        if station.get("price_src") == "saurida" and stamps.keys() - updates.keys():
            continue  # never relabel a retained operator price as a map quote
        for fuel, timestamp in updates.items():
            station[fuel] = row[fuel]
            if fuel not in station["fuels"]:
                station["fuels"].append(fuel)
            stamps[fuel] = timestamp
            accepted += 1
        if updates:
            latest = max((t for t in stamps.values() if t), key=_parse_ts)
            station.update(price_src="portal", price_updated=latest)
            station.pop("no_price", None)
            if len(set(stamps.values())) > 1:
                station["fuel_updated"] = stamps
            else:
                station.pop("fuel_updated", None)
            station.pop("price_time", None)
            station.pop("price_intraday", None)
            if latest[:10] > publication or latest[11:19] > "10:00:00":
                station.update(price_intraday=True, price_time=latest[11:16])
    return accepted


def resolve(results=None, previous=None):
    """Use one complete LEA publication. Prefer the live map on equal dates."""
    if results is None:
        results = poll_lea()
    ok = [r for r in results if r["ok"]]
    report = results[0]
    best = max(ok, key=lambda r: r["date"], default=None)
    # A rolling map can still have a quorum on an older day while individual
    # stations report newer changes. Never downgrade a newer national release.
    baseline = max((best or {}).get("date", ""), (previous or {}).get("updated", ""))
    partial = report["source"] == "portal" and bool(report.get("rows")) and (
        not report["ok"] or (report["date"] < baseline and any(
            t.astimezone(VILNIUS).date().isoformat() >= baseline
            for row in report["stations"] for t in row.get("_ts", {}).values())))
    if partial and previous and previous.get("stations") and previous.get("summary") and (
            not best or previous["updated"] >= best["date"]):
        best = {"source": "retained", "date": previous["updated"]}
        stations = previous["stations"]
    elif best:
        stations = merge([best])
    else:
        raise RuntimeError("every price source failed")
    import fetch_prices as fp
    publication_summary = None
    if best["source"] == "portal" and any(
            (s.get("price_updated") or "")[:10] > best["date"] for s in stations):
        # If today's changes arrive mixed into yesterday's full map, retain
        # yesterday's national numbers. A first import can only use prices
        # that actually belong to the day with national coverage.
        if previous and previous.get("summary") and previous["updated"] == best["date"]:
            publication_summary = previous.get("publication_summary") or previous["summary"]
        else:
            publication_summary = fp.summarize([
                {f: s[f] if (s.get("fuel_updated", {}).get(f) or s.get("price_updated") or "")[:10]
                 == best["date"] else None for f in FUELS} for s in stations
            ])
    if best["source"] != "retained" and previous and previous.get("stations"):
        # A cached full list may arrive after a newer intraday update. Only
        # timestamps on or after the publication date can survive the merge.
        original_summary = fp.summarize(stations)
        preserved = apply_reports(stations, previous["stations"], best["date"])
        if preserved:
            print(f"[engine] kept {preserved} newer LEA quotes over delayed data")
            if any((s.get("price_updated") or "")[:10] > best["date"] for s in stations):
                publication_summary = publication_summary or original_summary
    if partial:
        if best["source"] == "retained":
            publication_summary = previous.get("publication_summary") or previous["summary"]
        elif not publication_summary:
            publication_summary = fp.summarize(stations)
        accepted = apply_reports(stations, report["stations"], best["date"])
        print(f"[engine] accepted {accepted} new or corrected station/fuel reports over {best['date']}")
    # Applied AFTER the LEA merge and only where it is strictly newer, so LEA
    # stays the default and the operator's own page only wins when it is ahead.
    if best["source"] != "retained":
        # A newer operator check can arrive before today's national release.
        # Keep its quotes live without changing the prior day's history.
        before_operator = publication_summary or fp.summarize(stations)
        if saurida_overlay(stations) and any(
                s.get("price_src") == "saurida" and s["price_updated"][:10] > best["date"]
                for s in stations):
            publication_summary = before_operator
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
        "saurida_served": by_src.get("saurida", 0),
        "sources": [{k: r[k] for k in ("source", "ok", "date", "error",
                                      "retired", "fetched_utc", "partial") if k in r}
                    for r in results],
    }
    if partial:
        meta["reports_applied"] = accepted
    if publication_summary:
        meta["publication_summary"] = publication_summary
    print(f"[engine] merged {len(stations)} stations ({len(priced)} priced), "
          f"date {updated}, winners: {by_src}")
    return stations, updated, meta


if __name__ == "__main__":
    st, upd, meta = resolve()
    print(json.dumps(meta, ensure_ascii=False, indent=1))
