"""Shared helpers: callsigns in node names, geocoding/distances, and the capability registry."""
import asyncio

from app import geo
from app import tools as T
from app.callsign import callsign_in


def test_callsign_in_node_names():
    assert callsign_in("N0CALL-SW99") == "N0CALL"
    assert callsign_in("W1AW Base") == "W1AW"
    assert callsign_in("Alice X1") is None
    assert callsign_in("Repeater 7 Solar") is None
    assert callsign_in("go4it") is None  # lower case: an ordinary word
    assert callsign_in("R2D2") is None and callsign_in("SW99") is None
    assert callsign_in("") is None and callsign_in(None) is None
    assert callsign_in("Bob 2E0ABC 🇬🇧") == "2E0ABC"


def test_distance_and_locate(monkeypatch):
    assert abs(geo.distance_mi((39.80, -89.65), (41.88, -87.63)) - 179) < 3  # Springfield IL -> Chicago
    calls = []

    async def fake_geocode(client, place):
        calls.append(place)
        return {"latitude": 39.8, "longitude": -89.65, "name": "Springfield", "admin1": "Illinois"}
    monkeypatch.setattr(T, "geocode", fake_geocode)
    geo._cache.clear()
    assert asyncio.run(geo.locate(None, "62701")) == (39.8, -89.65, "Springfield, Illinois")
    asyncio.run(geo.locate(None, " 62701 "))
    assert calls == ["62701"]  # cached


def test_every_tool_has_help():
    assert set(T.DEFS) <= set(T.HELP)
    caps = T.capabilities({"weather": True, "mesh_data": True, "web_search": True})
    assert len(caps) == 4 and any("Weather" in c for c in caps)


def test_model_health_says_where_each_model_is_used(tmp_path, monkeypatch):
    from .test_direct import make_bot
    from .test_pipeline import CFG, FakeBrain
    from app.brain import Brain
    chans = [dict(c) for c in CFG["channels"]]
    chans[0]["fallback_model"] = "old-fallback"                       # a leftover per-channel override
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), {
        "channels": chans, "llm": {**CFG.get("llm", {}), "model": "main", "fallback_model": "spare"},
        "direct": {"model": "dm-model"}})
    bot.brain = Brain(bot.cfg)
    by = {m["model"]: m for m in bot.model_health()}
    assert set(by) == {"main", "spare", "old-fallback", "dm-model"}
    name = chans[0]["name"]
    assert by["old-fallback"]["uses"] == [{"where": name, "role": "fallback", "own": True}]
    assert {"where": "Direct messages", "role": "primary", "own": True} in by["dm-model"]["uses"]
    assert {"where": name, "role": "primary", "own": False} in by["main"]["uses"]
    assert all(u["where"] != name for u in by["spare"]["uses"])
    assert {"where": "Direct messages", "role": "fallback", "own": False} in by["spare"]["uses"]
