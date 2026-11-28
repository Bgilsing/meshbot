"""User profiles: what a sender asked the bot to remember about them (location, units, a line about themselves).

Saved and viewed only by direct message (the my_profile tool), because channel sender names can be spoofed and a
profile shown on a channel would be broadcast. Where profiles are switched on, the bot reads the sender's profile
to personalize answers (e.g. weather for their location) without reciting it.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from .config import atomic_write

UNITS = ("imperial", "metric")
LIMITS = {"name": 40, "location": 60, "units": 10, "about": 120}
FIELDS = ("location", "units", "about")


def key(name: str) -> str:
    return clean(name).lower()


def clean(s, limit: int = 200) -> str:
    """No control characters, single spaces, trimmed and cut to `limit`."""
    s = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(s or ""))
    return re.sub(r"\s+", " ", s).strip()[:limit].strip()


class ProfileStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save(self, items: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(items, indent=1, ensure_ascii=False))

    def get(self, name: str) -> dict | None:
        return self.load().get(key(name)) if key(name) else None

    def set(self, name: str, **fields) -> dict:
        """Change only the given fields; an empty string clears one. Raises ValueError on bad units or no name."""
        k = key(name)
        if not k:
            raise ValueError("a profile needs a sender name")
        unknown = set(fields) - set(FIELDS)
        if unknown:
            raise ValueError(f"unknown profile field(s): {', '.join(sorted(unknown))}")
        vals = {f: clean(v, LIMITS[f]) for f, v in fields.items() if v is not None}
        if vals.get("units"):
            vals["units"] = vals["units"].lower()
            if vals["units"] not in UNITS:
                raise ValueError("units must be imperial or metric")
        with self._lock:
            items = self.load()
            p = items.get(k) or {}
            p["name"] = clean(name, LIMITS["name"])
            for f, v in vals.items():
                if v:
                    p[f] = v
                else:
                    p.pop(f, None)
            p["updated"] = time.time()
            items[k] = p
            self._save(items)
            return p

    def clear(self, name: str) -> bool:
        with self._lock:
            items = self.load()
            if items.pop(key(name), None) is None:
                return False
            self._save(items)
            return True

    def all(self) -> list[dict]:
        return sorted(self.load().values(), key=lambda p: -float(p.get("updated") or 0))

    def count(self) -> int:
        return len(self.load())


def describe(p: dict | None) -> str:
    """'location Springfield, IL; prefers metric units; ham since 2010' (empty fields left out)."""
    p = p or {}
    bits = [f"location {p['location']}" if p.get("location") else "",
            f"prefers {p['units']} units" if p.get("units") else "", p.get("about") or ""]
    return "; ".join(b for b in bits if b)
