"""hamtools: HF conditions from HamQSL + NOAA SWPC, topic dispatch, gating, prompt rules for hams."""
import asyncio
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import hamtools as H
from app import tools as T
from app.brain import tool_rules
from app.history import Msg

SOLAR_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<solar>
\t<solardata>
\t\t<updated> 29 Nov 2026 0138 GMT</updated>
\t\t<solarflux>101</solarflux>
\t\t<aindex> 22</aindex>
\t\t<kindex> 3</kindex>
\t\t<xray>B3.5</xray>
\t\t<sunspots>48</sunspots>
\t\t<calculatedconditions>
\t\t\t<band name="80m-40m" time="day">Poor</band>
\t\t\t<band name="30m-20m" time="day">Good</band>
\t\t\t<band name="17m-15m" time="day">Good</band>
\t\t\t<band name="12m-10m" time="day">Poor</band>
\t\t\t<band name="80m-40m" time="night">Good</band>
\t\t\t<band name="30m-20m" time="night">Fair</band>
\t\t\t<band name="17m-15m" time="night">Fair</band>
\t\t\t<band name="12m-10m" time="night">Poor</band>
\t\t</calculatedconditions>
\t\t<geomagfield>UNSETTLD</geomagfield>
\t\t<signalnoise>S2-S3</signalnoise>
\t</solardata>
</solar>"""
SWPC_K = [{"time_tag": "2026-11-29T01:32:00", "kp_index": 1, "estimated_kp": 1.33, "kp": "1P"},
          {"time_tag": "2026-11-29T01:33:00", "kp_index": 1, "estimated_kp": 1.33, "kp": "1P"}]
TZ = timezone(timedelta(hours=-5))
NOON, MIDNIGHT = datetime(2026, 11, 29, 12, 0, tzinfo=TZ), datetime(2026, 11, 29, 23, 30, tzinfo=TZ)


@pytest.fixture(autouse=True)
def fresh_cache():
    H._hf_cache.clear()
    yield
    H._hf_cache.clear()


def run(coro):
    return asyncio.run(coro)


def serve(hamqsl=True, swpc=True, calls=None):
    calls = calls if calls is not None else []

    def handler(req):
        calls.append(req.url.host)
        if "hamqsl" in req.url.host:
            return httpx.Response(200, text=SOLAR_XML) if hamqsl else httpx.Response(503)
        return httpx.Response(200, json=SWPC_K) if swpc else httpx.Response(500)
    return handler


def hf(handler, now=NOON, topic="hf"):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await H.hamtools(c, topic, "", {"now": now})
    return run(go())


def test_parse_hamqsl_sample():
    d = H.parse_hamqsl(SOLAR_XML)
    assert d["sfi"] == 101 and d["sunspots"] == 48 and d["a"] == 22 and d["k"] == 3 and d["xray"] == "B3.5"
    assert d["geomag"] == "UNSETTLD" and d["noise"] == "S2-S3" and d["updated"] == "29 Nov 2026 0138 GMT"
    assert d["bands"]["day"]["30m-20m"] == "Good" and d["bands"]["night"]["12m-10m"] == "Poor"
    with pytest.raises(T.ToolError):
        H.parse_hamqsl("<html>oops")


def test_parse_swpc_formats():
    assert H.parse_swpc_k(SWPC_K) == (1.33, "2026-11-29T01:33:00")
    table = [["time_tag", "Kp", "a_running"], ["2026-11-28 18:00:00", "4.67", "39"]]
    assert H.parse_swpc_k(table) == (4.67, "2026-11-28 18:00:00")
    assert H.parse_swpc_k({}) is None and H.parse_swpc_k([]) is None


def test_best_now_follows_local_day_or_night():
    text, meta = hf(serve(), NOON)
    first = text.split("\n")[0]
    assert first == "Best now (day): 30m-20m, 17m-15m." and meta["period"] == "day"
    H._hf_cache.clear()
    text, meta = hf(serve(), MIDNIGHT)
    assert text.startswith("Best now (night): 80m-40m.") and meta["period"] == "night"
    assert "Day: 80m-40m poor, 30m-20m good" in text and "Night: 80m-40m good, 30m-20m fair" in text
    assert "SFI 101, sunspots 48, K 1 (quiet), A 22, X-ray B3.5, noise S2-S3, geomag unsettled." in text


def test_swpc_k_overrides_hamqsl():
    text, meta = hf(serve())
    assert meta["k"] == 1.33 and meta["k_hamqsl"] == 3 and meta["k_swpc"] == 1.33 and meta["sfi"] == 101
    assert "K 1 (quiet)" in text and "K from NOAA SWPC 2026-11-29 01:33 UTC" in text


def test_one_source_down_uses_the_other():
    text, meta = hf(serve(swpc=False))
    assert meta["k"] == 3 and "K 3 (unsettled)" in text and "NOAA unavailable" in text
    assert meta["errors"] == ["NOAA"]
    H._hf_cache.clear()
    text, meta = hf(serve(hamqsl=False))
    assert "Band ratings unavailable" in text and "K 1 (quiet)" in text and "HamQSL unavailable" in text
    assert meta["sfi"] is None and meta["k"] == 1.33
    H._hf_cache.clear()
    with pytest.raises(T.ToolError, match="unavailable"):
        hf(serve(hamqsl=False, swpc=False))
    assert not H._hf_cache  # failures aren't cached


def test_cache_prevents_refetch():
    calls = []
    hf(serve(calls=calls))
    assert len(calls) == 2
    text, _ = hf(serve(calls=calls), MIDNIGHT)
    assert len(calls) == 2 and text.startswith("Best now (night)")  # cached data, period still from the clock
    H._hf_cache["hf"] = (time.time() - 1, H._hf_cache["hf"][1])  # expired
    hf(serve(calls=calls))
    assert len(calls) == 4


def test_partial_result_cached_briefly():
    hf(serve(swpc=False))
    assert H._hf_cache["hf"][0] - time.time() <= H.HF_PARTIAL_CACHE_S + 1


def test_unknown_topic():
    with pytest.raises(T.ToolError, match="available: hf"):
        hf(serve(), topic="satellites")


def test_gating_def_and_help():
    assert "hamtools" in T.enabled_tools({"hamtools": True})
    assert "hamtools" not in T.enabled_tools({"hamtools": False}) and T.enabled_tools({}) == []
    d = T.DEFS["hamtools"]
    assert d["parameters"]["properties"]["topic"]["enum"] == list(H.TOPICS)
    assert d["parameters"]["required"] == ["topic", "location"]
    assert all(t in d["description"] for t in H.TOPICS)
    assert set(H.TOPICS) == set(H.TOPIC_DESC) == set(H.TOPIC_HELP)
    assert "HF band" in T.HELP["hamtools"]
    assert "Ham radio tools: HF band" in T.capabilities({"hamtools": True})[0]
    assert T.summarize_args("hamtools", {"topic": "hf", "location": ""}) == "hf"
    from app.schema import CHANNEL_FIELDS, DIRECT_FIELDS
    for fields in (CHANNEL_FIELDS, DIRECT_FIELDS):
        f = next(f for f in fields if f.key == "hamtools")
        assert f.type == "bool" and f.default is True


def test_ham_rule_only_for_hams():
    rules = tool_rules({"hamtools": True, "_ham": "N0CALL"}, 3)
    assert "call hamtools with topic=hf" in rules and "licensed ham (callsign N0CALL)" in rules
    rules = tool_rules({"hamtools": True}, 3)
    assert "call hamtools with topic=hf" in rules and "licensed ham" not in rules
    assert "licensed ham" not in tool_rules({"hamtools": False, "_ham": "N0CALL"}, 3)


def test_build_prompts_sets_ham_from_sender(tmp_path):
    from .test_profiles import _brain
    b, cfg = _brain(tmp_path)
    ch = {**cfg.channels()[0], "hamtools": True}
    msgs = [Msg(1, ch["name"], time.time(), "N0CALL-SW99", "how's 20m?", False)]
    system, _ = b.build_prompts("You are {bot_name}.", {**ch, "_sender": "N0CALL-SW99"}, msgs)
    assert "licensed ham (callsign N0CALL)" in system
    system, _ = b.build_prompts("You are {bot_name}.", {**ch, "_sender": "Alice"}, msgs)
    assert "licensed ham" not in system and "hamtools" in system


def test_run_tool_dispatches(tmp_path, monkeypatch):
    from .test_profiles import _brain
    b, _ = _brain(tmp_path)
    got = []

    async def fake(client, topic, location, ctx):
        got.append((client is b.client, topic, location, ctx["channel"].get("name")))
        return "ok", {}
    monkeypatch.setattr(H, "hamtools", fake)
    ch = {"name": "#test", "profiles": True, "_profile": {"name": "Alice", "location": "Springfield, IL"}}
    run(b.run_tool("hamtools", {"topic": "hf", "location": ""}, ch))
    run(b.run_tool("hamtools", {"topic": "hf", "location": "62701"}, ch))
    assert got == [(True, "hf", "Springfield, IL", "#test"), (True, "hf", "62701", "#test")]
