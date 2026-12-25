#!/usr/bin/env python3
"""
Append today's national fuel-price summary to data/price_history.json so the app
can show a price trend (each pipeline run overwrites stations.json, so without
this there is no history). One entry per day, idempotent (replaces same-day),
keeps ~1 year. Run after fetch_prices.py.
"""

import json
import os
from pathlib import Path

STATIONS = os.path.join("data", "stations.json")
HIST = os.path.join("data", "price_history.json")


def read_history():
    try:
        with open(HIST, encoding="utf-8") as source:
            history = json.load(source)["history"]
    except FileNotFoundError:
        return []
    if not isinstance(history, list):
        raise ValueError("Invalid price history. Refusing to replace it.")
    return history


def write_history(history):
    history.sort(key=lambda h: h["date"])
    path = Path(HIST)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"history": history[-400:]}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def main():
    with open(STATIONS, encoding="utf-8") as source:
        data = json.load(source)
    date = data.get("updated")
    # Later individual reports must not rewrite a prior day's national history.
    summ = data.get("publication_summary") or data.get("summary") or {}
    if not date or not summ:
        print("[warn] no summary/date in stations.json — skipping history")
        return

    entry = {"date": date}
    for f in ("petrol95", "diesel", "lpg"):
        s = summ.get(f)
        if s:
            entry[f] = {"min": s.get("min"), "avg": s.get("avg"), "max": s.get("max")}

    previous = read_history()
    if previous and previous[-1]["date"] > date:
        raise ValueError("Refusing to append a stale price snapshot")
    hist = [h for h in previous if h["date"] != date]
    hist.append(entry)
    write_history(hist)
    print(f"[ok] price history: {min(len(hist), 400)} day(s), latest {date}")


if __name__ == "__main__":
    main()
