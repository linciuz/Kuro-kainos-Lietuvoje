#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Local-file staleness & integrity gate — the "never again" system.

Runs before publishing and replays the verdict after publishing. Catches the failure class
that network checks structurally can't: a source site blocking the runner while
every fetch step shrugs it off with "|| echo non-fatal" and the run ends green.
That exact pattern silently starved the Viada Wednesday promo for a week
(viada.lt bot-block, 2026-07-08 → 07-15) and hid a stale LEA day earlier.

For each data file there is one mechanically-checkable rule (derived from a
2026-07-15 ten-source audit): when must fresh data exist, given that LEA and
our crons run Mon–Fri only, promos matter only on Wednesdays, and Lithuanian
public holidays suppress publication. Each distinct failure alerts once per
Lithuanian business day. Later observations still appear as warnings.

Final gate exit codes: 0 no new failures, 1 at least one new failure.
"""

import datetime as dt
import json
import math
import os
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

VILNIUS = ZoneInfo("Europe/Vilnius")

# Business days an upstream may legitimately show the SAME self-stated date
# before we call the page dead rather than merely unchanged. Chains hold a
# price for days in a flat market (measured: Circle K held "rugpjucio 7"
# across a weekend and "rugpjucio 12" for three days), so this has to clear
# a normal quiet week without firing.
STATED_DEAD_BD = 10

FAILURES, WARNINGS = [], []


def fail(src, msg):
    FAILURES.append(f"[{src}] {msg}")


def warn(src, msg):
    WARNINGS.append(f"[{src}] {msg}")


def load(path):
    with open(path, encoding="utf-8") as source:
        return json.load(source)


# ---------------------------------------------------------------- calendar --

def easter_sunday(year):
    """Gregorian computus (Meeus/Jones/Butcher)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


def lt_holidays(year):
    """Lithuanian public holidays (LEA does not publish, our crons still run)."""
    fixed = [(1, 1), (2, 16), (3, 11), (5, 1), (6, 24), (7, 6),
             (8, 15), (11, 1), (11, 2), (12, 24), (12, 25), (12, 26)]
    days = {dt.date(year, m, d) for m, d in fixed}
    e = easter_sunday(year)
    days.add(e)                            # Velykos
    days.add(e + dt.timedelta(days=1))     # antroji Velykų diena
    return days


def is_business_day(d):
    return d.weekday() < 5 and d not in lt_holidays(d.year)


def prev_business_day(d):
    d -= dt.timedelta(days=1)
    while not is_business_day(d):
        d -= dt.timedelta(days=1)
    return d


def now_vilnius():
    return dt.datetime.now(VILNIUS)


def required_date(now, cutoff_hour):
    """The newest business date whose data MUST already be committed at `now`:
    today once past the cutoff on a business day, else the previous business
    day. Weekends/holidays therefore expect Friday's (pre-holiday's) data."""
    today = now.date()
    if is_business_day(today) and now.hour >= cutoff_hour:
        return today
    return prev_business_day(today)


def parse_utc(ts):
    """'2026-07-15T08:17:10Z' -> aware UTC datetime."""
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def sane(v, lo=0.3, hi=3.5):
    return isinstance(v, (int, float)) and math.isfinite(v) and lo < v < hi


# Lithuanian month names (stem match) for parsing pages' own stated dates.
LT_MONTHS = {"saus": 1, "vas": 2, "kov": 3, "baland": 4, "geguz": 5, "birz": 6,
             "liep": 7, "rugpj": 8, "rugs": 9, "spal": 10, "lapkri": 11, "gruod": 12}
_DEACC = str.maketrans("ąčęėįšųūž", "aceeisuuz")


def parse_stated_date(txt, ref):
    """Upstream pages state their price date as 'Liepos 16' or '16.07' (no
    year). Resolve against ref (today), rolling the year back across Jan 1.
    Returns a date or None - an unknown format must not fail the gate."""
    if not txt:
        return None
    txt = str(txt).strip().lower().translate(_DEACC)
    m = re.match(r"^(\d{1,2})\.(\d{1,2})\.?$", txt)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
    else:
        m = re.match(r"^([a-z]+)\s+(\d{1,2})", txt)
        if not m:
            return None
        month = next((n for stem, n in LT_MONTHS.items() if m.group(1).startswith(stem)), None)
        if not month:
            return None
        day = int(m.group(2))
    try:
        d = dt.date(ref.year, month, day)
    except ValueError:
        return None
    if d > ref + dt.timedelta(days=7):     # December date read on Jan 2
        d = d.replace(year=ref.year - 1)
    return d


# ----------------------------------------------------------------- sources --

def check_stations(now):
    src = "stations"
    try:
        d = load("data/stations.json")
        updated = dt.date.fromisoformat(d["updated"])
        stations = d["stations"]
        summary = d["summary"]
    except Exception as e:
        return fail(src, f"unreadable/malformed data/stations.json: {type(e).__name__}: {e}")
    # Parse-collapse guards (healthy file: ~660 priced + ~150 registry = ~800;
    # ~630 priced stations per fuel).
    if len(stations) < 400:
        fail(src, f"only {len(stations)} stations — parse collapse?")
    for f in ("petrol95", "diesel"):
        cnt = (summary.get(f) or {}).get("count", 0)
        if cnt < 300:
            fail(src, f"summary.{f}.count={cnt} (<300) — prices failed to parse?")
    # LEA publishes ~11:00-12:00 LT on business days; by 13:00 we must have today.
    need = required_date(now, cutoff_hour=13)
    # A confirmed map gap can mature before the 13:00 backstop. Both
    # observations describe the same missed publication.
    gap = overdue_lea_date(now)
    if gap:
        need = max(need, gap)
    if updated < need:
        fail(src, f"official prices are from {updated}, but {need} data must exist by now "
                  f"(LEA business-day rule) - users are seeing outdated prices.")
    # Plausibility bands: a column shift at LEA (e.g. a pre-tax price column)
    # would parse cleanly and publish ~25% low - averages must stay in band.
    BANDS = {"petrol95": (1.2, 2.6), "diesel": (1.2, 2.6), "lpg": (0.4, 1.2)}
    for f, (lo, hi) in BANDS.items():
        avg = (summary.get(f) or {}).get("avg")
        if avg is not None and not (lo <= avg <= hi):
            fail(src, f"summary.{f}.avg={avg} outside plausible band {lo}-{hi} EUR/l - "
                      f"column shift / unit change at LEA?")
    # Day-over-day continuity: real LT moves are cents; >8% in one step is a
    # data accident, not a market move.
    try:
        hist = load("data/price_history.json")["history"]
        prev_entry = next((h for h in reversed(hist) if h.get("date") < d["updated"]), None)
        for f in BANDS:
            cur = (summary.get(f) or {}).get("avg")
            prv = ((prev_entry or {}).get(f) or {}).get("avg")
            if cur and prv and abs(cur - prv) / prv > 0.08:
                fail(src, f"{f} national avg jumped {100 * (cur - prv) / prv:+.1f}% vs {prev_entry.get('date')} "
                          f"({prv} -> {cur}) - implausible one-step move; refusing to bless it.")
    except Exception:
        pass   # missing/short history must not block the price gate itself


def check_viada(now):
    src = "viada"
    try:
        d = load("data/sources/viada_promos.json")
        gen = parse_utc(d["generated"])
    except Exception as e:
        return fail(src, f"unreadable viada_promos.json: {type(e).__name__}: {e}")
    today = now.date()
    # Wednesday promo: if the Super trečiadieniai page exists (pointer present),
    # today's absolute prices must be in place by noon LT — this is the exact
    # user-visible regression of the 07-15 incident. When the seasonal promo
    # ends, its page 404s and the pointer drops out → clause skips (no alarm).
    has_wed_pointer = any(p.get("slug") == "super-treciadieniai" for p in d.get("promos", []))
    check = d.get("wednesday_check") or {}
    no_announcement = (
        check.get("status") == "no_announcement"
        and check.get("listing_url") == "https://www.viada.lt/akcijos/"
        and check.get("source_url") == "https://www.viada.lt/akcija/super-treciadieniai/"
        and check.get("checked") == d.get("generated")
        and gen.astimezone(VILNIUS).date() == today
        and not d.get("generated_stale_kept")
        and not d.get("wednesday") and not has_wed_pointer
    )
    if today.weekday() == 2 and now.hour >= 12 and not no_announcement and (has_wed_pointer or check):
        wed = d.get("wednesday") or {}
        if wed.get("valid_date") != today.isoformat():
            fail(src, f"it is Wednesday {today} after noon LT and the Super trečiadieniai "
                      f"prices are for '{wed.get('valid_date')}' — the Wednesday discount is "
                      f"missing/stale in the app (runner blocked? page format change?).")
        else:
            pr = wed.get("prices") or {}
            if not any(sane(v) for v in pr.values()):
                fail(src, f"Wednesday prices present but implausible: {pr}")
    # Rot backstop, any day: fresh probes rewrite `generated` every weekday run,
    # so >96h (covers weekend + one holiday Monday) means the fetch has been
    # failing repeatedly — the silent-block signature, caught before Wednesday.
    age_h = (now - gen).total_seconds() / 3600
    if age_h > 96:
        fail(src, f"viada_promos.json generated {age_h:.0f}h ago (>96h) — every recent "
                  f"fetch failed (stale-keep loop; see data/sources/viada_debug.json).")
    elif d.get("generated_stale_kept") and age_h > 24:
        warn(src, f"stale-keep fallback active and file already {age_h:.0f}h old — "
                  f"direct+proxy fetches are failing on the runner.")


def check_neste(now):
    src = "neste"
    try:
        d = load("data/sources/neste_promo.json")
        gen = parse_utc(d["generated"])
    except Exception as e:
        return fail(src, f"unreadable neste_promo.json: {type(e).__name__}: {e}")
    today = now.date()
    if today.weekday() == 2 and now.hour >= 12:
        # A seasonal Wednesday offer is not a standing promise. Only a
        # successful same-day check of the canonical, verified empty listing
        # can establish that no Wednesday announcement is published. A failed
        # refresh marks the carried file stale, without advancing generated.
        no_announcement = (
            d.get("status") == "no_announcement"
            and d.get("source_url") == "https://www.neste.lt/privatiems/klientu-naudos/specialus-pasiulymai"
            and gen.astimezone(VILNIUS).date() == today
            and not d.get("generated_stale_kept")
            and not d.get("valid_date") and d.get("cents") is None
        )
        if no_announcement:
            pass
        elif d.get("valid_date") != today.isoformat():
            fail(src, f"Wednesday after noon LT but Nuolaidadienis valid_date is "
                      f"'{d.get('valid_date')}' and no successful same-day empty-offers check — "
                      f"the announcement is stale/missing or the fetch failed.")
        else:
            c = d.get("cents")
            if not (isinstance(c, (int, float)) and 0 < c <= 30):
                fail(src, f"Nuolaidadienis cents implausible: {c!r}")
    age_h = (now - gen).total_seconds() / 3600
    if age_h > 96:
        fail(src, f"neste_promo.json generated {age_h:.0f}h ago (>96h) — fetch failing repeatedly.")


def _check_daily_pricefile(src, path, now, fuels=("petrol95", "diesel"), stated_lag_bd=0):
    """Shared rule for circlek / circlek_biz / orlen: `fetched` (ISO date,
    re-stamped on every successful run) must reach the newest business date by
    noon LT; petrol95+diesel must be plausible; and the page's OWN stated date
    must be current too - `fetched` alone only proves the scraper ran, not that
    the upstream moved (a frozen page would pass forever). stated_lag_bd:
    business days the upstream legitimately lags (Orlen posts prior-day)."""
    try:
        d = load(path)
        fetched = dt.date.fromisoformat(d["fetched"])
    except Exception as e:
        return fail(src, f"unreadable {path}: {type(e).__name__}: {e}")
    for f in fuels:
        if not sane((d.get("prices") or {}).get(f)):
            fail(src, f"prices.{f} missing/implausible: {(d.get('prices') or {}).get(f)!r}")
    need = required_date(now, cutoff_hour=12)
    if fetched < need:
        fail(src, f"fetched={fetched} but {need} data must exist by now - "
                  f"scraper failing silently (site change/block?).")
    stated = parse_stated_date(d.get("stated_date"), now.date())
    if stated is not None:
        allowed = need
        for _ in range(stated_lag_bd):
            allowed = prev_business_day(allowed)
        if stated < allowed:
            # A CHANGE-DRIVEN LABEL CANNOT PROVE FRESHNESS, so an old one only
            # warns. Circle K bumps its date exactly when prices move — measured
            # over two weeks of our own history, the label and the prices always
            # moved TOGETHER: 08-07 @1.689/1.949, 08-10 @1.819/2.089, 08-11
            # @1.749/2.009, 08-12 @1.729/1.989, then three days with BOTH
            # unchanged. "rugpjucio 7" likewise held across a whole weekend.
            #
            # So a stale label means "prices have not changed", which is normal
            # market behaviour, not a frozen site — and failing on it produced a
            # red run every time a chain simply held its price for two days.
            # There is no way to tell frozen-page from unchanged-prices out of
            # this label alone, so it must not be a hard gate.
            #
            # Proportionate because these files are NOT published prices:
            # circlek.json feeds compare.py's discrepancy report only, and
            # circlek_business.json is shown with its own stated date, so a
            # stale value is displayed honestly rather than passed off as today.
            # The real scraper-failure detector is the `fetched` rule above,
            # which is untouched and still fails hard.
            behind = 0
            probe = allowed
            while probe > stated and behind < STATED_DEAD_BD:
                probe = prev_business_day(probe)
                behind += 1
            if behind >= STATED_DEAD_BD:
                fail(src, f"upstream page has shown the same date {stated} for "
                          f"{STATED_DEAD_BD}+ business days - that is no longer a price "
                          f"that simply has not moved; the page looks genuinely dead.")
            else:
                warn(src, f"upstream page still shows its own date as {stated} "
                          f"({behind} business day(s) back). Circle K only bumps this when "
                          f"prices change, so this normally just means prices have held - "
                          f"it turns red at {STATED_DEAD_BD} business days.")


def check_oil(now):
    src = "oil"
    try:
        d = load("data/oil.json")
        updated = dt.date.fromisoformat(d["updated"])
    except Exception as e:
        return fail(src, f"unreadable data/oil.json: {type(e).__name__}: {e}")
    if d.get("level") not in {"strong_up", "rise", "stable", "fall", "strong_down"}:
        fail(src, f"level invalid: {d.get('level')!r}")
    if len(d.get("history") or []) < 6:
        fail(src, f"history has {len(d.get('history') or [])} entries (<6)")
    if not (isinstance(d.get("price"), (int, float)) and 20 < d["price"] < 300):
        fail(src, f"Brent price implausible: {d.get('price')!r}")
    need = required_date(now, cutoff_hour=12)
    if updated < need:
        fail(src, f"updated={updated} but {need} expected - oil fetch failing silently.")
    # Frozen-upstream guard: the newest HISTORY point is the market's own clock.
    # Trading calendar differs from LT holidays - allow 2 business days of lag.
    try:
        last_close = dt.date.fromisoformat(d["history"][-1]["date"])
        if last_close < prev_business_day(prev_business_day(need)):
            fail(src, f"newest Brent close is {last_close} - the price API is serving "
                      f"frozen data (our fetch runs, the market feed does not move).")
    except (KeyError, IndexError, ValueError, TypeError):
        pass


def check_electricity(now):
    src = "electricity"
    try:
        d = load("data/electricity.json")
        ts = parse_utc(d["updated"])
    except Exception as e:
        return fail(src, f"unreadable data/electricity.json: {type(e).__name__}: {e}")
    for f in ("current_ct_kwh", "current_eur_mwh", "week_avg_ct_kwh", "week_avg_eur_mwh"):
        v = d.get(f)
        if not (isinstance(v, (int, float)) and math.isfinite(v)):   # negative spot is valid
            fail(src, f"{f} missing/non-finite: {v!r}")
    # Business day past noon LT: demand a stamp from after 08:00 LT TODAY.
    # Timestamp (not date) compare — the ~01:00 LT night run must not satisfy
    # the noon check, or a since-morning breakage would hide behind it.
    if is_business_day(now.date()) and now.hour >= 12:
        morning = now.replace(hour=8, minute=0, second=0, microsecond=0)
        if ts.astimezone(VILNIUS) < morning:
            fail(src, f"updated={d['updated']} predates today 08:00 LT - "
                      f"every fetch since morning has failed.")
    # Frozen-upstream guard: Nord Pool day-ahead publishes EVERY day, so the
    # newest market point must be recent regardless of weekday. (Field appears
    # once the updated fetcher ships - tolerate its absence meanwhile.)
    lp = d.get("last_point_utc")
    if lp:
        try:
            # Judge the FEED by the FETCH's clock, not the gate's — the same bug
            # class as the portal coverage fix (snapshot time vs run time),
            # instance four. Measured Sunday 2026-08-16: last_point sat 5 MINUTES
            # after its own fetch (healthy), but 42h behind `now`, because the
            # crons are Mon-Fri and nothing had fetched since Friday — so the old
            # `now - lp` form claimed "the Elering feed is frozen even though our
            # fetch runs" on a weekend when the fetch deliberately does not run.
            # (The 08-14 sweep cleared this rule against history from the era
            # when the Cloudflare Sun..Thu cron bug still ran Sunday pipelines,
            # which kept weekend data fresh and masked exactly this.)
            # feed_lag = how far the newest market point trails the moment WE
            # last fetched: ~0 or negative when healthy (day-ahead points can
            # lead the fetch), large only when Elering serves frozen data to a
            # RUNNING fetch — the genuine 2026-08-09 incident (37h) still fires.
            # A fetch that stops running is the business-day `updated` rule's
            # job above, exactly like every other source in this file.
            feed_lag_h = (ts - parse_utc(lp)).total_seconds() / 3600
            if feed_lag_h > 30:
                fail(src, f"newest market point trails our own successful fetch by "
                          f"{feed_lag_h:.0f}h (>30h) - Elering is serving frozen data "
                          f"to a running fetch.")
        except ValueError:
            fail(src, f"last_point_utc unparseable: {lp!r}")


def ev_price_problems(d, now):
    """Same coverage rules before a price-only write and in the final gate."""
    chargers = d["chargers"]
    if len(chargers) < 1000:
        yield f"only {len(chargers)} chargers (<1000) — OCPI fetch partially collapsed."
    # Measure price coverage within the official directory. Standalone map
    # entries must never fill a hole in the OCPI import.
    official = [c for c in chargers if c.get("source") == "vialietuva-ocpi"]
    ocpi = len(official)

    def price_ok(value):
        return type(value) in (float, int) and math.isfinite(value) and value >= 0

    def has_price(site):
        if not price_ok(site.get("price")):
            return False
        extra = [c for c in site.get("connectors") or [] if c.get("price_source")]
        if not extra:
            return True
        for c in extra:
            try:
                if price_ok(c.get("price_kwh")) and parse_utc(c["valid_until"]) > now:
                    return True
            except (KeyError, ValueError, TypeError, AttributeError):
                continue
        return False

    priced = sum(has_price(c) for c in official)
    if ocpi != d.get("ocpi_count"):
        yield f"ocpi_count={d.get('ocpi_count')} but found {ocpi} official sites."
    if ocpi < 500:
        yield f"ocpi_count={ocpi} (<500) — live OCPI AND its fallback gone."
    elif priced < 0.5 * ocpi:
        yield f"only {priced} of {ocpi} official EV sites have energy prices (<50%)."
    elif not any(price_ok(row.get("price_kwh")) and not row.get("price_source")
                 for c in official for row in c.get("connectors") or []):
        yield "no comparable native OCPI connector tariffs — check operator IDs and price parsing."


def check_ev(now):
    src = "ev"
    try:
        d = load("data/sources/ev_chargers.json")
        gen = parse_utc(d["generated"])
        for issue in ev_price_problems(d, now):
            fail(src, issue)
    except Exception as e:
        return fail(src, f"unreadable ev_chargers.json: {type(e).__name__}: {e}")
    age_h = (now - gen).total_seconds() / 3600
    if age_h > 96:   # 2 runs/business day; 96h clears weekend + holiday Monday
        fail(src, f"ev_chargers.json generated {age_h:.0f}h ago (>96h) - directory refresh failing.")
    # Per-source health (present once the updated fetcher ships): carried-forward
    # data with a fresh run stamp must not hide a dead upstream indefinitely.
    for name, h in (d.get("source_health") or {}).items():
        ls = h.get("last_success_utc")
        if not ls:
            continue
        try:
            days = (now - parse_utc(ls)).total_seconds() / 86400
        except ValueError:
            continue
        if days > 21:
            fail(src, f"source '{name}' last fetched LIVE {days:.0f} days ago (>21).")
        elif days > 7:
            warn(src, f"source '{name}' has not answered live in {days:.0f} days.")


def check_chain(now):
    src = "chain"
    try:
        d = load("data/sources/chain_stations.json")
        gen = parse_utc(d["generated"])
    except Exception as e:
        return fail(src, f"unreadable chain_stations.json: {type(e).__name__}: {e}")
    if (d.get("count") or 0) < 100:
        fail(src, f"only {d.get('count')} chain stations (<100) - directory collapsed.")
    age_h = (now - gen).total_seconds() / 3600
    if age_h > 96:
        fail(src, f"chain_stations.json generated {age_h:.0f}h ago (>96h) - daily refresh failing.")
    # Other operators' successful downloads must not conceal a silent outage.
    # This file provides optional coordinates. Keep validated old points
    # through a brief failure and report which operator is affected.
    health = d.get("source_health", {})
    for name in ("Baltic Petroleum", "Viada", "Emsi", "Neste", "Circle K"):
        state = health.get(name, {})
        count = sum(s.get("network") == name for s in d.get("stations", []))
        if not count or state.get("count") != count:
            fail(src, f"{name}: directory missing or count mismatch ({count} rows).")
            continue
        mode = state.get("mode")
        if mode not in ("direct", "lea", "cached"):
            fail(src, f"{name}: no valid source mode.")
            continue
        if mode == "lea" or (mode == "cached" and state.get("lea_checked_utc")):
            # FSCC can refuse hosted runners. A live LEA listing can verify
            # coverage, but cannot renew the age of an operator's own pins.
            try:
                checked = parse_utc(state["lea_checked_utc"])
                submitted = parse_utc(state["lea_submitted_utc"])
                last = parse_utc(state["last_success_utc"]) if state.get("last_success_utc") else None
                age = (now - checked).total_seconds() / 3600
                counts = [state[k] for k in ("lea_exact", "lea_nearby_unconfirmed", "lea_added")]
                added = sum(s.get("network") == name and s.get("source") == "lea-portal"
                            for s in d["stations"])
                if (name not in ("Baltic Petroleum", "Viada")
                        or not all(type(n) is int and n >= 0 for n in counts)
                        or sum(counts) != state["lea_count"] or added != state["lea_added"]
                        or state["lea_count"] < max(80 if name == "Baltic Petroleum" else 120,
                                                    0.9 * (count - added))
                        or (last and last > now + dt.timedelta(minutes=6))
                        or (mode == "lea" and not dt.timedelta(0) <= gen - checked <= dt.timedelta(hours=1))
                        or not dt.timedelta(0) <= checked - submitted <= dt.timedelta(hours=96)
                        or not -0.1 <= age <= 96):
                    raise ValueError("coverage, counts or timestamps")
            except (KeyError, AttributeError, TypeError, ValueError) as exc:
                fail(src, f"{name}: invalid or stale LEA directory ({exc}).")
                continue
            if mode == "cached":
                warn(src, f"{name}: relying on cached LEA listings from {age:.0f}h ago.")
            elif not last or now - last > dt.timedelta(days=21):
                warn(src, f"{name}: current LEA coverage, direct coordinates over 21 days old or absent.")
            continue
        try:
            age = (now - parse_utc(state["last_success_utc"])).total_seconds() / 3600
        except (KeyError, AttributeError, TypeError, ValueError):
            fail(src, f"{name}: missing or invalid last operator observation.")
            continue
        if age < -0.1 or age > 21 * 24:
            fail(src, f"{name}: last operator observation {age:.0f}h ago, outside freshness limits.")
        elif state.get("mode") == "cached" or age > 96:
            warn(src, f"{name}: keeping {count} stations, last operator observation {age:.0f}h ago.")
    ls = d.get("last_success_utc")
    if ls:
        try:
            days = (now - parse_utc(ls)).total_seconds() / 86400
            if days > 21:
                fail(src, f"no chain answered a LIVE fetch in {days:.0f} days (>21) - "
                          f"all coordinates are carried-forward.")
            elif days > 7:
                warn(src, f"no live chain fetch in {days:.0f} days - running on carried-forward directories.")
        except ValueError:
            pass


def check_scheduler(now):
    """Is the PRIMARY scheduler still alive? Cloudflare cron delivery has died
    twice (2026-07-17, and again after 07-23T22:00 — unnoticed for a day because
    the traffic dead-man silently covered it). The Worker's /health reports the
    last cron fire; a stale one means we are running on the backup layer only.
    WARN, never fail: prices are still fresh, but the redundancy is degraded and
    that must be visible. Network errors are ignored (this gate is local-first).
    """
    src = "scheduler"
    try:
        import urllib.request
        # An identifying UA is required — Cloudflare 403s UA-less requests.
        req = urllib.request.Request(
            "https://kk-reports.fuelis.workers.dev/health",
            headers={"User-Agent": "fuelis-gate/1.0 (+https://fuelis.lt)"})
        with urllib.request.urlopen(req, timeout=20) as r:
            h = json.load(r)
    except Exception as e:
        return warn(src, f"could not read Worker /health ({type(e).__name__}) — "
                         f"scheduler liveness unknown this run.")
    last = h.get("last_cron_fire")
    if not last:
        return warn(src, "Worker /health reports no cron fire on record — Cloudflare cron "
                         "delivery may be dead; the traffic dead-man is carrying updates.")
    try:
        age_h = (dt.datetime.now(dt.timezone.utc) - parse_utc(last)).total_seconds() / 3600
    except ValueError:
        return warn(src, f"unparseable last_cron_fire: {last!r}")
    # last_cron_fire tracks the full Mon-Fri runs. LEA-only dispatches update
    # last_dispatch without probing Viada. Raw age is misleading (a normal weekend
    # gap is ~62h, while a MISSED FRIDAY is only ~34h and must not hide behind a
    # weekend allowance — that is exactly what happened 2026-07-24). Instead:
    # find the most recent business day whose cron window has already passed;
    # at least one fire must have landed on or after that day's first slot.
    day = now.date()
    if not (is_business_day(day) and now.hour >= 12):
        day = prev_business_day(day)
    window_start = dt.datetime.combine(day, dt.time(4, 0), tzinfo=dt.timezone.utc)
    if parse_utc(last) < window_start:
        warn(src, f"no Cloudflare cron fire since {last} — nothing fired during {day}, "
                  f"a business day ({age_h:.0f}h ago). The PRIMARY scheduler is dead again; "
                  f"updates are riding on the traffic dead-man. Fix: change the cron set in "
                  f"worker/wrangler.toml and redeploy to force re-registration (that revived "
                  f"it on 2026-07-17).")
    disp = h.get("last_dispatch") or {}
    if disp.get("status") not in (None, 200, 204):
        warn(src, f"last GitHub dispatch ({disp.get('source') or 'unknown'}) returned "
                  f"{disp.get('status')} {disp.get('error') or ''}. Check workflow inputs "
                  f"and dispatch permissions.")


def check_price_engine(now):
    """Report a failed or lagging channel even if the backup supplied prices."""
    src = "price_engine"
    try:
        d = load("data/stations.json").get("price_engine")
    except Exception:
        return
    if not d:
        return warn(src, "no engine metadata in stations.json — published by an "
                         "older fetch_prices? (expected after a rollback)")
    srcs = d.get("sources") or []
    # A healthy public map is enough. An unneeded workbook is not polled.
    dead = [x for x in srcs if not x.get("ok") and not x.get("retired")
            and not (x.get("source") == "portal" and "reports_applied" in d)]
    alive = [x for x in srcs if x.get("ok")]
    if len(alive) <= 1 and dead:
        warn(src, f"running on a single price channel — {', '.join(x['source'] for x in dead)} "
                  f"failing ({(dead[0].get('error') or '')[:110]}). Prices are fine, but the "
                  f"redundancy that protects them is gone.")
    dates = [x.get("date") for x in alive if x.get("date")]
    if len(dates) > 1 and min(dates) < max(dates):
        behind = [x["source"] for x in alive if x.get("date") == min(dates)]
        warn(src, f"channel(s) {', '.join(behind)} lagging on {min(dates)} while another "
                  f"already has {max(dates)} — the engine is correctly using the newer.")


def check_portal(now):
    """Check the official coordinates and coverage from the accepted public map."""
    src = "lea_portal"
    try:
        since = load("data/_price_source_debug.json").get("map_unavailable_since_utc")
        if since and now - parse_utc(since) > dt.timedelta(minutes=GRACE_MINUTES):
            fail(src, "LEA map unavailable for over 45 minutes. Intraday updates may be missing.")
    except (OSError, AttributeError, ValueError, TypeError):
        pass  # The independent snapshot age and station deadline checks still apply.
    if os.path.exists(LEA_OBSERVATION):
        try:
            if load(LEA_OBSERVATION)["processing_failed"]:
                fail(src, "failed to publish usable LEA data. See the price refresh step.")
        except (OSError, KeyError, TypeError, ValueError):
            fail(src, "unreadable LEA observation for this run.")
    try:
        d = load("data/sources/lea_portal.json")
        gen = parse_utc(d["generated"])
    except FileNotFoundError:
        return warn(src, "no map snapshot yet, using cached geocoding")
    except Exception as e:
        return fail(src, f"unreadable lea_portal.json: {type(e).__name__}: {e}")
    if (d.get("with_coords") or 0) < 300:
        fail(src, f"only {d.get('with_coords')} stations with official coords (<300) — "
                  f"portal feed degraded; our pins fall back to geocoding.")
    age_h = (now - gen).total_seconds() / 3600
    if age_h > 96:
        fail(src, f"lea_portal.json generated {age_h:.0f}h ago (>96h) — the portal fetch "
                  f"has been failing or behind the published prices.")
    share = 100 * (d.get("priced") or 0) / max(1, d.get("count") or 1)
    # Since 2026-07-28 fetch_prices depends on this coverage. Sustained collapse
    # means we are quietly running on the fallback (or on nothing) — say so.
    #
    # BUT the portal's prices are TRANSIENT, not a standing table: they drain and
    # refill around LEA's publication. Measured 69 priced stations Mon 2026-08-10
    # at 10:05 LT (9%) with every priced row still stamped Sunday, versus 729
    # (94%) on a weekday afternoon, and 70 on a Sunday. Low coverage BEFORE the
    # day's submissions land is the normal resting state, not a degraded feed.
    #
    # Enforcing 50% unconditionally therefore fired on a schedule rather than on
    # a fault: it reds every run before ~publication and all weekend, which is
    # exactly the alarm-fatigue this gate is supposed to avoid. Same shape as the
    # weekend false alarm already fixed in verify_freshness.py, and it follows
    # the cutoff convention used by check_oil/check_electricity above.
    if share < 50:
        msg = (f"portal price coverage {share:.0f}% (<50%). "
               "Individual quotes alone cannot establish a full national publication.")
        # Judge by WHEN THE SNAPSHOT WAS TAKEN, not when this gate happens to run.
        lt = gen.astimezone(VILNIUS)
        if is_business_day(lt.date()) and lt.hour >= 13:
            # Sampled past 13:00 LT on a business day — three hours after LEA's
            # ~10:00 publication, so a low reading then is genuinely degraded.
            fail(src, msg + f" Snapshot taken {lt:%H:%M} LT on a business day, well "
                            f"after LEA publishes — not the pre-publication dip.")
        else:
            warn(src, msg + f" Snapshot taken {lt:%H:%M} LT, outside the business-day deadline.")


def history_gaps(history):
    """Missing business days inside the retained trend, never a not-yet-due day."""
    dates = [dt.date.fromisoformat(h["date"]) for h in history]
    if sorted(set(dates)) != dates:
        raise ValueError("Duplicate or unordered price history")
    missing = []
    for left, right in zip(dates, dates[1:]):
        day = prev_business_day(right)
        while day > left:
            missing.append(day)
            day = prev_business_day(day)
    return sorted(missing)


def check_history(now):
    src = "history"
    try:
        h = load("data/price_history.json")["history"]
        s_updated = load("data/stations.json")["updated"]
    except Exception as e:
        return fail(src, f"unreadable price_history/stations json: {type(e).__name__}: {e}")
    if not isinstance(h, list) or not h:
        return fail(src, "history array missing/empty")
    try:
        last = h[-1]["date"]
        last_d = dt.date.fromisoformat(last)
        if last_d > now.date():
            return fail(src, "future date in price history")
        missing = history_gaps(h)
    except (KeyError, ValueError, TypeError):
        return fail(src, "invalid, unordered or duplicate dates in price history")
    if missing:
        warn(src, f"{len(missing)} missing business day(s) in price history, first {missing[0]}. "
                  "The full refresh checks the LEA workbook for complete missing days.")
    if last != s_updated:
        fail(src, f"history last entry {last} != published stations date {s_updated} — "
                  f"today's snapshot was never appended (trend chart silently frozen).")
    # BUSINESS days, not calendar days. This was the only rule in the file that
    # measured staleness on the wall calendar, and the Lithuanian holiday
    # calendar can produce SIX calendar days between consecutive business days
    # (whenever Dec 24/25/26 land Mon-Wed or Wed-Fri astride a weekend:
    # 2029-12-27, 2031-12-29, 2035-12-27, ... — measured max gap over 2026-2100
    # is 6, so a threshold of 5 was BELOW what a perfectly healthy pipeline can
    # legitimately reach). At those moments check_stations — holiday-aware via
    # required_date() — was green on the very same fact, and this rule reddened
    # ~7-9 runs every Christmas-bridge morning until LEA published (~11:00).
    # Verified in both directions: 2029-12-27 healthy -> gap=1 (green); a real
    # 3-business-day stall -> gap=4 (RED). The business-day form is also
    # STRICTLY more sensitive on real stalls that the calendar form missed
    # (Fri run, last publish Mon: 3 business days behind, calendar gap only 4).
    # check_stations stays the primary detector (red at 13:00 on the FIRST
    # missed publication); this is the redundant backstop behind it.
    gap, probe = 0, now.date()
    while probe > last_d and gap < 30:
        probe = prev_business_day(probe)
        gap += 1
    if gap > 3:
        fail(src, f"history last entry {last} is {gap} business days behind — pipeline stalled.")


# -------------------------------------------------------------------- main --

def check_saurida(now):
    """Our ONLY non-LEA price source — a genuine second opinion.

    Surveyed the six biggest chains 2026-08-11: Viada, Baltic Petroleum, Neste,
    Emsi and Orlen retail all decline to publish pump prices publicly (per-user
    app pricing, or stated policy). Saurida is the sole exception and publishes
    a per-station table, so it is the one place we can ask "does LEA still match
    what the operator itself says?".

    It earned its place immediately: on 2026-08-11 LEA had Saurida frozen at
    petrol95 1.650 / diesel 1.850 since 08-06 — six days — while Saurida's own
    page said 1.690 / 1.900 and other chains moved repeatedly.

    WARNS, never fails. A divergence means LEA lags for one 34-station chain;
    that is worth knowing, not worth reddening a run. Aggregator sites are
    deliberately not used as a cross-check — degalukaina.lt and friends take
    their data FROM LEA, so they would launder LEA back in as a fake second
    opinion and make the pipeline look redundant while it is not."""
    src = "saurida"
    try:
        d = load("data/sources/saurida.json")
        fetched = parse_utc(d["fetched"])
    except FileNotFoundError:
        return warn(src, "saurida.json not present yet — the cross-check has not run.")
    except Exception as e:
        return fail(src, f"unreadable saurida.json: {type(e).__name__}: {e}")

    age_h = (now - fetched).total_seconds() / 3600
    if age_h > 72:
        return warn(src, f"cross-check is {age_h:.0f}h old (>72h) — the Saurida fetch "
                         f"is failing, so we have lost our only non-LEA price opinion.")
    try:
        lea = load("data/stations.json").get("stations") or []
    except Exception:
        return
    ours = [s for s in lea if s.get("network") == "UAB Saurida"]
    if not ours:
        return
    for fuel in ("petrol95", "diesel"):
        theirs = (d.get("summary") or {}).get(fuel) or {}
        vals = sorted(s[fuel] for s in ours if isinstance(s.get(fuel), (int, float)))
        if not vals or "min" not in theirs:
            continue
        gap = round(theirs["min"] - vals[0], 3)
        # 0.02 EUR/l: comfortably above rounding (LEA carries Saurida at 2
        # decimals, the chain page at 2) and below any real intraday move.
        if abs(gap) > 0.02:
            warn(src, f"{fuel} minimum in Saurida snapshot ({d['fetched']}) is "
                      f"{theirs['min']:.3f}, published minimum across {len(vals)} stations "
                      f"is {vals[0]:.3f} ({gap:+.3f}). Check timestamps before replacing prices.")


def run_all_checks(now):
    """THE canonical rule set. Both the evaluate pass and any direct run go
    through here — a second copy of this list once drifted (Circle K's
    stated_lag_bd relaxation was applied to one copy only, 2026-07-22), which
    recorded a failure fingerprint for a condition the gate considered healthy
    and could burn an episode's only alarm. Never duplicate this list."""
    check_stations(now)
    check_portal(now)
    check_price_engine(now)
    check_history(now)
    if os.environ.get("LEA_ONLY") == "true":
        return
    check_viada(now)
    check_neste(now)
    # stated_lag_bd=1: Circle K bumps its page's own date only when prices
    # change (measured 2026-07-22: "Liepos 21" still shown at 12:14 the next
    # day, prices simply unchanged) — a one-business-day label lag is normal
    # operation, not a freeze. Day TWO of a frozen label still alarms.
    _check_daily_pricefile("circlek", "data/sources/circlek.json", now, stated_lag_bd=1)
    _check_daily_pricefile("circlek_biz", "data/sources/circlek_business.json", now, stated_lag_bd=1)
    _check_daily_pricefile("orlen", "data/sources/orlen_wholesale.json", now, stated_lag_bd=1)
    check_oil(now)
    check_electricity(now)
    check_ev(now)
    check_chain(now)
    check_saurida(now)
    check_scheduler(now)


def main():
    now = now_vilnius()
    print(f"[verify_sources] {now:%Y-%m-%d %H:%M} Vilnius "
          f"({'business day' if is_business_day(now.date()) else 'weekend/holiday'})")

    run_all_checks(now)

    for w in WARNINGS:
        print(f"::warning::{w}")
    if FAILURES:
        fresh, repeats = classify(FAILURES, now, daily_state(now))
        for f in fresh:
            print(f"::error::{f}")
        for f in repeats:
            print(f"::warning::[repeat — already alerted this business day] {f}")
        if fresh:
            print(f"[verify_sources] {len(fresh)} NEW stale/corrupt finding(s) — failing the run "
                  f"so this cannot pass as success. ({len(repeats)} known repeat(s).)")
            return 1
        print(f"[verify_sources] {len(repeats)} known stale finding(s), all already alarmed this "
              f"business day — run stays green to avoid alarm spam; a NEW business day or problem "
              f"re-alarms. Truth remains visible above, in /health, and in the app's date line.")
        return 0
    print(f"[verify_sources] all 12 sources fresh & sane"
          + (f" ({len(WARNINGS)} warning(s))" if WARNINGS else "") + ".")
    return 0


# Both price workflows publish this daily history with their data. The verdict
# stays outside data/ and belongs only to the current run.
ALARM_STATE = os.path.join("data", "_alarm_state.json")
GATE_VERDICT = "_gate_verdict.json"
LEA_OBSERVATION = os.path.join(os.environ.get("RUNNER_TEMP", "."), "_lea_observation.json")
GAP_MARKER = os.path.join("data", "_lea_gap.json")
GRACE_MINUTES = 45


def overdue_lea_date(now):
    """The refresh records a confirmed gap against this run's observed publication."""
    try:
        g = load(GAP_MARKER)
        if now - parse_utc(g["first_seen_utc"]) > dt.timedelta(minutes=GRACE_MINUTES):
            return dt.date.fromisoformat(g["lea"])
    except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _fingerprint(msg):
    # Keep the source and rule. Times, prices and counts change between checks.
    msg = re.sub(r" (missing/implausible|missing/non-finite|invalid|implausible|unparseable): .*",
                 r" \1", msg)
    msg = re.sub(r"^(.+?\] unreadable(?:/malformed)? [^:]+): .*", r"\1", msg)
    return re.sub(r"\d+", "N", msg)[:140]


def daily_state(now, entries=None):
    """Keep earlier alerts through recovery, weekends and Lithuanian holidays."""
    if entries is None:
        try:
            entries = load(ALARM_STATE)
        except (FileNotFoundError, json.JSONDecodeError):
            return {}
    if not isinstance(entries, dict):
        return {}
    day = required_date(now.astimezone(VILNIUS), 0)
    seen = {}
    for key, stamp in entries.items():
        try:
            first = dt.datetime.fromisoformat(stamp)
            if first.tzinfo is None:
                continue
            if required_date(first.astimezone(VILNIUS), 0) == day:
                # The old suffix described LEA's deadline, even for other sources.
                key = re.sub(r"\|\d{4}-\d\d-\d\d(?:\|behind\d+)?$", "", key)
                seen.setdefault(_fingerprint(key), stamp)
        except (TypeError, ValueError, OverflowError):
            continue
    return seen


def classify(failures, now, seen):
    fresh, repeats = [], []
    for msg in failures:
        key = _fingerprint(msg)
        if key in seen:
            repeats.append(msg)
        else:
            fresh.append(msg)
            seen[key] = now.isoformat()
    return fresh, repeats


def record_verdict(now, failures, warnings, seen):
    fresh, repeats = classify(failures, now, seen)
    verdict = {
        "rc": 1 if fresh else 0,
        "errors": fresh,
        "warnings": warnings + [f"[repeat — already alerted this business day] {f}" for f in repeats],
        "checked_utc": now.astimezone(dt.timezone.utc).isoformat(),
    }
    with open(GATE_VERDICT, "w", encoding="utf-8") as out:
        json.dump(verdict, out, indent=1)
    with open(ALARM_STATE, "w", encoding="utf-8") as out:
        json.dump(seen, out, indent=1, sort_keys=True)
    print(f"[verify_sources] evaluated: {len(fresh)} new finding(s), {len(repeats)} known repeat(s), "
          f"{len(warnings)} warning(s); {len(seen)} alert(s) this business day.")
    return 0


def evaluate(now):
    run_all_checks(now)
    return record_verdict(now, FAILURES, WARNINGS, daily_state(now))


def reconcile():
    """A competing run may have claimed alerts while this one was fetching data."""
    if not os.path.exists(GATE_VERDICT):
        return 0  # replay will check live
    verdict = load(GATE_VERDICT)
    # A queued retry can cross midnight. Never replace the new business
    # day's alerts with yesterday's state.
    now = now_vilnius()
    checked = parse_utc(verdict["checked_utc"]).astimezone(VILNIUS)
    try:
        upstream = json.loads(subprocess.check_output(
            ["git", "show", "origin/main:data/_alarm_state.json"]))
    except json.JSONDecodeError:
        upstream = {}
    seen = daily_state(now, upstream)
    if required_date(now, 0) != required_date(checked, 0):
        # Keep the original verdict for yesterday, only publish today's history.
        with open(ALARM_STATE, "w", encoding="utf-8") as out:
            json.dump(seen, out, indent=1, sort_keys=True)
        return 0
    return record_verdict(checked, verdict["errors"], verdict["warnings"], seen)


def replay():
    """FINAL gate step: replay the pre-commit decision and exit with it.
    If the verdict file is missing (the evaluate step never ran), fall back to a
    LIVE run that alarms on ANY failure — erring toward noise, never silence."""
    try:
        v = load(GATE_VERDICT)
    except (FileNotFoundError, json.JSONDecodeError):
        print("::warning::gate verdict missing — the evaluate step did not run; "
              "checking live and alarming on ANY failure (damping deliberately bypassed).")
        now = now_vilnius()
        run_all_checks(now)
        for w in WARNINGS:
            print(f"::warning::{w}")
        for f in FAILURES:
            print(f"::error::{f}")
        return 1 if FAILURES else 0
    for w in v.get("warnings") or []:
        print(f"::warning::{w}")
    for f in v.get("errors") or []:
        print(f"::error::{f}")
    if v.get("rc"):
        print(f"[verify_sources] {len(v.get('errors') or [])} NEW stale/corrupt finding(s) — "
              f"failing the run so this cannot pass as success.")
        return 1
    print("[verify_sources] no NEW findings; any known repeats are listed above as warnings. "
          "Truth stays visible in the annotations, /health, and the app's date line.")
    return 0


if __name__ == "__main__":
    if "--reconcile" in sys.argv:
        sys.exit(reconcile())
    if "--evaluate" in sys.argv or "--record-state" in sys.argv:   # old flag kept working
        sys.exit(evaluate(now_vilnius()))
    if "--replay" in sys.argv:
        sys.exit(replay())
    sys.exit(main())
