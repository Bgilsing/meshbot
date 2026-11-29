"""Local ham and emergency resources (ARES, SkyWarn, nets, clubs...) kept by the operator, plus the bundled list of
NOAA Weather Radio transmitters. Both are answered by `hamtools resources` for anyone asking near an entry's area.

Entries are added in the web UI (Resources tab); the web handler geocodes each entry's place to lat/lon.
"""
from __future__ import annotations

import csv
import json
import threading
import time
from pathlib import Path

from .config import atomic_write
from .geo import distance_mi
from .profiles import clean

KINDS = ("ares", "skywarn", "net", "club", "emcomm", "other")
LIMITS = {"name": 60, "place": 60, "text": 200}
MAX_RADIUS_MI = 500.0
NWR_CSV = Path(__file__).parent / "data" / "nwr.csv"
STORE: ResourceList | None = None  # the bot's list, set at startup; hamtools resources reads it


class ResourceList:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, list) else []
        except (FileNotFoundError, json.JSONDecodeError):
            return []

    def _save(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(items, indent=1, ensure_ascii=False))

    @staticmethod
    def _check(fields: dict) -> dict:
        """Cleaned fields; raises ValueError on a bad kind, radius or position, or an empty name/text."""
        out = {}
        for f, lim in LIMITS.items():
            if f in fields:
                out[f] = clean(fields[f], lim)
                if f in ("name", "text") and not out[f]:
                    raise ValueError(f"a resource needs a {f}")
        if "kind" in fields:
            out["kind"] = str(fields["kind"] or "").strip().lower()
            if out["kind"] not in KINDS:
                raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        if "radius_mi" in fields:
            try:
                out["radius_mi"] = float(fields["radius_mi"])
            except (TypeError, ValueError):
                raise ValueError("radius_mi must be a number")
            if not 0 < out["radius_mi"] <= MAX_RADIUS_MI:
                raise ValueError(f"radius_mi must be between 0 and {MAX_RADIUS_MI:g}")
        for f, lim in (("lat", 90), ("lon", 180)):
            if f in fields:
                try:
                    out[f] = round(float(fields[f]), 5)
                except (TypeError, ValueError):
                    raise ValueError(f"{f} must be a number")
                if abs(out[f]) > lim:
                    raise ValueError(f"{f} is out of range")
        return out

    def add(self, kind: str, name: str, place: str, lat: float, lon: float, radius_mi: float, text: str) -> dict:
        it = self._check({"kind": kind, "name": name, "place": place, "lat": lat, "lon": lon,
                          "radius_mi": radius_mi, "text": text})
        with self._lock:
            items = self.load()
            it = {"id": max((i["id"] for i in items), default=0) + 1, **it, "updated": time.time()}
            items.append(it)
            self._save(items)
            return it

    def update(self, rid: int, changes: dict) -> dict:
        """Change the given fields. Raises KeyError for an unknown id, ValueError for bad values."""
        vals = self._check({k: v for k, v in (changes or {}).items() if k in (*LIMITS, "kind", "radius_mi",
                                                                             "lat", "lon")})
        with self._lock:
            items = self.load()
            it = next((i for i in items if i["id"] == rid), None)
            if it is None:
                raise KeyError(f"no resource #{rid}")
            it.update(vals, updated=time.time())
            self._save(items)
            return it

    def delete(self, rid: int) -> None:
        with self._lock:
            items = self.load()
            keep = [i for i in items if i["id"] != rid]
            if len(keep) == len(items):
                raise KeyError(f"no resource #{rid}")
            self._save(keep)

    def all(self) -> list[dict]:
        return sorted(self.load(), key=lambda i: (KINDS.index(i["kind"]) if i.get("kind") in KINDS else 99,
                                                  str(i.get("name", "")).lower()))

    def count(self) -> int:
        return len(self.load())

    def near(self, lat: float, lon: float) -> list[dict]:
        """Entries whose area (radius_mi around their place) contains the point, closest first, with 'distance_mi'."""
        out = []
        for i in self.all():
            try:
                d = distance_mi((lat, lon), (float(i["lat"]), float(i["lon"])))
            except (KeyError, TypeError, ValueError):
                continue
            if d <= float(i.get("radius_mi") or 0):
                out.append({**i, "distance_mi": round(d, 1)})
        return sorted(out, key=lambda i: i["distance_mi"])


# ---------- NOAA Weather Radio (bundled, refreshed by scripts/update_nwr.py) ----------
_nwr: dict[str, list[dict]] = {}


def load_nwr(path: Path | None = None) -> list[dict]:
    """The transmitters in nwr.csv (cached per path); lat/lon/freq as floats."""
    path = path or NWR_CSV
    if str(path) not in _nwr:
        rows = []
        try:
            with open(path, newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        rows.append({**r, "freq_mhz": float(r["freq_mhz"]), "lat": float(r["lat"]),
                                     "lon": float(r["lon"])})
                    except (KeyError, TypeError, ValueError):
                        continue
        except FileNotFoundError:
            pass
        _nwr[str(path)] = rows
    return _nwr[str(path)]


def nwr_near(lat: float, lon: float, n: int = 3, path: Path | None = None) -> list[dict]:
    """The n nearest in-service transmitters, closest first, each with 'distance_mi'."""
    live = [r for r in load_nwr(path) if r.get("status", "") != "out of service"]
    out = sorted(({**r, "distance_mi": round(distance_mi((lat, lon), (r["lat"], r["lon"])), 1)} for r in live),
                 key=lambda r: r["distance_mi"])
    return out[:n]
