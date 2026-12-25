#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Refresh LEA once and verify the resulting publication after the data commit."""

import datetime as dt
import json
import os
import sys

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
OBSERVATION = sources.LEA_OBSERVATION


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
        return sources.load(STATIONS).get("updated")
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


def check_only(recorded=False):
    """Compare the run's source evidence with disk. Standalone checks still query LEA."""
    ours = our_date()
    if recorded:
        try:
            observation = sources.load(OBSERVATION)
            lea = observation["latest"]
            if observation.get("reused"):
                print(f"[freshness gate] Cached LEA observation. Last complete publication: {ours or '?'}")
                return 0 if ours else 1
            if observation["processing_failed"]:
                if os.path.exists(sources.GATE_VERDICT):
                    print("::warning::LEA processing failure handled by the daily source gate.")
                    return 0
                print("::error::Failed to publish usable LEA data. See the price refresh step.")
                return 1
            if not lea and observation["map_received"] and ours:
                print(f"[freshness gate] Partial map. Last complete publication: {ours or '?'}")
                return 0
        except (OSError, KeyError, TypeError, ValueError):
            print("::error::Missing LEA observation for this run.")
            return 1
    else:
        lea = lea_newest_price_date()
    print(f"[freshness gate] LEA newest PRICE file: {lea or '?'} | our data: {ours or '?'}")
    if lea is None:
        # Don't silently pass: unreachable-from-runner is exactly how the viada.lt
        # datacenter-IP block looked. The local-file gate (verify_sources.py)
        # still enforces business-day freshness, so this stays a warning.
        print("::warning::No full LEA publication retrieved. The local date check still applies.")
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
    print("[freshness gate] OK — the observed LEA publication is covered.")
    return 0


def recent_map(committed):
    """Collapse clustered triggers within LEA's five-minute public cache lifetime."""
    if price_engine.needs_archive(committed) or _read_gap():
        return False
    try:
        snapshot = sources.load(portal.OUT)
        age = price_engine._now_utc() - sources.parse_utc(snapshot["generated"])
        return (snapshot.get("source_url") == portal.SITE and snapshot["count"] >= 500
                and dt.timedelta(0) <= age < dt.timedelta(minutes=5))
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return False


def refresh(reuse_recent=False):
    """Fetch once. Compare the source date to the actual output even if publishing fails."""
    committed = our_date()
    if reuse_recent and recent_map(committed):
        print("[freshness] Using an accepted LEA map less than five minutes old.")
        with open(OBSERVATION, "w", encoding="utf-8") as handle:
            json.dump({"latest": None, "map_received": True, "processing_failed": False,
                       "reused": True}, handle)
        return 0
    results = price_engine.poll_lea(committed)
    latest = max((r["date"] for r in results if r["ok"]), default=None)
    map_received = bool(results[0].get("rows"))
    processed = False
    try:
        fp.main(results)
        processed = True
    finally:
        ours = our_date()
        print(f"[freshness] LEA full publication: {latest or '?'} | our data: {ours or '?'}")
        if latest and (not ours or ours < latest):
            _note_gap(latest, ours)
        elif ours and (_read_gap() or {}).get("lea", "") <= ours:
            _clear_gap()
        # This file never leaves the job. The post-commit check can verify
        # the published date without re-querying a cached or throttled map.
        with open(OBSERVATION, "w", encoding="utf-8") as handle:
            # A stale source, unlike a local processing error, is handled by
            # the business-day gate and must not generate a second email.
            failed = not processed and (map_received or latest is not None) and (
                not latest or not ours or latest == ours)
            json.dump({"latest": latest, "map_received": map_received,
                       "processing_failed": failed}, handle)
    return 0


if __name__ == "__main__":
    if "--check-only" in sys.argv:
        sys.exit(check_only(recorded="--recorded" in sys.argv))
    sys.exit(refresh(reuse_recent="--reuse-recent" in sys.argv))
