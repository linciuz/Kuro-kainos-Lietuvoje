#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Independently re-read LEA, retry a missed publication and report persistent gaps."""

import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_prices as fp
import fetch_lea_portal as portal
import price_engine
import verify_sources as sources

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

STATIONS = os.path.join("data", "stations.json")


def portal_newest_price_date():
    try:
        return portal.publication_date(portal.fetch_rows())
    except Exception as e:
        print(f"[freshness] public map unavailable: {type(e).__name__}: {e}")
        return None


def lea_newest_price_date():
    date = portal_newest_price_date()
    if not price_engine.needs_archive(date):
        return date
    try:
        import lea_archive
        _, archive_date = lea_archive.latest()
        return max(date or "", archive_date)
    except Exception as e:
        print(f"[freshness] LEA workbook unavailable: {type(e).__name__}: {e}")
        return date


def our_date():
    try:
        return json.load(open(STATIONS, encoding="utf-8")).get("updated")
    except (FileNotFoundError, json.JSONDecodeError):
        return None


# Cross-run memory of an observed LEA gap, committed by the workflows.
# MEASURED 2026-07-16 ~11:00 LT: at the instant LEA publishes, their page can
# show the new file while the download still serves yesterday's (CDN/SharePoint
# propagation race) — the next 15-min run healed it. A gap younger than GRACE
# therefore only WARNS; only a gap that PERSISTS goes red (one honest email,
# no publish-moment alarm spam). verify_sources.py's 13:00 rule stays the
# independent hard backstop.
GAP_MARKER = sources.GAP_MARKER
GRACE_MINUTES = sources.GRACE_MINUTES


def _read_gap():
    try:
        return sources.load(GAP_MARKER)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _note_gap(lea, ours):
    """Record when we FIRST saw this specific LEA date without matching it.
    Keeps the original first_seen while the gap is unchanged."""
    g = _read_gap()
    if not g or g.get("lea") != lea:
        g = {"lea": lea, "ours": ours,
             "first_seen_utc": dt.datetime.now(dt.timezone.utc)
                 .replace(microsecond=0).isoformat()}
        with open(GAP_MARKER, "w", encoding="utf-8") as out:
            json.dump(g, out, indent=2)
        print(f"[freshness] gap marker written: behind {lea} since {g['first_seen_utc']}")
    return g


def _clear_gap():
    if os.path.exists(GAP_MARKER):
        os.remove(GAP_MARKER)
        print("[freshness] gap resolved — marker cleared.")


def _gap_age_minutes(g):
    try:
        first = dt.datetime.fromisoformat(g["first_seen_utc"])
        return (dt.datetime.now(dt.timezone.utc) - first).total_seconds() / 60
    except (KeyError, TypeError, ValueError):
        return None


def check_only():
    """Recheck the live publication after commit. Replay owns the daily alert
    unless the pre-commit evaluation failed to produce a verdict."""
    lea, ours = lea_newest_price_date(), our_date()
    print(f"[freshness gate] LEA newest PRICE file: {lea or '?'} | our data: {ours or '?'}")
    if lea is None:
        # Don't silently pass: unreachable-from-runner is exactly how the viada.lt
        # datacenter-IP block looked. The local-file gate (verify_sources.py)
        # still enforces business-day freshness, so this stays a warning.
        print("::warning::LEA page unreachable from this runner — could not ground-truth "
              "the published date (possible bot-block; verify_sources.py still enforces age).")
        return 0
    if not ours or ours < lea:
        g = _read_gap() or {}
        age = _gap_age_minutes(g) if g.get("lea") == lea else None
        if age is not None and age > GRACE_MINUTES:
            # The pre-commit station check owns the daily alert, including
            # the 13:00 backstop. Without a verdict, fail loudly as before.
            if os.path.exists(sources.GATE_VERDICT):
                print(f"::warning::Still behind LEA ({ours} vs {lea}, {age:.0f} min). "
                      "Daily alert handled by the station freshness check.")
                return 0
            print(f"::error::STALE PUBLISH: LEA has {lea} but we still publish {ours} "
                  f"after {age:.0f} min of retries. No source verdict available.")
            return 1
        print(f"::warning::Behind LEA ({ours} vs {lea}) — publish-moment race, within the "
              f"{GRACE_MINUTES}-min grace (age: {age if age is not None else 0:.0f} min). "
              f"The next scheduled run should heal it; persisting past grace turns this red.")
        return 0
    print("[freshness gate] OK — we are current with LEA.")
    return 0


def self_heal():
    """Re-check against LEA and re-fetch if we're behind (fixes a stale-page
    race where the fetch grabbed an old listing). Non-fatal — always returns 0
    so the pipeline continues to commit whatever we have; the post-commit gate
    is what turns a genuine, unrecoverable miss into a loud failure."""
    for attempt in range(3):
        lea, ours = lea_newest_price_date(), our_date()
        print(f"[freshness] LEA newest PRICE file: {lea or '?'} | our data: {ours or '?'}")
        if lea is None:
            print("[freshness] LEA unreachable — cannot verify; leaving data as-is.")
            return 0
        if ours and ours >= lea:
            print("[freshness] OK — we are current with LEA (nothing newer to fetch).")
            _clear_gap()
            return 0
        print(f"[freshness] behind LEA — we have {ours}, LEA has {lea}. Re-fetching (attempt {attempt + 1}/3).")
        try:
            fp.main()   # re-run the fetch; picks the newest file on the page
        except SystemExit:
            pass
        except Exception as e:
            print(f"[freshness] re-fetch raised {type(e).__name__}: {e}")
        time.sleep(3)
    # Still behind: stamp (or keep) the gap marker so the gate can tell a fresh
    # publish-moment race from a persistent failure. Committed with the data.
    lea, ours = lea_newest_price_date(), our_date()
    if lea and (not ours or ours < lea):
        _note_gap(lea, ours)
    elif lea:
        _clear_gap()
        return 0
    print("[freshness] still behind after 3 attempts — the post-commit gate decides loudness.")
    return 0


if __name__ == "__main__":
    sys.exit(check_only() if "--check-only" in sys.argv else self_heal())
