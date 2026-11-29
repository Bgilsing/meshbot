"""Refresh app/data/nwr.csv, the bundled list of NOAA Weather Radio transmitters used by `hamtools resources`.

Source: the NWS NOAA Weather Radio County Coverage Listing (CCL), the data behind the station listings at
https://www.weather.gov/nwr/station_listing. NWS publishes it as one JSON array in a small JS file:
    https://www.weather.gov/source/nwr/JS/ccl-data.js   ("var cclData = [...];")

Run from the repo root (stdlib only): python3 scripts/update_nwr.py
Writes columns call,freq_mhz,site,state,lat,lon,status (status lowercased: normal, degraded, out of service).
"""
from __future__ import annotations

import csv
import json
import sys
import urllib.request
from pathlib import Path

URL = "https://www.weather.gov/source/nwr/JS/ccl-data.js"
OUT = Path(__file__).resolve().parent.parent / "app" / "data" / "nwr.csv"
COLS = ("call", "freq_mhz", "site", "state", "lat", "lon", "status")


def parse(js: str) -> list[dict]:
    """The transmitters in ccl-data.js, one row each, skipping entries without a call sign, frequency or position."""
    data = json.loads(js[js.index("["):js.rindex("]") + 1])
    rows = {}
    for t in data:
        call = str(t.get("callsign") or "").strip().upper()
        try:
            freq, lat, lon = float(t["freq"]), float(t["lat"]), float(t["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not call or not 162.3 < freq < 162.6 or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        site = " ".join(str(t.get("sitename") or t.get("siteloc") or "").split())
        rows[call] = {"call": call, "freq_mhz": f"{freq:.3f}", "site": site,
                      "state": str(t.get("sitestate") or "").strip().upper(), "lat": f"{lat:.5f}",
                      "lon": f"{lon:.5f}", "status": " ".join(str(t.get("status") or "").lower().split())}
    return sorted(rows.values(), key=lambda r: (r["state"], r["call"]))


def main() -> int:
    req = urllib.request.Request(URL, headers={"User-Agent": "meshbot-nwr-update"})
    with urllib.request.urlopen(req, timeout=60) as r:
        rows = parse(r.read().decode("utf-8", "replace"))
    if len(rows) < 500:
        print(f"only {len(rows)} transmitters parsed, not overwriting {OUT}", file=sys.stderr)
        return 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} transmitters to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
