"""hamtools topic=repeaters: RepeaterBook (faked), geocoding (faked), filtering, formatting, cache, setup errors."""
import asyncio
import json
import time

import httpx
import pytest

from app import geo
from app import hamtools as H
from app import tools as T
from app.brain import tool_rules
from app.schema import field_index

HERE = {"latitude": 39.80, "longitude": -89.65, "name": "Springfield", "admin1": "Illinois", "country_code": "US"}


def rpt(call, freq, inp, lat, lon, pl="", tsq="", status="On-air", use="OPEN", **modes):
    d = {"State ID": "17", "Rptr ID": "1", "Callsign": call, "Frequency": freq, "Input Freq": inp, "PL": pl,
         "TSQ": tsq, "Nearest City": "Springfield", "Landmark": "", "Lat": str(lat), "Long": str(lon), "Use": use,
         "Operational Status": status, "FM Analog": "No", "DMR": "No", "D-Star": "No", "System Fusion": "No"}
    return {**d, **{"D-Star" if k == "D_Star" else k.replace("_", " "): v for k, v in modes.items()}}


HAM = [rpt("N0AAA", "146.94000", "146.34000", 39.82, -89.63, "100.0", FM_Analog="Yes"),            # ~2 mi NE
       rpt("N0BBB", "444.10000", "449.10000", 39.73, -89.65, "D023", DMR="Yes"),                    # ~5 mi S
       rpt("N0CCC", "147.00000", "147.60000", 39.80, -89.40, FM_Analog="Yes", System_Fusion="Yes"),  # ~13 mi E
       rpt("N0DDD", "146.76000", "146.16000", 39.80, -89.65, "123.0", status="Off-air", FM_Analog="Yes"),
       rpt("N0EEE", "145.11000", "144.51000", 41.88, -87.63, "107.2", FM_Analog="Yes"),             # Chicago
       rpt("N0FFF", "224.50000", "222.90000", 39.80, -89.84, "88.5", "88.5", FM_Analog="Yes"),      # ~10 mi W
       rpt("N0GGG", "442.50000", "447.50000", 39.95, -89.65, "131.8", "136.5", D_Star="Yes", use="CLOSED")]
GMRS = [rpt("WRAA123", "462.65000", "467.65000", 39.78, -89.66, "141.3", FM_Analog="Yes")]


class Secrets(dict):
    def get(self, k, default=None):
        return super().get(k, default)


class Cfg:
    def __init__(self, token="app_testtoken", contact="ops@example.org", **vals):
        self.secrets = Secrets({"repeaterbook_token": token} if token else {})
        self.vals = {"hamtools.repeaterbook_contact": contact, **{f"hamtools.{k}": v for k, v in vals.items()}}

    def value(self, path):
        return self.vals[path] if path in self.vals else field_index()[path].default


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    H._rb_cache.clear()
    geo._cache.clear()

    async def fake_geocode(client, place):
        return HERE
    monkeypatch.setattr(T, "geocode", fake_geocode)
    yield
    H._rb_cache.clear()
    geo._cache.clear()


def serve(calls, ham=HAM, gmrs=GMRS, status=200, body=None):
    def handler(req):
        calls.append(req)
        assert req.url.host == "www.repeaterbook.com" and req.url.path == "/api/export.php"
        if body is not None:
            return httpx.Response(status, text=body)
        if status != 200:
            return httpx.Response(status, json={"ok": False, "error_code": "auth_invalid", "message": "nope"})
        rows = gmrs if req.url.params.get("stype") == "gmrs" else ham
        return httpx.Response(200, json={"count": len(rows), "results": rows})
    return handler


def ask(handler, cfg=None, location="62701"):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await H.hamtools(c, "repeaters", location, {"cfg": cfg or Cfg(), "channel": {}})
    return asyncio.run(go())


def test_needs_location_token_and_contact():
    calls = []
    with pytest.raises(T.ToolError, match="say a ZIP or town"):
        ask(serve(calls), location="")
    with pytest.raises(T.ToolError, match=r"no RepeaterBook token\); use web_search for repeaters near 62701"):
        ask(serve(calls), Cfg(token=""))
    with pytest.raises(T.ToolError, match="not set up.*use web_search"):
        ask(serve(calls), Cfg(contact=""))
    with pytest.raises(T.ToolError, match="no RepeaterBook token"):
        asyncio.run(H.hamtools(None, "repeaters", "62701", {}))  # no cfg at all
    assert calls == []


def test_token_and_user_agent_sent():
    calls = []
    ask(serve(calls))
    assert len(calls) == 2
    for req in calls:
        assert req.headers["X-RB-App-Token"] == "app_testtoken"
        ua = req.headers["User-Agent"]
        assert ua.startswith("meshbot/") and "ops@example.org" in ua and "app_testtoken" not in str(req.url)
        assert req.url.params["state_id"] == "17" and req.url.params["country"] == "United States"
    assert [r.url.params.get("stype") for r in calls] == [None, "gmrs"]


def test_distance_filter_sort_and_header():
    text, meta = ask(serve([]))
    lines = text.split("\n")
    assert lines[0] == ("6 repeaters within 25 mi of Springfield, Illinois (2m: 2, 70cm: 2, GMRS: 1), "
                        "data courtesy of RepeaterBook.com.")
    calls = [ln.split()[0] for ln in lines[1:]]
    assert "N0EEE" not in calls and "N0DDD" not in calls  # too far / off the air
    # nearest 2m, 70cm and GMRS lead (by distance), then the rest (1.25m) by distance
    assert calls == ["WRAA123", "N0AAA", "N0BBB", "N0GGG", "N0CCC", "N0FFF"]
    assert meta == {"topic": "repeaters", "label": "Springfield, Illinois", "radius_mi": 25, "count": 6, "shown": 6,
                    "lead": 5, "bands": {"2m": 2, "70cm": 2, "GMRS": 1}, "source": "RepeaterBook"}


def test_radius_and_max():
    H._rb_cache.clear()
    text, meta = ask(serve([]), Cfg(repeater_radius_mi=6))
    assert [ln.split()[0] for ln in text.split("\n")[1:]] == ["WRAA123", "N0AAA", "N0BBB"]
    assert meta["count"] == 3 and text.startswith("3 repeaters within 6 mi")
    text, meta = ask(serve([]), Cfg(repeater_max=2))
    assert meta["shown"] == 2 and meta["count"] == 6 and "; nearest 2 listed." in text.split("\n")[0]
    assert len(text.split("\n")) == 3


def test_line_format_offset_tone_modes():
    lines = {ln.split()[0]: ln for ln in ask(serve([]))[0].split("\n")[1:]}
    assert lines["N0AAA"] == "N0AAA 146.940- PL100.0 Springfield 2mi NE (FM)"
    assert lines["N0BBB"] == "N0BBB 444.100+ DCS023 Springfield 5mi S (DMR)"
    assert lines["N0CCC"] == "N0CCC 147.000+ no tone Springfield 13mi E (FM/Fusion)"
    assert lines["N0FFF"].startswith("N0FFF 224.500- PL88.5 Springfield 10mi W (FM)")
    assert lines["N0GGG"] == "N0GGG 442.500+ PL131.8/TSQ136.5 Springfield 10mi N (D-Star) [closed]"
    assert lines["WRAA123"] == "WRAA123 462.650+ PL141.3 Springfield 1mi S (GMRS)"


def test_helpers():
    assert H.fmt_freq(146.94) == "146.940" and H.fmt_freq(462.575) == "462.575" and H.fmt_freq(147.1125) == "147.1125"
    assert H.fmt_tone("") == "no tone" and H.fmt_tone("CSQ") == "no tone" and H.fmt_tone("77") == "PL77.0"
    assert H.band_of(146.52) == "2m" and H.band_of(446.0) == "70cm" and H.band_of(462.6, True) == "GMRS"
    assert H.parse_repeater(rpt("N0X", "146.52", "146.52", 1, 1, status="Unknown")) is None
    assert H.parse_repeater(rpt("N0X", "146.52", "0", "", 1)) is None  # no coordinates
    simplex = H.parse_repeater(rpt("N0X", "146.52", "146.52", 39.8, -89.65, FM_Analog="Yes"))
    assert H.fmt_repeater({**simplex, "dist": 0.3, "dir": ""}) == "N0X 146.520 no tone Springfield <1mi (FM)"


def test_state_cached_for_a_day():
    calls = []
    ask(serve(calls))
    ask(serve(calls), location="Springfield, IL")
    assert len(calls) == 2  # one ham + one GMRS fetch for the state
    H._rb_cache["US-17"] = (time.time() - 1, H._rb_cache["US-17"][1])  # expired
    ask(serve(calls))
    assert len(calls) == 4


def test_api_errors_become_tool_errors():
    with pytest.raises(T.ToolError, match="RepeaterBook error: token rejected"):
        ask(serve([], status=401))
    with pytest.raises(T.ToolError, match="RepeaterBook error: HTTP 502") as e:
        ask(serve([], status=502, body="<html><body>Bad gateway</body></html>"))
    assert "<html" not in str(e.value)
    with pytest.raises(T.ToolError, match="rate limited"):
        ask(serve([], status=429, body=json.dumps({"ok": False, "error_code": "rate_limited"})))
    with pytest.raises(T.ToolError, match="redirected"):
        ask(serve([], status=302, body=""))
    with pytest.raises(T.ToolError, match="unreadable"):
        ask(serve([], body="<html>maintenance</html>"))
    assert not H._rb_cache  # failures aren't cached


def test_outside_us_points_to_search(monkeypatch):
    async def abroad(client, place):
        return {"latitude": 51.5, "longitude": -0.1, "name": "London", "admin1": "England", "country_code": "GB"}
    monkeypatch.setattr(T, "geocode", abroad)
    calls = []
    with pytest.raises(T.ToolError, match="only covers US states.*web_search"):
        ask(serve(calls), location="London")
    assert calls == []


def test_registry_and_rules():
    assert set(H.TOPICS) == set(H.TOPIC_DESC) == set(H.TOPIC_HELP) and "repeaters" in H.TOPICS
    assert "repeaters" in T.DEFS["hamtools"]["parameters"]["properties"]["topic"]["enum"]
    assert "repeaters near a ZIP" in T.HELP["hamtools"]
    rules = tool_rules({"hamtools": True, "_ham": "N0CALL"}, 3)
    assert "topic=repeaters" in rules and "web_search instead" in rules
    assert "HF conditions, nearby repeaters" in rules
    f = field_index()
    assert f["hamtools.repeaterbook_contact"].default == "" and f["hamtools.repeater_radius_mi"].default == 25
    assert (f["hamtools.repeater_max"].min, f["hamtools.repeater_max"].max) == (5, 60)


def test_run_tool_passes_cfg(tmp_path, monkeypatch):
    from .test_profiles import _brain
    b, cfg = _brain(tmp_path)
    got = []

    async def fake(client, topic, location, ctx):
        got.append((topic, location, ctx["cfg"] is b.cfg))
        return "ok", {}
    monkeypatch.setattr(H, "hamtools", fake)
    asyncio.run(b.run_tool("hamtools", {"topic": "repeaters", "location": "62701"}, {"name": "#test"}))
    assert got == [("repeaters", "62701", True)]


def test_token_never_returned_by_settings(tmp_path, monkeypatch):
    from .test_web import auth, with_client

    async def fn(c, bot):
        r = await c.post("/api/secrets", headers=auth(), json={"repeaterbook_token": " app_sekrit_42 "})
        assert r.status == 200 and "app_sekrit_42" not in await r.text()
        assert bot.cfg.secrets.get("repeaterbook_token") == "app_sekrit_42"
        body = await (await c.get("/api/settings", headers=auth())).text()
        assert "app_sekrit_42" not in body and json.loads(body)["secrets"]["repeaterbook_token"] is True
        await c.post("/api/secrets", headers=auth(), json={"repeaterbook_token": None})
        s = await (await c.get("/api/settings", headers=auth())).json()
        assert s["secrets"]["repeaterbook_token"] is False
        r = await c.post("/api/settings", headers=auth(), json={"values": {"hamtools.repeater_radius_mi": 500}})
        assert r.status == 400
    with_client(tmp_path, monkeypatch, fn)


def test_fresh_skips_the_cache():
    calls = []
    ask(serve(calls))
    ask(serve(calls))
    assert len(calls) == 2  # cached: one state fetch (ham + gmrs)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve(calls))) as c:
            return await H.hamtools(c, "repeaters", "62701", {"cfg": Cfg(), "fresh": True})
    asyncio.run(go())
    assert len(calls) == 4


def test_web_test_button(tmp_path, monkeypatch):
    from .test_web import auth, with_client
    seen = {}

    async def fake_repeaters(client, place, ctx):
        seen.update(place=place, fresh=ctx.get("fresh"))
        if place == "nowhere":
            raise T.ToolError("RepeaterBook error: token rejected")
        return "3 repeaters within 25 mi of Springfield, Illinois.\nN0AAA 146.940- PL100.0\nN0BBB x", {"count": 3}
    monkeypatch.setattr(H, "repeaters", fake_repeaters)

    async def fn(c, bot):
        assert (await c.post("/api/test_repeaterbook", json={})).status == 401
        r = await (await c.post("/api/test_repeaterbook", headers=auth(), json={"place": "62701"})).json()
        assert r["ok"] and r["count"] == 3 and r["text"].startswith("3 repeaters") and r["sample"][0].startswith("N0AAA")
        assert seen == {"place": "62701", "fresh": True}
        r = await (await c.post("/api/test_repeaterbook", headers=auth(), json={"place": "nowhere"})).json()
        assert not r["ok"] and "token rejected" in r["error"]
    with_client(tmp_path, monkeypatch, fn)
