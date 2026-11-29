"""hamtools: one tool for ham radio questions, split into topics ('hf', 'repeaters'; resources... later).

Adding a topic: write `async def my_topic(client, location: str, ctx: dict) -> tuple[str, dict]`, then add it to
TOPICS, TOPIC_DESC (what the model is told) and TOPIC_HELP (what users are told). The tool's enum, description and
help blurb are generated from those, and registered into tools.DEFS / tools.HELP at import.
"""
from __future__ import annotations

import logging
import math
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


# ---------- repeaters: RepeaterBook export API ----------
# Confirmed 2026-11-29 from https://www.repeaterbook.com/wiki/doku.php?id=api (RepeaterBook's API docs page):
#   - North America endpoint api/export.php (exportROW.php is the rest of the world; not used here). Filters include
#     country, state_id (the state's FIPS code; it replaced `state`), city, landmark, county, frequency, mode;
#     `stype=gmrs` is required for GMRS. JSON by default.
#   - Approval is required. Token in the X-RB-App-Token header (app_... server tokens; Authorization: Bearer also
#     accepted). A User-Agent naming the app and a contact email is required; generic ones may be rejected.
#   - Rate limits are unpublished: back off on 429 (honor Retry-After). Don't follow redirects with the token.
#   - Errors are JSON when possible with codes auth_missing, auth_invalid, auth_inactive, auth_revoked,
#     auth_scope_denied, ua_mismatch, rate_limited. An unauthenticated request returned HTTP 401 with
#     {"ok": false, "error_code": "auth_missing", "message": "Authorization required."}.
#   - Attribution for AI/search use: "Data courtesy of RepeaterBook.com."
# Not on the docs page: the JSON key names. {"count", "results": [...]} and the keys read in parse_repeater()
# ("Frequency", "Input Freq", "PL", "TSQ", "Callsign", "Nearest City", "Lat", "Long", "Use", "Operational Status" ==
# "On-air", "FM Analog"/"DMR"/"D-Star"/"System Fusion" == "Yes") match CHIRP's RepeaterBook client
# (chirp/sources/repeaterbook.py). Only parse_repeater() and _rb_get() depend on that format.
RB_URL = "https://www.repeaterbook.com/api/export.php"
RB_REPO = "https://github.com/Bgilsing/meshbot"
RB_CACHE_S = 86400
_rb_cache: dict[str, tuple[float, list[dict]]] = {}
NO_SETUP = "repeater directory not set up (no RepeaterBook {what}); use web_search for repeaters near {place}"
FIPS = {"Alabama": 1, "Alaska": 2, "Arizona": 4, "Arkansas": 5, "California": 6, "Colorado": 8, "Connecticut": 9,
        "Delaware": 10, "District of Columbia": 11, "Washington, D.C.": 11, "Florida": 12, "Georgia": 13,
        "Hawaii": 15, "Idaho": 16, "Illinois": 17, "Indiana": 18, "Iowa": 19, "Kansas": 20, "Kentucky": 21,
        "Louisiana": 22, "Maine": 23, "Maryland": 24, "Massachusetts": 25, "Michigan": 26, "Minnesota": 27,
        "Mississippi": 28, "Missouri": 29, "Montana": 30, "Nebraska": 31, "Nevada": 32, "New Hampshire": 33,
        "New Jersey": 34, "New Mexico": 35, "New York": 36, "North Carolina": 37, "North Dakota": 38, "Ohio": 39,
        "Oklahoma": 40, "Oregon": 41, "Pennsylvania": 42, "Rhode Island": 44, "South Carolina": 45,
        "South Dakota": 46, "Tennessee": 47, "Texas": 48, "Utah": 49, "Vermont": 50, "Virginia": 51,
        "Washington": 53, "West Virginia": 54, "Wisconsin": 55, "Wyoming": 56, "Puerto Rico": 72}
BANDS = [("10m", 28, 29.7), ("6m", 50, 54), ("2m", 144, 148), ("1.25m", 219, 225), ("70cm", 420, 450),
         ("33cm", 902, 928), ("23cm", 1240, 1300)]
LEAD = {"2m": 3, "70cm": 3, "GMRS": 2}  # nearest of each go first, so the model can put them in parts
MODES = [("FM Analog", "FM"), ("DMR", "DMR"), ("D-Star", "D-Star"), ("System Fusion", "Fusion"), ("NXDN", "NXDN"),
         ("APCO P-25", "P25"), ("M17", "M17")]
RB_ERRORS = {"auth_missing": "no token sent", "auth_invalid": "token rejected", "auth_inactive": "token inactive",
             "auth_revoked": "token revoked", "auth_scope_denied": "token lacks the api.export scope",
             "ua_mismatch": "User-Agent not approved (check the contact setting)",
             "rate_limited": "rate limited, try again later"}


def band_of(mhz: float, gmrs: bool = False) -> str:
    if gmrs:
        return "GMRS"
    return next((b for b, lo, hi in BANDS if lo <= mhz <= hi), f"{mhz:g}MHz")


def fmt_freq(mhz: float) -> str:
    """146.94 -> '146.940', 462.575 -> '462.575', 147.1125 -> '147.1125'."""
    s = f"{mhz:.4f}".rstrip("0")
    return s + "0" * (3 - len(s.split(".")[1]))


def fmt_tone(pl, tsq=None) -> str:
    """Uplink tone (and a different downlink TSQ): 'PL100.0', 'DCS023', 'PL100.0/TSQ123.0' or 'no tone'."""
    def one(v) -> str:
        v = str(v or "").strip()
        if not v or v.upper() in ("CSQ", "NONE", "0", "0.0"):
            return ""
        if v[:1].upper() == "D" and v[1:].isdigit():
            return f"DCS{v[1:]}"
        n = _num(v)
        return f"PL{n:.1f}" if n else v
    up, down = one(pl), one(tsq)
    if not up:
        return "no tone"
    return up if not down or down == up else f"{up}/TSQ{down.removeprefix('PL')}"


def bearing(a: tuple[float, float], b: tuple[float, float]) -> str:
    """8-point compass direction from a to b."""
    la1, la2, dlo = math.radians(a[0]), math.radians(b[0]), math.radians(b[1] - a[1])
    deg = math.degrees(math.atan2(math.sin(dlo) * math.cos(la2),
                                  math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)))
    return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][round((deg % 360) / 45) % 8]


def parse_repeater(item: dict, gmrs: bool = False) -> dict | None:
    """One RepeaterBook result -> our fields, or None if it's off the air or unusable."""
    status = item.get("Operational Status")
    if status is not None and str(status).strip().lower() not in ("on-air", "on air"):
        return None
    out_f, lat, lon = _num(item.get("Frequency")), _num(item.get("Lat")), _num(item.get("Long"))
    if not out_f or lat is None or lon is None:
        return None
    modes = [name for key, name in MODES if str(item.get(key) or "").strip().lower() == "yes"]
    return {"call": str(item.get("Callsign") or "").strip() or "?", "freq": out_f,
            "input": _num(item.get("Input Freq")) or 0.0, "tone": fmt_tone(item.get("PL"), item.get("TSQ")),
            "city": str(item.get("Nearest City") or "").strip(), "lat": lat, "lon": lon,
            "use": str(item.get("Use") or "").strip().upper(), "gmrs": gmrs, "modes": modes,
            "band": band_of(out_f, gmrs)}


def rb_headers(token: str, contact: str) -> dict:
    return {"X-RB-App-Token": token, "Accept": "application/json",
            "User-Agent": f"meshbot/1.0 (+{RB_REPO}; {contact})"}


async def _rb_get(client, params: dict, headers: dict) -> list[dict]:
    """One export.php call -> its result rows. Every failure becomes a short ToolError (never the raw body)."""
    try:
        r = await client.get(RB_URL, params=params, headers=headers, timeout=30, follow_redirects=False)
    except Exception as e:
        raise T.ToolError(f"RepeaterBook unreachable ({type(e).__name__})")
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.status_code != 200 or not isinstance(data, dict) or data.get("ok") is False:
        code = str(data.get("error_code") or "") if isinstance(data, dict) else ""
        why = RB_ERRORS.get(code) or ("rate limited, try again later" if r.status_code == 429 else
                                      "redirected; not following" if 300 <= r.status_code < 400 else
                                      f"HTTP {r.status_code}" if r.status_code != 200 else "unreadable reply")
        log.warning("RepeaterBook %s: HTTP %s %s", params, r.status_code, code)
        raise T.ToolError(f"RepeaterBook error: {why}")
    return [x for x in (data.get("results") or []) if isinstance(x, dict)]


async def fetch_state(client, fips: int, token: str, contact: str, fresh: bool = False) -> list[dict]:
    """Every on-air amateur + GMRS repeater in a US state, cached 24 h per state (failures aren't cached)."""
    key = f"US-{fips}"
    hit = _rb_cache.get(key)
    if hit and time.time() < hit[0] and not fresh:
        return hit[1]
    params, headers = {"country": "United States", "state_id": fips}, rb_headers(token, contact)
    ham = await _rb_get(client, params, headers)
    gmrs = await _rb_get(client, {**params, "stype": "gmrs"}, headers)
    rows = [r for r in [parse_repeater(x) for x in ham] + [parse_repeater(x, True) for x in gmrs] if r]
    _rb_cache[key] = (time.time() + RB_CACHE_S, rows)
    return rows


def fmt_repeater(r: dict) -> str:
    """'W1AW 146.940- PL100.0 Springfield 3mi NE (FM)'."""
    off = "" if not r["input"] or abs(r["input"] - r["freq"]) < 0.001 else "+" if r["input"] > r["freq"] else "-"
    where = " ".join(x for x in (r["city"], "<1mi" if r["dist"] < 1 else f"{r['dist']:.0f}mi", r["dir"]) if x)
    kind = "GMRS" if r["gmrs"] else "/".join(r["modes"]) or "mode?"
    use = f" [{r['use'].lower()}]" if r["use"] and r["use"] != "OPEN" else ""
    return f"{r['call']} {fmt_freq(r['freq'])}{off} {r['tone']} {where} ({kind}){use}"


async def repeaters(client, location: str, ctx: dict) -> tuple[str, dict]:
    """Amateur and GMRS repeaters near a place, nearest first. ctx['cfg'] is the Config (token, contact, limits)."""
    if not location:
        raise T.ToolError("say a ZIP or town, or save one with your profile")
    cfg = ctx.get("cfg")
    token = str((cfg.secrets.get("repeaterbook_token") if cfg else "") or "").strip()
    if not token:
        raise T.ToolError(NO_SETUP.format(what="token", place=location))
    contact = str(cfg.value("hamtools.repeaterbook_contact") or "").strip()
    if not contact:
        raise T.ToolError(NO_SETUP.format(what="contact set", place=location))
    radius, cap = float(cfg.value("hamtools.repeater_radius_mi")), int(cfg.value("hamtools.repeater_max"))
    p = await geo.place_info(client, location)
    fips = FIPS.get(p["admin1"]) if p["country_code"] in ("US", "PR", "") else None
    if fips is None:
        raise T.ToolError(f"the repeater directory only covers US states ({p['label']}); use web_search")
    here = (p["lat"], p["lon"])
    near = []
    for r in await fetch_state(client, fips, token, contact, bool(ctx.get("fresh"))):
        d = geo.distance_mi(here, (r["lat"], r["lon"]))
        if d <= radius:
            near.append({**r, "dist": d, "dir": bearing(here, (r["lat"], r["lon"])) if d >= 1 else ""})
    near.sort(key=lambda r: r["dist"])
    counts = {b: sum(r["band"] == b for r in near) for b in ("2m", "70cm", "GMRS")}
    lead = sorted((r for b, n in LEAD.items() for r in [x for x in near if x["band"] == b][:n]),
                  key=lambda r: r["dist"])
    ids = {id(r) for r in lead}
    shown = (lead + [r for r in near if id(r) not in ids])[:cap]
    head = (f"{len(near)} repeaters within {radius:g} mi of {p['label']} (2m: {counts['2m']}, "
            f"70cm: {counts['70cm']}, GMRS: {counts['GMRS']}), data courtesy of RepeaterBook.com")
    head += f"; nearest {len(shown)} listed." if len(shown) < len(near) else "."
    meta = {"topic": "repeaters", "label": p["label"], "radius_mi": radius, "count": len(near),
            "shown": len(shown), "lead": min(len(lead), len(shown)), "bands": counts, "source": "RepeaterBook"}
    return "\n".join([head] + [fmt_repeater(r) for r in shown]), meta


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
TOPICS = {"hf": hf_conditions, "repeaters": repeaters}
TOPIC_DESC = {"hf": "HF band conditions now (best bands for day/night), solar flux, sunspots, K and A index, "
                    "X-ray, noise",
              "repeaters": "Ham/GMRS repeaters near a ZIP or place: frequency, offset, tone, distance; location "
                           "empty = the asker's saved location"}
TOPIC_HELP = {"hf": "HF band and propagation conditions ('hamtools hf')",
              "repeaters": "repeaters near a ZIP ('hamtools repeaters 62701')"}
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
