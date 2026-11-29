"""hamtools: one tool for ham radio questions, split into topics ('hf' now; repeaters, resources... later).

Adding a topic: write `async def my_topic(client, location: str, ctx: dict) -> tuple[str, dict]`, then add it to
TOPICS, TOPIC_DESC (what the model is told) and TOPIC_HELP (what users are told). The tool's enum, description and
help blurb are generated from those, and registered into tools.DEFS / tools.HELP at import.
"""
from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET
from datetime import datetime

from . import geo
from . import resources as R
from . import tools as T

log = logging.getLogger("meshbot.hamtools")

# ---------- hf: HamQSL solar data + NOAA SWPC planetary K ----------
HAMQSL_URL = "https://www.hamqsl.com/solarxml.php"
SWPC_K_URL = "https://services.swpc.noaa.gov/json/planetary_k_index_1m.json"  # estimated Kp, one entry per minute
HF_CACHE_S = 1800
HF_PARTIAL_CACHE_S = 300  # one source down: try again sooner
DAY_HOURS = range(6, 18)  # local hours that count as "day" for HamQSL's day/night ratings
_hf_cache: dict[str, tuple[float, dict]] = {}

GEOMAG = {"VR QUIET": "very quiet", "QUIET": "quiet", "UNSETTLD": "unsettled", "ACTIVE": "active",
          "MIN STORM": "minor storm", "MAJ STORM": "major storm", "SEV STORM": "severe storm"}


def k_words(k: float) -> str:
    """NOAA's plain-language scale for a K index."""
    k = round(k)
    return ("quiet" if k <= 2 else "unsettled" if k == 3 else "active" if k == 4 else "minor storm" if k == 5
            else "moderate storm" if k == 6 else "strong storm" if k == 7 else "severe storm" if k == 8
            else "extreme storm")


def _num(s: str | None) -> float | None:
    try:
        return float(str(s).strip())
    except (TypeError, ValueError):
        return None


def parse_hamqsl(xml: str) -> dict:
    """The fields we use from HamQSL's solarxml.php; bands is {'day'|'night': {'80m-40m': 'Good', ...}}."""
    try:
        root = ET.fromstring(xml.strip())
    except ET.ParseError as e:
        raise T.ToolError(f"HamQSL sent unreadable data ({e})")
    sd = root.find("solardata")
    if sd is None:
        raise T.ToolError("HamQSL sent no solar data")

    def txt(tag: str) -> str:
        return (sd.findtext(tag) or "").strip()
    bands: dict[str, dict[str, str]] = {"day": {}, "night": {}}
    for b in sd.iterfind("calculatedconditions/band"):
        if b.get("time") in bands and b.get("name"):
            bands[b.get("time")][b.get("name")] = (b.text or "").strip()
    return {"sfi": _num(txt("solarflux")), "sunspots": _num(txt("sunspots")), "a": _num(txt("aindex")),
            "k": _num(txt("kindex")), "xray": txt("xray"), "geomag": txt("geomagfield"),
            "noise": txt("signalnoise"), "updated": txt("updated"), "bands": bands}


def parse_swpc_k(data) -> tuple[float, str] | None:
    """(newest K, its UTC time tag) from SWPC's planetary K JSON (1-minute or 3-hourly, dict or table rows)."""
    if not isinstance(data, list):
        return None
    if data and isinstance(data[0], list):  # older table format: header row, then rows
        head = [str(h) for h in data[0]]
        data = [dict(zip(head, r)) for r in data[1:]]
    for row in reversed(data):
        if not isinstance(row, dict):
            continue
        k = _num(row.get("estimated_kp", row.get("kp_index", row.get("Kp"))))
        if k is not None:
            return k, str(row.get("time_tag") or "")
    return None


async def fetch_hf(client) -> dict:
    """HamQSL + SWPC, either may fail; {'hamqsl': dict|None, 'swpc': (k, tag)|None, 'errors': [...]}."""
    out: dict = {"hamqsl": None, "swpc": None, "errors": []}
    try:
        r = await client.get(HAMQSL_URL, headers={"User-Agent": T.UA}, timeout=15)
        r.raise_for_status()
        out["hamqsl"] = parse_hamqsl(r.text)
    except Exception as e:
        log.info("HamQSL failed: %s", e)
        out["errors"].append("HamQSL")
    try:
        r = await client.get(SWPC_K_URL, headers={"User-Agent": T.UA}, timeout=15)
        r.raise_for_status()
        out["swpc"] = parse_swpc_k(r.json())
        if out["swpc"] is None:
            raise ValueError("no K value")
    except Exception as e:
        log.info("SWPC K failed: %s", e)
        out["errors"].append("NOAA")
    return out


def _rated(bands: dict[str, str], rating: str) -> list[str]:
    return [b for b, r in bands.items() if r.lower() == rating]


async def hf_conditions(client, location: str, ctx: dict) -> tuple[str, dict]:
    """HF band conditions and solar indices. ctx may carry 'now' (an aware datetime) for tests."""
    now = ctx.get("now") or datetime.now().astimezone()
    hit = _hf_cache.get("hf")
    if hit and time.time() < hit[0]:
        data = hit[1]
    else:
        data = await fetch_hf(client)
        if not data["hamqsl"] and not data["swpc"]:
            raise T.ToolError("HF conditions are unavailable right now (HamQSL and NOAA both failed)")
        _hf_cache["hf"] = (time.time() + (HF_PARTIAL_CACHE_S if data["errors"] else HF_CACHE_S), data)
    h, sw = data["hamqsl"] or {}, data["swpc"]
    period = "day" if now.hour in DAY_HOURS else "night"
    k = sw[0] if sw else h.get("k")
    lines = []
    if h:
        bands = h["bands"].get(period) or {}
        good, fair = _rated(bands, "good"), _rated(bands, "fair")
        best = ", ".join(good) if good else ("nothing rated Good" + (f"; Fair: {', '.join(fair)}" if fair else ""))
        lines.append(f"Best now ({period}): {best}.")
    else:
        lines.append("Band ratings unavailable (HamQSL down); only NOAA's K index is known.")
    idx = []
    if h.get("sfi") is not None:
        idx.append(f"SFI {h['sfi']:g}")
    if h.get("sunspots") is not None:
        idx.append(f"sunspots {h['sunspots']:g}")
    if k is not None:
        idx.append(f"K {round(k)} ({k_words(k)})")
    if h.get("a") is not None:
        idx.append(f"A {h['a']:g}")
    if h.get("xray"):
        idx.append(f"X-ray {h['xray']}")
    if h.get("noise"):
        idx.append(f"noise {h['noise']}")
    if h.get("geomag"):
        idx.append(f"geomag {GEOMAG.get(h['geomag'].upper(), h['geomag'].lower())}")
    lines.append(", ".join(idx) + ".")
    for p in ("day", "night"):
        if h and h["bands"].get(p):
            lines.append(f"{p.capitalize()}: " + ", ".join(f"{b} {r.lower()}" for b, r in h["bands"][p].items()) + ".")
    src = []
    if h:
        src.append(f"HamQSL {h.get('updated') or ''}".strip())
    if sw:
        src.append(f"K from NOAA SWPC {sw[1].replace('T', ' ')[:16]} UTC".strip())
    if data["errors"]:
        src.append(f"{' and '.join(data['errors'])} unavailable, used the other source")
    lines.append("Sources: " + "; ".join(src) + ".")
    meta = {"topic": "hf", "period": period, "sfi": h.get("sfi"), "sunspots": h.get("sunspots"), "a": h.get("a"),
            "k": k, "k_hamqsl": h.get("k"), "k_swpc": sw[0] if sw else None, "xray": h.get("xray"),
            "geomag": h.get("geomag"), "noise": h.get("noise"), "bands": h.get("bands"), "errors": data["errors"]}
    return "\n".join(lines), meta


# ---------- resources: operator-curated local entries + nearest NOAA Weather Radio transmitters ----------
KIND_LABELS = {"ares": "ARES", "skywarn": "SkyWarn", "net": "Nets", "club": "Clubs", "emcomm": "EmComm",
               "other": "Other"}
NWR_MAX_MI = 150


async def resources(client, location: str, ctx: dict) -> tuple[str, dict]:
    """Curated resources whose area covers the place, grouped by kind, then the 3 nearest NWR transmitters.
    ctx may carry 'resources' (a ResourceList) and 'nwr_path' for tests; otherwise the bot's list (R.STORE)."""
    if not location:
        raise T.ToolError("no location given: ask for a ZIP or place (or they can save one in their profile)")
    lat, lon, label = await geo.locate(client, location)
    store = ctx.get("resources") or R.STORE
    near = store.near(lat, lon) if store else []
    lines, kinds = [], []
    for k, name in KIND_LABELS.items():
        got = [i for i in near if i.get("kind") == k]
        if got:
            kinds.append(k)
            lines.append(f"{name}: " + "; ".join(f"{i['name']} - {i['text']}" for i in got) + ".")
    if not near:
        lines.append(f"No curated local resources near {label}.")
    missing = [KIND_LABELS[k] for k in ("ares", "skywarn") if k not in kinds]
    if missing:
        lines.append(f"No curated {'/'.join(missing)} info for this area.")
    nwr = [r for r in R.nwr_near(lat, lon, 3, ctx.get("nwr_path")) if r["distance_mi"] <= NWR_MAX_MI]
    if nwr:
        lines.append("NOAA Weather Radio: " + "; ".join(
            f"{r['call']} {r['freq_mhz']:.3f} {r['site']} {r['distance_mi']:.0f}mi"
            + (f" ({r['status']})" if r.get("status") not in ("normal", "") else "") for r in nwr) + ".")
    else:
        lines.append(f"No NOAA Weather Radio transmitter within {NWR_MAX_MI} mi.")
    meta = {"topic": "resources", "label": label, "curated": len(near), "nwr": len(nwr), "curated_kinds": kinds,
            "nwr_calls": [r["call"] for r in nwr]}
    return "\n".join(lines), meta


# ---------- registry ----------
TOPICS = {"hf": hf_conditions}
TOPIC_DESC = {"hf": "HF band conditions now (best bands for day/night), solar flux, sunspots, K and A index, "
                    "X-ray, noise"}
TOPIC_HELP = {"hf": "HF band and propagation conditions ('hamtools hf')"}
TOPICS["resources"] = resources
TOPIC_DESC["resources"] = ("Local ham/emergency resources near a ZIP or place: ARES, SkyWarn, nets, clubs (curated by "
                           "the operator) and the nearest NOAA Weather Radio transmitters")
TOPIC_HELP["resources"] = "ARES, SkyWarn and NOAA Weather Radio near a ZIP ('hamtools resources 62701')"


async def hamtools(client, topic: str, location: str, ctx: dict) -> tuple[str, dict]:
    fn = TOPICS.get(str(topic or "").strip().lower())
    if fn is None:
        raise T.ToolError(f"unknown hamtools topic {topic!r}; available: {', '.join(TOPICS)}")
    return await fn(client, str(location or "").strip(), ctx or {})


def tool_def() -> dict:
    return {
        "description": "Ham (amateur) radio tools, pick a topic: "
                       + "; ".join(f"{t} = {d}" for t, d in TOPIC_DESC.items()) + ".",
        "parameters": {"type": "object", "properties": {
            "topic": {"type": "string", "enum": list(TOPICS)},
            "location": {"type": "string", "description": "City, 'City, ST' or ZIP for topics that use a place; "
                                                          "empty = the asker's saved or default location"}},
            "required": ["topic", "location"]}}


def help_blurb() -> str:
    return "Ham radio tools: " + "; ".join(TOPIC_HELP.values())


T.DEFS["hamtools"] = tool_def()
T.HELP["hamtools"] = help_blurb()
