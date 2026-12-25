#!/usr/bin/env python3
"""Publish Lithuanian fuel prices using the public LEA map or its daily archive."""

import datetime as dt
import json
import os
import sys

import fetch_lea_portal as portal

# Make stdout/stderr UTF-8 so Lithuanian text in the logs doesn't crash on a
# Windows console (cp1252). No-op where stdout is already UTF-8 (e.g. CI).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

PAGE_URL = "https://www.ena.lt/degalu-kainos-degalinese/"
OUT_PATH = os.path.join("data", "stations.json")
DEBUG_PATH = os.path.join("data", "_price_source_debug.json")
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def station_key(net, addr, muni):
    """One station identity rule for BOTH price sources (Excel + portal), so the
    two can never disagree about what counts as the same physical station."""
    return f"{net}|{addr}|{muni}"


def summarize(stations):
    out = {}
    for fuel in ("petrol95", "diesel", "lpg"):
        vals = [s[fuel] for s in stations if s.get(fuel)]
        if vals:
            out[fuel] = {"min": round(min(vals), 3),
                         "avg": round(sum(vals) / len(vals), 3),
                         "max": round(max(vals), 3),
                         "count": len(vals)}
    return out


def committed_date():
    try:
        with open(OUT_PATH, encoding="utf-8") as source:
            return json.load(source).get("updated") or ""
    except FileNotFoundError:
        return ""


def main(results=None):
    source = "Lietuvos energetikos agentūra (ena.lt)"
    source_url = PAGE_URL
    # Diagnostics are committed (data/_price_source_debug.json) because the fetch
    # step is non-fatal and the Actions log API needs auth we do not have — that
    # combination once hid a 2-day outage behind green runs.
    import price_engine
    committed = committed_date()
    dbg = {"checked_utc": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
    stations = file_date = None
    engine_meta = None
    try:
        if results is None:
            results = price_engine.poll_lea(committed)
        dbg["sources"] = [{k: r.get(k) for k in ("source", "ok", "date", "error", "fetched_utc")}
                          for r in results]
        # A current workbook can mask a prolonged intraday outage.
        if not results[0].get("rows"):
            since = dbg["checked_utc"]
            try:
                with open(DEBUG_PATH, encoding="utf-8") as prior:
                    since = json.load(prior).get("map_unavailable_since_utc") or since
            except (OSError, ValueError, AttributeError):
                pass
            dbg["map_unavailable_since_utc"] = since
        previous = None
        if committed and (results[0].get("rows") or any(r["ok"] for r in results)):
            with open(OUT_PATH, encoding="utf-8") as source_file:
                previous = json.load(source_file)
        stations, file_date, engine_meta = price_engine.resolve(results, previous)
        dbg.update(engine="ok", file_date=file_date,
                   stations=len(stations), winners=engine_meta.get("winner_counts"),
                   sources=engine_meta.get("sources"))
        if "reports_applied" in engine_meta:
            dbg["reports_applied"] = engine_meta["reports_applied"]
    except Exception as e:
        import traceback
        dbg.update(engine="FAILED", error=f"{type(e).__name__}: {e}",
                   trace=traceback.format_exc()[-700:])
        print(f"[error] could not resolve prices ({type(e).__name__}: {e}) — "
              f"keeping the last good data.")
    try:
        os.makedirs(os.path.dirname(DEBUG_PATH), exist_ok=True)
        with open(DEBUG_PATH, "w", encoding="utf-8") as handle:
            json.dump(dbg, handle, ensure_ascii=False, indent=1)
    except OSError as e:
        print(f"[warn] could not write price diagnostics: {e}")
    if stations is None:
        sys.exit(1)

    # A same-day workbook is a 10:00 snapshot and could roll back intraday prices.
    if file_date == committed and engine_meta["selected"] == "sharepoint":
        print("[info] keeping existing prices over same-day morning archive")
        return
    if file_date and committed and file_date < committed:
        print(f"[error] newest fetchable file is {file_date} but committed data is {committed} — "
              f"refusing to regress. Keeping the newer committed data (LEA page mid-edit?).")
        sys.exit(5)
    print(f"[info] parsed {len(stations)} stations")

    # Use the file's own date; warn loudly if it is stale (LEA sometimes leaves
    # old daily snapshots linked) or if averages look implausible.
    # NO today() fallback: stamping an undated workbook with today's date would
    # fake freshness and blind every downstream age gate. If the date column
    # vanishes (format change), fail and keep the last good file instead.
    if not file_date:
        print("[error] no date column detected — refusing to stamp today() over unknown-age data.")
        sys.exit(4)
    updated = file_date
    age = (dt.date.today() - dt.date.fromisoformat(file_date)).days
    print(f"[info] data date (from file): {file_date} ({age} day(s) old)")
    if age > 3:
        print(f"[warn] LEA file looks STALE ({age} days old) - check the source link!")

    summary = summarize(stations)
    p95 = summary.get("petrol95", {}).get("avg")
    if p95 and not (1.0 <= p95 <= 2.5):
        print(f"[warn] 95 average €{p95} is outside the plausible band - parser may be off.")

    payload = {
        "updated": updated,
        "source": source,
        "source_url": source_url,
        "price_engine": engine_meta,
        "summary": summary,
        "stations": sorted(stations, key=lambda s: (s.get("municipality") or "", s.get("network") or "")),
    }
    if "publication_summary" in engine_meta:
        payload["publication_summary"] = engine_meta.pop("publication_summary")
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    tmp = str(OUT_PATH) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT_PATH)
    if engine_meta["selected"] == "portal" or "reports_applied" in engine_meta:
        try:
            portal.write_snapshot(results[0]["rows"])
        except (OSError, ValueError) as e:
            print(f"::warning::coordinate snapshot unchanged: {e}")
    print(f"[ok] wrote {OUT_PATH} ({len(stations)} stations)")


if __name__ == "__main__":
    main()
