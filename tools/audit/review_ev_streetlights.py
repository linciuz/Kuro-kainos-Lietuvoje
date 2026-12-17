"""Prepare streetlight access notes for review from a saved public Inbalance LT map.

Run from the project root. Provide JSON containing the map's data array and the
UTC observation time (checked_utc). Review the output diff before replacing
data/ev_streetlights.json. This is a directory check, never a status import.
"""
import argparse
from collections import Counter
import json
from pathlib import Path


def reviewed_sites(rows, chargers):
    def public_key(row):
        loc = row["location"]
        coords = loc["coordinates"]
        return (row["name"] + " | Inbalance grid", loc["street"],
                coords["latitude"], coords["longitude"])

    def national_key(c):
        return c["name"], c["address"], c["lat"], c["lon"]

    records = [c for c in chargers if c.get("ocpi_id") and c["source"] == "vialietuva-ocpi"
               and c["operator"] == "In Balance grid, UAB"]
    names = Counter(public_key(r) for r in rows)
    ids = Counter(r["id"] for r in rows)
    unique = Counter(national_key(c) for c in records)
    locations = Counter(c["ocpi_id"] for c in records)
    notices = {public_key(r) for r in rows
               if names[public_key(r)] == ids[r["id"]] == 1
               and r["publicity"] == 1 and r["totalPoints"] == 1
               and r["location"]["country"] == "LT" and r["location"]["city"] == "Vilnius"
               and "ši įkrovimo stotelė veikia tik tamsiuoju paros metu, kai įjungtas gatvės apšvietimas."
               in " ".join((r.get("additionalInfo") or "").casefold().split())}
    return {c["ocpi_id"]: [*national_key(c), c["power_kw"]]
            for c in records if unique[national_key(c)] == locations[c["ocpi_id"]] == 1
            and c["sockets"] == 1 and c["city"] in ("", "Vilnius")
            and national_key(c) in notices}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    snapshot = json.loads(args.snapshot.read_bytes())
    published = json.loads(Path("data/sources/ev_chargers.json").read_bytes())
    sites = reviewed_sites(snapshot["data"], published["chargers"])
    if not sites:
        raise ValueError("No matching notices. Check the operator map before updating.")
    meta = {"source": "https://www.inbalancegrid.com/map/", "checked_utc": snapshot["checked_utc"],
            "rule": "Charging only when streetlights are on. No inference about current status.",
            "format": "OCPI location ID to [name, address, latitude, longitude, kW]"}
    entries = [f"    {json.dumps(k)}: {json.dumps(sites[k], ensure_ascii=False)}"
               for k in sorted(sites, key=int)]
    result = json.dumps(meta, indent=2)[:-2] + ',\n  "sites": {\n' + ",\n".join(entries) + "\n  }\n}\n"
    with args.output.open("x", encoding="utf-8") as file:
        file.write(result)
    print(f"Review {len(sites)} matches before publishing.")
