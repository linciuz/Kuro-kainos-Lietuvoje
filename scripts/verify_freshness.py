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
GAP_MARKER = os.path.join("data", "_lea_gap.json")
GRACE_MINUTES = 45


def _read_gap():
    try:
        return json.load(open(GAP_MARKER, encoding="utf-8"))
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
        json.dump(g, open(GAP_MARKER, "w", encoding="utf-8"), indent=2)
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
    except (KeyError, ValueError):
        return None


def check_only():
    """Just compare — no re-fetch. Used as the final GATE after commit.
    Behind LEA and the gap has PERSISTED past GRACE_MINUTES -> exit 1 (red run,
    owner gets an email). A younger gap -> ::warning:: only, because the dense
    15-min schedule usually heals the publish-moment race on the next run."""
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
            # One red per gap: only the run whose self-heal ARMED the alarm
            # (alarmed_at within ~20 min) fails; later runs warn on green so a
            # persistent external outage sends one email, not four an hour.
            recent_alarm = False
            try:
                aat = g.get("alarmed_at")
                recent_alarm = bool(aat) and (dt.datetime.now(dt.timezone.utc)
                    - dt.datetime.fromisoformat(aat)).total_seconds() < 20 * 60
            except (TypeError, ValueError):
                pass
            if recent_alarm or not g.get("alarmed"):
                print(f"::error::STALE PUBLISH: LEA has {lea} but we still publish {ours} "
                      f"after {age:.0f} min of retries. fetch_prices cannot pick it up "
                      f"(bot-block? SharePoint link/format change?). "
                      f"Run `python scripts/verify_freshness.py` locally to reproduce.")
                return 1
            print(f"::warning::[repeat — already alarmed] still behind LEA ({ours} vs {lea}, "
                  f"{age:.0f} min) — retries continue every run; a NEW gap re-alarms red.")
            return 0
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
    # Once the gap outlives the grace period, mark it alarmed (with a timestamp)
    # so the gate reds exactly ONCE per gap instead of every 15-min run.
    lea, ours = lea_newest_price_date(), our_date()
    if lea and (not ours or ours < lea):
        g = _note_gap(lea, ours)
        age = _gap_age_minutes(g)
        if age is not None and age > GRACE_MINUTES and not g.get("alarmed"):
            g["alarmed"] = True
            g["alarmed_at"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
            json.dump(g, open(GAP_MARKER, "w", encoding="utf-8"), indent=2)
            print("[freshness] gap outlived the grace period — alarm armed for this run's gate.")
    print("[freshness] still behind after 3 attempts — the post-commit gate decides loudness.")
    return 0


if __name__ == "__main__":
    sys.exit(check_only() if "--check-only" in sys.argv else self_heal())
