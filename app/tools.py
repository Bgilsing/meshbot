"""Tools the model can call: web_search (LiteLLM MCP), read_page (fetch + extract text), weather (Open-Meteo).

read_page is reachable by anyone on the mesh (they can ask the bot to read a URL), so it only fetches public
internet addresses: every hostname is resolved through a resolver that refuses private, loopback, link-local and
other non-global IPs (also on every redirect hop, and the connection uses that same vetted resolution).
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import ThreadedResolver

log = logging.getLogger("meshbot.tools")

UA = "Mozilla/5.0 (compatible; meshbot/1.0; +text-only mesh radio assistant)"
MAX_BYTES = 8_000_000  # site builders (Wix etc.) ship multi-MB pages


class ToolError(RuntimeError):
    pass


# ---------- read_page: SSRF-safe fetch ----------
def _ip_ok(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global and not a.is_multicast


class PublicOnlyResolver(AbstractResolver):
    """Resolve normally, then refuse if any address isn't a public internet address."""

    def __init__(self):
        self._r = ThreadedResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        infos = await self._r.resolve(host, port, family)
        bad = [i["host"] for i in infos if not _ip_ok(i["host"])]
        if bad or not infos:
            raise OSError(f"refusing non-public address for {host}")
        return infos

    async def close(self):
        await self._r.close()


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "button", "iframe", "template",
            "aside", "select"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table",
             "ul", "ol", "dd", "dt", "blockquote", "pre", "main"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.title, self._in_title = [], 0, "", False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip:
            self.out.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    p = _Text()
    try:
        p.feed(html)
    except Exception:
        pass
    text = "".join(p.out)
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip(" |") for ln in text.split("\n")]
    lines = [ln for ln in lines if len(ln) > 1]
    return re.sub(r"\s+", " ", p.title).strip(), "\n".join(lines)


def focus(text: str, look_for: str, limit: int) -> str:
    """Too long: keep the start plus the lines that mention what the model is looking for, in page order."""
    if len(text) <= limit:
        return text
    words = [w for w in re.findall(r"\w{3,}", (look_for or "").lower())]
    if not words:
        return text[:limit] + " ..."
    lines = text.split("\n")
    head, used, keep = [], 0, set()
    for i, ln in enumerate(lines):  # the opening ~20% of the budget
        if used > limit // 5:
            break
        head.append(i)
        used += len(ln) + 1
    scored = sorted(((sum(ln.lower().count(w) for w in words), i) for i, ln in enumerate(lines)), reverse=True)
    for score, i in scored:
        if score == 0 or used > limit:
            break
        for j in (i - 1, i, i + 1):  # a little context around each hit
            if 0 <= j < len(lines) and j not in keep and j not in head:
                keep.add(j)
                used += len(lines[j]) + 1
    if not keep:  # nothing matched: plain truncation beats a tiny head
        return text[:limit] + " ..."
    idx = sorted(set(head) | keep)
    out, prev = [], -1
    for i in idx:
        if prev >= 0 and i != prev + 1:
            out.append("...")
        out.append(lines[i])
        prev = i
    return "\n".join(out)[:limit]


async def fetch_page(url: str, look_for: str = "", max_chars: int = 5000, timeout: float = 20) -> tuple[str, dict]:
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    conn = aiohttp.TCPConnector(resolver=PublicOnlyResolver(), limit=4, ttl_dns_cache=0)
    tmo = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(connector=conn, timeout=tmo, trust_env=False,
                                     headers={"User-Agent": UA, "Accept": "text/html,text/plain,application/json;q=0.9,*/*;q=0.5",
                                              "Accept-Language": "en-US,en;q=0.8"}) as s:
        for _hop in range(5):
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ToolError("only http(s) URLs can be read")
            if parts.port not in (None, 80, 443):
                raise ToolError("only standard web ports (80/443) can be read")
            host = parts.hostname
            try:  # literal IPs never reach the resolver
                ipaddress.ip_address(host)
                if not _ip_ok(host):
                    raise ToolError("that address is not on the public internet")
            except ValueError:
                if host.lower() in ("localhost",) or host.lower().endswith((".local", ".lan", ".internal", ".home")):
                    raise ToolError("that address is not on the public internet")
            try:
                async with s.get(url, allow_redirects=False) as r:
                    if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                        url = urljoin(url, r.headers["Location"])
                        continue
                    if r.status >= 400:
                        raise ToolError(f"site answered HTTP {r.status}")
                    ctype = r.headers.get("Content-Type", "").lower()
                    if not any(t in ctype for t in ("text/", "json", "xml")) and ctype:
                        raise ToolError(f"not a text page ({ctype.split(';')[0]})")
                    chunks, total = [], 0
                    async for chunk in r.content.iter_chunked(65536):  # read() alone returns just the first chunk
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= MAX_BYTES:
                            break
                    raw = b"".join(chunks)
                    try:
                        body = raw.decode(r.charset or "utf-8", "replace")
                    except LookupError:
                        body = raw.decode("utf-8", "replace")
            except aiohttp.ClientConnectorError as e:
                if "non-public" in str(e):
                    raise ToolError("that address is not on the public internet")
                raise ToolError(f"couldn't connect: {e.os_error or e}")
            except OSError as e:
                raise ToolError("that address is not on the public internet" if "non-public" in str(e) else str(e))
            if "html" in ctype or body.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
                title, text = html_to_text(body)
            else:
                title, text = "", body
            text = focus(text, look_for, max_chars)
            if len(text) < 200:
                text += "\n[Very little readable text: the page probably needs JavaScript. Try another result.]"
            head = f"{title}\n{url}\n\n" if title else f"{url}\n\n"
            return head + text, {"url": url, "chars": len(text)}
        raise ToolError("too many redirects")


# ---------- weather: Open-Meteo (+ NWS alerts in the US) ----------
WMO = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
       51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
       61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
       71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light showers", 81: "showers",
       82: "heavy showers", 85: "snow showers", 86: "heavy snow showers", 95: "thunderstorms",
       96: "thunderstorms w/ hail", 99: "severe thunderstorms w/ hail"}
STATES = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
          "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
          "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
          "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
          "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
          "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
          "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
          "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
          "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
          "WI": "Wisconsin", "WY": "Wyoming"}


def _compass(deg) -> str:
    if deg is None:
        return ""
    return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][int((deg % 360) / 45 + 0.5) % 8]


async def geocode(client, place: str) -> dict:
    place = place.strip()
    name, _, region = place.partition(",")
    region = region.strip()
    params = {"name": name.strip(), "count": 10, "language": "en", "format": "json"}
    if re.fullmatch(r"\d{5}", name.strip()):
        params["countryCode"] = "US"
    r = await client.get("https://geocoding-api.open-meteo.com/v1/search", params=params, timeout=15)
    r.raise_for_status()
    res = r.json().get("results") or []
    if not res:
        raise ToolError(f"couldn't find a place called {place!r}")
    if region:
        want = STATES.get(region.upper(), region).lower()
        match = [x for x in res if want in (x.get("admin1", "") + " " + x.get("country", "")).lower()
                 or region.upper() == x.get("country_code")]
        res = match or res
    return res[0]


def _day(daily: dict, key: str, i: int):
    """daily[key][i], or None when the API left it out."""
    vals = daily.get(key) or []
    return vals[i] if i < len(vals) else None


async def weather(client, place: str, units: str = "imperial") -> tuple[str, dict]:
    g = await geocode(client, place)
    imp = units != "metric"
    params = {
        "latitude": g["latitude"], "longitude": g["longitude"], "timezone": "auto", "forecast_days": 7,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,weather_code,"
                   "wind_speed_10m,wind_direction_10m,wind_gusts_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                 "precipitation_sum,wind_speed_10m_max,wind_gusts_10m_max,uv_index_max,sunrise,sunset",
    }
    if imp:
        params.update(temperature_unit="fahrenheit", wind_speed_unit="mph", precipitation_unit="inch")
    r = await client.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=15)
    r.raise_for_status()
    w = r.json()
    t, sp, pr = ("F", "mph", "in") if imp else ("C", "km/h", "mm")
    c, dl = w.get("current", {}), w.get("daily", {})
    where = ", ".join(x for x in (g.get("name"), g.get("admin1"), g.get("country_code")) if x)
    lines = [f"Weather for {where} (Open-Meteo), local time {c.get('time', '?').replace('T', ' ')}",
             f"Now: {round(c.get('temperature_2m', 0))}{t} (feels {round(c.get('apparent_temperature', 0))}{t}), "
             f"{WMO.get(c.get('weather_code'), 'unknown')}, humidity {c.get('relative_humidity_2m')}%, "
             f"wind {_compass(c.get('wind_direction_10m'))} {round(c.get('wind_speed_10m', 0))} {sp} "
             f"gusting {round(c.get('wind_gusts_10m', 0))}"]
    for i, day in enumerate(dl.get("time") or []):
        lines.append(f"{day}: {WMO.get(dl['weather_code'][i], '?')}, high {round(dl['temperature_2m_max'][i])}{t} "
                     f"low {round(dl['temperature_2m_min'][i])}{t}, precip chance "
                     f"{dl['precipitation_probability_max'][i]}% ({dl['precipitation_sum'][i]} {pr}), "
                     f"max wind {round(dl['wind_speed_10m_max'][i])} {sp}"
                     + (f" gusts {round(v)}" if (v := _day(dl, "wind_gusts_10m_max", i)) is not None else "")
                     + (f", UV {round(v)}" if (v := _day(dl, "uv_index_max", i)) is not None else "")
                     + (f", sun {v[11:16]}-{str(_day(dl, 'sunset', i))[11:16]}"
                        if (v := _day(dl, "sunrise", i)) else ""))
    if g.get("country_code") == "US":  # NWS alerts are the authoritative US warnings
        try:
            a = await client.get("https://api.weather.gov/alerts/active",
                                 params={"point": f"{g['latitude']:.4f},{g['longitude']:.4f}"},
                                 headers={"User-Agent": "meshbot (homelab mesh radio assistant)",
                                          "Accept": "application/geo+json"}, timeout=10)
            feats = a.json().get("features") or [] if a.status_code == 200 else []
            if feats:
                lines.append("ACTIVE NWS ALERTS: " + "; ".join(
                    f"{f['properties'].get('event')} until {(f['properties'].get('ends') or f['properties'].get('expires') or '?')[:16]}"
                    + (f" ({str(f['properties'].get('headline') or '')[:160]})" if f['properties'].get('headline') else "")
                    for f in feats[:5]))
            else:
                lines.append("No active NWS alerts.")
        except Exception as e:
            log.debug("NWS alerts failed: %s", e)
    return "\n".join(lines), {"place": where}


# ---------- registry ----------
DEFS = {
    "web_search": {
        "description": "Search the web. Returns titles, short snippets and URLs. Snippets are often incomplete: "
                       "follow up with read_page on the best result to get the actual facts.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Search query, a few keywords"}}, "required": ["query"]}},
    "read_page": {
        "description": "Fetch a web page (e.g. a URL from web_search) and return its readable text.",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "Full http(s) URL"},
            "look_for": {"type": "string", "description": "What you need from the page, a few keywords "
                                                          "(used to pick the relevant parts of long pages)"}},
            "required": ["url"]}},
    "weather": {
        "description": "Current conditions, 3-day forecast and active NWS alerts for a place. Use this for any "
                       "weather question instead of searching.",
        "parameters": {"type": "object", "properties": {
            "location": {"type": "string", "description": "City, 'City, ST', or US ZIP code. Omit for the default "
                                                          "location."}}, "required": []}},
    "callsign_lookup": {
        "description": "Look up an amateur radio callsign: the licensee's first name, last initial and city/state "
                       "(or the club name for club stations). Nothing else is returned.",
        "parameters": {"type": "object", "properties": {
            "callsign": {"type": "string", "description": "The callsign, e.g. W1AW"}}, "required": ["callsign"]}},
    "mesh_node": {
        "description": "Look up one MeshCore node (repeater, companion, room) on the local mesh map: role, when it "
                       "was last heard, distance/direction from home, relay activity, battery, neighbors.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Node name or part of it, or a hex key prefix"}},
            "required": ["name"]}},
    "mesh_nodes": {
        "description": "List/count mesh nodes with filters, e.g. repeaters heard in the last hour, newest nodes, "
                       "busiest relays, nearest nodes.",
        "parameters": {"type": "object", "properties": {
            "role": {"type": "string", "enum": ["repeater", "companion", "room", "sensor", "observer"]},
            "heard_within_h": {"type": "number", "description": "Only nodes heard within this many hours"},
            "first_seen_within_h": {"type": "number", "description": "Only nodes first seen (new to the map) "
                                                                    "within this many hours"},
            "sort": {"type": "string", "enum": ["recent", "new", "busiest", "nearest"]},
            "limit": {"type": "integer", "description": "Max nodes to list (1-40, default 10). Ask for more when "
                                                       "someone wants a full list."},
            "offset": {"type": "integer", "description": "Skip this many first (for 'show the next ones')"}},
            "required": []}},
    "mesh_overview": {
        "description": "Overall state of the local mesh: node counts, packet rates, how many nodes and repeaters "
                       "were heard recently, observers online, busiest relays.",
        "parameters": {"type": "object", "properties": {}, "required": []}},
    "mesh_hops": {
        "description": "How many hops away a node is from this bot, and through which repeaters. A sender's own "
                       "hop count is already shown in the thread; don't call this for that.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Node name or part of it"},
            "live": {"type": "boolean", "description": "Run a live path discovery over the radio (slower, uses "
                                                       "airtime). Only when asked for a fresh/live check or no "
                                                       "route is known."}},
            "required": ["name"]}},
    "repeater_status": {
        "description": "Status of a repeater: with no name, our own home repeater (uptime, traffic, noise floor, "
                       "airtime). With a name, logs in to that repeater as guest over the radio for its status.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Repeater name; omit for our home repeater"}},
            "required": []}},
    "repeater_neighbors": {
        "description": "Neighbors a repeater hears directly, with SNR: with no name, our own home repeater. With a "
                       "name, logs in to that repeater as guest over the radio and asks for its neighbor list.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Repeater name; omit for our home repeater"}},
            "required": []}},
    "mesh_channels": {
        "description": "The hashtag channels that are active on the local mesh: every channel with a recent post, "
                       "most recently used first, with how long ago. For 'what channels are there / are active / "
                       "should I join'.",
        "parameters": {"type": "object", "properties": {}, "required": []}},
}

DEFS["request_feature"] = {
    "description": "Log a feature request for the bot's developer: something the user asked for that you can't do "
                   "with your tools or knowledge, but that could plausibly be built (a new data source, command, "
                   "integration or setting). Not for things you can already do, impossible or harmful requests.",
    "parameters": {"type": "object", "properties": {
        "summary": {"type": "string", "description": "Short title, e.g. 'Lightning strike alerts near a node'"},
        "details": {"type": "string", "description": "The feature itself: what it would do, what it would need "
                                                     "(data source, behaviour), and why it would help. A few "
                                                     "sentences. Never who asked, their name or callsign, or "
                                                     "which channel."}},
        "required": ["summary", "details"]}}

DEFS["add_feature_note"] = {
    "description": "Add more detail to a feature request that is already logged (by number, e.g. #3), instead of "
                   "logging a new one.",
    "parameters": {"type": "object", "properties": {
        "id": {"type": "integer", "description": "The feature request number"},
        "note": {"type": "string", "description": "The added detail about the feature itself. Never who asked, "
                                                  "their name or callsign, or which channel."}},
        "required": ["id", "note"]}}

DEFS["send_advert"] = {
    "description": "Broadcast the bot's advert now, so nodes can add it as a contact and DM it. Only when someone "
                   "asks for an advert. Rate-limited.",
    "parameters": {"type": "object", "properties": {}}}

DEFS["my_profile"] = {
    "description": "Show, save or forget what the user asked you to remember about them: their location (city, "
                   "'City, ST' or ZIP code), preferred units, a short line about themselves, and named attributes "
                   "of their own (home repeater, bands, favorite reply format...). Direct messages only.",
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["show", "set", "clear"],
                   "description": "show = read it back, set = save the fields given, clear = forget everything"},
        "location": {"type": "string", "description": "For set: city, 'City, ST' or ZIP. Empty = unchanged, "
                                                      "'none' = forget it"},
        "units": {"type": "string", "description": "For set: imperial or metric. Empty = unchanged, 'none' = "
                                                   "forget it"},
        "about": {"type": "string", "description": "For set: a short line about them, e.g. 'ham since 2010, runs "
                                                   "a solar repeater'. Empty = unchanged, 'none' = forget it"},
        "attributes": {"type": "array", "description": "For set: named things to remember, e.g. name 'home "
                                                       "repeater', value 'W9XYZ 146.94'. Value 'none' forgets "
                                                       "that one. Empty list = unchanged.",
                       "items": {"type": "object", "properties": {
                           "name": {"type": "string", "description": "Short attribute name, e.g. 'bands'"},
                           "value": {"type": "string", "description": "What to remember, or 'none' to forget it"}},
                           "required": ["name", "value"], "additionalProperties": False}},
        "email": {"type": "string", "description": "For set: their own email address, so other mesh users can have "
                                                   "messages delivered to it. Copy it exactly as they typed it. "
                                                   "'none' removes it. Empty = unchanged."},
        "email_enabled": {"type": "string", "enum": ["", "on", "off"],
                          "description": "For set: 'off' pauses email to them, 'on' resumes it. Empty = unchanged."},
        "email_code": {"type": "string", "description": "For set: the 6-digit code from the confirmation email, "
                                                        "when they give it. Empty otherwise."}},
        "required": ["action", "location", "units", "about", "attributes", "email", "email_enabled",
                     "email_code"]}}
DEFS["profile_link"] = {
    "description": "Send the asker a private one-time link to a web page where they can edit their saved profile "
                   "(easier than typing it over the radio). The link goes out as its own message. Only when they "
                   "ask for a link or a page to edit their profile.",
    "parameters": {"type": "object", "properties": {}, "required": []}}
DEFS["email_user"] = {
    "description": "Email a message to another mesh user at the address they registered with you. Use when the "
                   "asker wants someone emailed or reached by email. You never see or need the address: give the "
                   "person's mesh name.",
    "parameters": {"type": "object", "properties": {
        "to": {"type": "string", "description": "The recipient's mesh node name, as the asker gave it"},
        "message": {"type": "string", "description": "The asker's message, word for word. Don't add, drop, "
                                                     "summarize or reword anything."}},
        "required": ["to", "message"]}}
DEFS["follow_feature"] = {
    "description": "Sign the asker up for (or off) a direct message when a feature request's status changes "
                   "(planned, done...). Only when they ask to follow / watch / get updates on, or unfollow, a request.",
    "parameters": {"type": "object", "properties": {
        "id": {"type": "integer", "description": "The feature request number, e.g. 12 for '#12'"},
        "follow": {"type": "boolean", "description": "true to follow (the usual case), false to stop updates"}},
        "required": ["id", "follow"]}}

DEFS["scan_repeater"] = {
    "description": "Queue a repeater for a region (scope) scan: the bot asks it over the radio which regions it "
                   "serves, publishes the answer to the mesh map, and DMs the asker the result. Only when someone "
                   "asks to scan / check / refresh a repeater's regions or scopes.",
    "parameters": {"type": "object", "properties": {
        "repeater": {"type": "string", "description": "The repeater's name as heard on the mesh, or a hex key "
                                                      "prefix (at least 4 characters)"}},
        "required": ["repeater"]}}

MESH_TOOLS = ("mesh_node", "mesh_nodes", "mesh_overview", "mesh_hops", "repeater_status", "repeater_neighbors",
              "mesh_channels")


def enabled_tools(channel: dict) -> list[str]:
    names = []
    if channel.get("web_search"):
        names += ["web_search", "read_page"]
    if channel.get("weather"):
        names.append("weather")
    if channel.get("callsign_lookup"):
        names.append("callsign_lookup")
    if channel.get("hamtools"):
        names.append("hamtools")
    if channel.get("mesh_data"):
        names += list(MESH_TOOLS)
    if channel.get("advert_requests"):
        names.append("send_advert")
    if channel.get("feature_requests"):
        names += ["request_feature", "add_feature_note"]
    if channel.get("profiles"):
        names.append("my_profile")
    if channel.get("profiles") and channel.get("dm") and channel.get("_email"):
        names.append("email_user")
    if channel.get("profiles") and channel.get("dm") and channel.get("_profile_links"):
        names.append("profile_link")
    if channel.get("mesh_data") and channel.get("_region_requests"):
        names.append("scan_repeater")
    if channel.get("feature_requests") and channel.get("_follow_features"):  # set by Brain.decide from settings
        names.append("follow_feature")
    return names


# What each tool lets people do, in their words: for 'help', the public page and tips. Every tool needs an entry;
# tools that share one blurb (the mesh tools) are listed once.
HELP = {
    "web_search": "Look things up on the web (news, facts, how-tos)",
    "read_page": "Look things up on the web (news, facts, how-tos)",
    "weather": "Weather and alerts for any place: 'weather in 62701'",
    "callsign_lookup": "Ham callsign lookup: 'who is N0CALL?'",
    **{n: "Mesh info: nodes, repeaters, who's up, hops, coverage" for n in MESH_TOOLS},
    "mesh_channels": "Active channels on the mesh: 'channels'",
    "send_advert": "Send the bot's advert so you can add it as a contact: 'send an advert'",
    "request_feature": "Ask for something new: if I can't do it, I log it for the developer",
    "add_feature_note": "Add detail to a feature request: 'add to #3: ...'",
    "follow_feature": "Follow a feature request for DM updates: 'follow #3' / 'unfollow #3'",
    "scan_repeater": "Scan a repeater's regions for the map: 'scan regions on <repeater>'",
    "email_user": "Email another mesh user who registered an address (by DM): 'email Bob: running late'",
    "profile_link": "Edit your profile on a web page (by DM): 'edit my profile'",
    "my_profile": "Remember your location and units (by DM): 'remember my zip 62701'",
}


def capabilities(channel: dict) -> list[str]:
    """User-facing blurbs for the tools enabled in this conversation, in order, without repeats."""
    out: list[str] = []
    for n in enabled_tools(channel):
        h = HELP.get(n)
        if h and h not in out:
            out.append(h)
    return out


def tool_defs(names: list[str]) -> list[dict]:
    return [{"type": "function", "function": {"name": n, **DEFS[n]}} for n in names]


def summarize_args(name: str, args: dict) -> str:
    if name.startswith("ha_"):
        return (name[3:] + " " + json.dumps(args, separators=(",", ":")))[:200]
    if name in MESH_TOOLS:
        bits = [str(args[k]) for k in ("name", "role", "heard_within_h", "first_seen_within_h", "sort") if args.get(k) not in (None, "")]
        if args.get("live"):
            bits.append("live")
        return " ".join(bits)[:200]
    if name == "add_feature_note":
        return f"#{args.get('id')} {args.get('note') or ''}".strip()[:200]
    if name == "my_profile":
        attrs = " ".join(f"{a.get('name')}={a.get('value')}" for a in args.get("attributes") or []
                         if isinstance(a, dict))
        bits = [str(args.get(k) or "") for k in ("action", "location", "units", "about")] + [attrs]
        return " ".join(b for b in bits if b).strip()[:200]
    if name == "follow_feature":
        return f"#{args.get('id')} {'unfollow' if args.get('follow') is False else 'follow'}"
    if name == "scan_repeater":
        return str(args.get("repeater") or "")[:200]
    if name == "hamtools":
        return f"{args.get('topic') or ''} {args.get('location') or ''}".strip()[:200]
    return str(args.get("query") or args.get("url") or args.get("location") or args.get("callsign")
               or args.get("summary") or "")[:200]


def parse_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except json.JSONDecodeError:
        return {}


from . import hamtools as _hamtools  # noqa: E402,F401  registers DEFS/HELP["hamtools"] (it imports this module)
