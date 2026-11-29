"""Places and distances shared by the location-based tools (hamtools, repeater alerts).

locate() turns a ZIP or place name into coordinates using the same geocoder as the weather tool, cached for a day.
"""
from __future__ import annotations

import math
import time

CACHE_S = 86400
_cache: dict[str, tuple[float, dict]] = {}


async def place_info(client, place: str) -> dict:
    """{'lat', 'lon', 'label', 'admin1', 'country_code'} for a ZIP, 'City, ST' or place name (cached a day).
    Raises ToolError when it can't be found."""
    from . import tools as T  # here, not at the top: tools -> hamtools -> resources -> geo would be circular
    key = " ".join(str(place or "").lower().split())
    if not key:
        raise T.ToolError("no location given")
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_S:
        return hit[1]
    g = await T.geocode(client, place)
    label = ", ".join(x for x in (g.get("name"), g.get("admin1")) if x)
    out = {"lat": float(g["latitude"]), "lon": float(g["longitude"]), "label": label or place,
           "admin1": str(g.get("admin1") or ""), "country_code": str(g.get("country_code") or "").upper()}
    _cache[key] = (time.time(), out)
    return out


async def locate(client, place: str) -> tuple[float, float, str]:
    """(lat, lon, label) for a ZIP, 'City, ST' or place name. Raises ToolError when it can't be found."""
    p = await place_info(client, place)
    return p["lat"], p["lon"], p["label"]


def distance_mi(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance in miles between two (lat, lon) points."""
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 3958.8 * math.asin(math.sqrt(h))
