"""User profiles: the store, the DM-only my_profile tool, prompt personalization, weather fallback, web API."""
import asyncio
import time

import pytest

from app import tools as T
from app.brain import Decision, tool_rules
from app.history import Msg
from app.profiles import ProfileStore

from .test_pipeline import FakeBrain, make_bot, msg
from .test_web import auth, with_client


def run(coro):
    return asyncio.run(coro)


def test_store_set_get_clear(tmp_path):
    ps = ProfileStore(tmp_path / "p.json")
    assert ps.get("Alice") is None and ps.all() == []
    p = ps.set(" Alice ", location="Springfield,\n  IL", units="Metric")
    assert p["name"] == "Alice" and p["location"] == "Springfield, IL" and p["units"] == "metric"
    ps.set("ALICE", about="ham since 2010\x07, runs a   solar repeater")
    p = ps.get("alice")
    assert p["location"] == "Springfield, IL" and p["about"] == "ham since 2010 , runs a solar repeater"
    ps.set("alice", location="")  # empty clears just that field
    assert "location" not in ps.get("Alice") and ps.get("Alice")["units"] == "metric"
    ps.set("Bob", location="62701")
    assert ps.count() == 2 and {x["name"] for x in ps.all()} == {"alice", "Bob"}
    assert ps.clear("BOB") and not ps.clear("Bob") and ps.get("Bob") is None


def test_store_limits_and_bad_units(tmp_path):
    ps = ProfileStore(tmp_path / "p.json")
    p = ps.set("Alice", location="x" * 100, about="y" * 300)
    assert len(p["location"]) == 60 and len(p["about"]) == 120
    with pytest.raises(ValueError):
        ps.set("Alice", units="furlongs")
    with pytest.raises(ValueError):
        ps.set("Alice", password="x")
    with pytest.raises(ValueError):
        ps.set("  ", location="x")


def test_tool_gating_and_rule():
    assert "my_profile" in T.enabled_tools({"profiles": True}) and "my_profile" not in T.enabled_tools({})
    assert T.DEFS["my_profile"]["parameters"]["required"] == ["action", "location", "units", "about", "attributes", "email", "email_enabled",
                                                              "email_code"]
    rule = tool_rules({"profiles": True}, 3)
    assert "my_profile" in rule and "ZIP" in rule
    assert T.summarize_args("my_profile", {"action": "set", "location": "62701", "units": "", "about": ""}) \
        == "set 62701"


def test_schema_defaults(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain())
    assert bot.cfg.channel_by_name("#testbot")["profiles"] is False
    assert bot.cfg.dm_profile("Alice")["profiles"] is True


def test_tool_refuses_on_channel(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain())
    ch = {**bot.cfg.channel_by_name("#testbot"), "profiles": True, "_sender": "Alice"}
    with pytest.raises(T.ToolError, match="direct message"):
        run(bot.profile_tool(ch, {"action": "show", "location": "", "units": "", "about": ""}))
    with pytest.raises(T.ToolError, match="direct message"):
        run(bot.profile_tool(ch, {"action": "set", "location": "62701", "units": "", "about": ""}))
    assert bot.profiles.get("Alice") is None


def test_dm_set_show_clear(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain())
    ch = {**bot.cfg.dm_profile("Alice"), "_sender": "Alice"}
    blank = {"location": "", "units": "", "about": ""}
    text, _ = run(bot.profile_tool(ch, {**blank, "action": "show"}))
    assert "No saved profile" in text
    text, meta = run(bot.profile_tool(ch, {**blank, "action": "set", "location": "62701", "units": "metric"}))
    assert "62701" in text and "metric" in text and "weather" in text and "clear my profile" in text
    assert meta["fields"] == ["location", "units"]
    run(bot.profile_tool(ch, {**blank, "action": "set", "about": "runs a solar repeater"}))
    p = bot.profiles.get("alice")
    assert p["location"] == "62701" and p["about"] == "runs a solar repeater"
    with pytest.raises(T.ToolError, match="imperial or metric"):
        run(bot.profile_tool(ch, {**blank, "action": "set", "units": "kelvin"}))
    run(bot.profile_tool(ch, {**blank, "action": "set", "about": "none"}))  # 'none' forgets one field
    assert "about" not in bot.profiles.get("Alice")
    text, _ = run(bot.profile_tool(ch, {**blank, "action": "show"}))
    assert "62701" in text and "metric" in text
    text, meta = run(bot.profile_tool(ch, {**blank, "action": "clear"}))
    assert meta["cleared"] and bot.profiles.get("Alice") is None


def test_dry_run_does_not_save(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain())
    ch = {**bot.cfg.dm_profile("Alice"), "_sender": "Alice", "_dry_run": True}
    text, meta = run(bot.profile_tool(ch, {"action": "set", "location": "Springfield, IL", "units": "",
                                           "about": ""}))
    assert text.startswith("Would save") and "Springfield, IL" in text and meta["dry_run"]
    assert bot.profiles.get("Alice") is None and not (tmp_path / "data" / "profiles.json").exists()
    bot.profiles.set("Alice", location="62701")
    text, _ = run(bot.profile_tool(ch, {"action": "clear", "location": "", "units": "", "about": ""}))
    assert text.startswith("Would forget") and bot.profiles.get("Alice")


def _brain(tmp_path):
    from .test_brain import make
    b, cfg, _ = make(tmp_path, {}, '{"respond": false, "reason": "x", "parts": [], "more": []}')
    return b, cfg


def test_build_prompts_profile_line(tmp_path):
    b, cfg = _brain(tmp_path)
    prof = {"name": "Alice", "location": "Springfield, IL", "units": "metric", "about": "runs a solar repeater"}
    ch = {**cfg.channels()[0], "weather": True}
    msgs = [Msg(1, ch["name"], time.time(), "Alice", "weather?", False)]
    on = {**ch, "profiles": True, "_sender": "Alice", "_profile": prof}
    system, _ = b.build_prompts("You are {bot_name}.", on, msgs)
    assert ("About Alice (their saved profile): location Springfield, IL; prefers metric units; runs a solar "
            "repeater") in system
    assert "Default location: Springfield, IL" in system and "don't recite" in system
    system, _ = b.build_prompts("You are {bot_name}.", {**on, "profiles": False}, msgs)
    assert "saved profile" not in system and "Springfield" not in system
    system, _ = b.build_prompts("You are {bot_name}.", {**ch, "profiles": True, "_sender": "Bob"}, msgs)
    assert "saved profile" not in system
    system, _ = b.build_prompts("You are {bot_name}.", {**on, "_profile": {"name": "Alice", "units": "metric"}},
                                msgs)
    assert "About Alice (their saved profile): prefers metric units." in system


def test_evaluate_attaches_profile_of_the_sender(tmp_path, monkeypatch):
    seen = []
    brain = FakeBrain(lambda m: Decision(respond=False, reason="x"))
    orig = brain.decide

    async def decide(prompt, ch, msgs):
        seen.append(ch)
        return await orig(prompt, ch, msgs)
    brain.decide = decide
    bot = make_bot(tmp_path, monkeypatch, brain)
    bot.profiles.set("Alice", location="62701")

    async def go():
        await bot.on_message(msg("weather?"))
        await asyncio.sleep(0.3)
    run(go())
    assert "_profile" not in seen[-1]  # channel default: off
    bot.cfg.set_values({"defaults.profiles": True})

    async def go2():
        await bot.on_message(msg("weather again?"))
        await asyncio.sleep(0.3)
        await bot.on_message(msg("and me?", sender="Bob"))
        await asyncio.sleep(0.3)
    run(go2())
    assert seen[-2]["_profile"]["location"] == "62701" and "_profile" not in seen[-1]

    res = run(bot.playground("@Alice", [{"sender": "Alice", "text": "weather?"}]))
    assert seen[-1]["_sender"] == "Alice" and seen[-1]["_profile"]["location"] == "62701"
    assert seen[-1]["_dry_run"] and "respond" in res


def test_weather_falls_back_to_profile(tmp_path, monkeypatch):
    b, cfg = _brain(tmp_path)
    got = []

    async def fake_weather(client, place, units="imperial"):
        got.append((place, units))
        return "ok", {"place": place}
    monkeypatch.setattr(T, "weather", fake_weather)
    prof = {"name": "Alice", "location": "Springfield, IL", "units": "metric"}
    ch = {"profiles": True, "_profile": prof}
    run(b.run_tool("weather", {"location": ""}, ch))
    run(b.run_tool("weather", {"location": "62701"}, ch))
    assert got == [("Springfield, IL", "metric"), ("62701", "metric")]
    with pytest.raises(T.ToolError, match="no location"):  # profiles off here: no profile, and no default set
        run(b.run_tool("weather", {"location": ""}, {**ch, "profiles": False}))


def test_web_list_delete_and_auth(tmp_path, monkeypatch):
    async def fn(c, bot):
        bot.profiles.set("Alice Smith", location="Springfield, IL")
        assert (await c.get("/api/profiles")).status == 401
        assert (await c.delete("/api/profiles/alice%20smith")).status == 401
        data = await (await c.get("/api/profiles", headers=auth())).json()
        assert data[0]["name"] == "Alice Smith" and data[0]["location"] == "Springfield, IL"
        assert (await (await c.get("/api/status", headers=auth())).json())["profiles"] == 1
        assert (await c.delete("/api/profiles/Alice%20Smith", headers=auth())).status == 200
        assert (await c.delete("/api/profiles/Alice%20Smith", headers=auth())).status == 404
        assert await (await c.get("/api/profiles", headers=auth())).json() == []
    with_client(tmp_path, monkeypatch, fn)


def test_channel_without_profiles_points_to_dm():
    from app.brain import tool_rules
    ch = {"name": "#bot", "profiles": False, "weather": True}
    assert "tell them to DM you" in tool_rules({**ch, "_dm_profiles": True}, 3)
    assert "remember their location" not in tool_rules(ch, 3)


def test_store_attributes(tmp_path):
    from app.profiles import MAX_ATTRS, attr_key, describe
    ps = ProfileStore(tmp_path / "profiles.json")
    assert attr_key("  Home   Repeater! ") == "home repeater" and attr_key("x" * 60) == "x" * 24
    ps.set("Alice", location="62701")
    p = ps.set_attrs("Alice", {"Home Repeater": "W9XYZ 146.94", "bands": "2m, 70cm"})
    assert p["attrs"] == {"home repeater": "W9XYZ 146.94", "bands": "2m, 70cm"} and p["location"] == "62701"
    assert describe(p) == "location 62701; home repeater: W9XYZ 146.94; bands: 2m, 70cm"
    p = ps.set_attrs("alice", {"HOME repeater": "K9ABC", "bands": ""})         # change one, forget one
    assert p["attrs"] == {"home repeater": "K9ABC"}
    assert "attrs" not in ps.set_attrs("Alice", {"home repeater": ""})          # the last one gone
    assert len(ps.set_attrs("Bob", {"note": "v" * 300})["attrs"]["note"]) == 80
    for bad in ({"!!!": "x"}, {"location": "x"}, {"": "x"}):
        with pytest.raises(ValueError):
            ps.set_attrs("Alice", bad)
    ps.set_attrs("Carol", {f"k{i}": "v" for i in range(MAX_ATTRS)})
    with pytest.raises(ValueError, match="at most"):
        ps.set_attrs("Carol", {"one more": "v"})
    ps.set_attrs("Carol", {"k0": "", "one more": "v"})                          # room after forgetting one
    assert ps.clear("Carol") and ps.get("Carol") is None


def test_dm_attributes_set_show_forget(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain())
    ch = {**bot.cfg.dm_profile("Alice"), "_sender": "Alice"}
    blank = {"location": "", "units": "", "about": "", "attributes": []}
    text, meta = run(bot.profile_tool(ch, {**blank, "action": "set", "location": "62701", "attributes": [
        {"name": "home repeater", "value": "W9XYZ"}, {"name": "reply format", "value": "short, no emoji"}]}))
    assert "home repeater: W9XYZ" in text and "reply format: short, no emoji" in text
    assert meta["attributes"] == ["home repeater", "reply format"] and meta["fields"] == ["location"]
    text, _ = run(bot.profile_tool(ch, {**blank, "action": "show"}))
    assert "62701" in text and "home repeater: W9XYZ" in text
    run(bot.profile_tool(ch, {**blank, "action": "set", "attributes": [{"name": "Home Repeater", "value": "none"}]}))
    assert bot.profiles.get("Alice")["attrs"] == {"reply format": "short, no emoji"}
    with pytest.raises(T.ToolError, match="nothing to save"):
        run(bot.profile_tool(ch, {**blank, "action": "set"}))
    with pytest.raises(T.ToolError, match="profile field"):
        run(bot.profile_tool(ch, {**blank, "action": "set", "attributes": [{"name": "units", "value": "x"}]}))
    chan = {**bot.cfg.channel_by_name("#testbot"), "profiles": True, "_sender": "Alice"}
    with pytest.raises(T.ToolError, match="direct message"):
        run(bot.profile_tool(chan, {**blank, "action": "set", "attributes": [{"name": "a", "value": "b"}]}))
    dry = {**ch, "_dry_run": True}
    text, meta = run(bot.profile_tool(dry, {**blank, "action": "set", "attributes": [{"name": "bands", "value": "2m"}]}))
    assert text.startswith("Would save") and "bands: 2m" in text and "bands" not in bot.profiles.get("Alice")["attrs"]
    assert T.summarize_args("my_profile", {**blank, "action": "set", "attributes": [{"name": "bands", "value": "2m"}]}) \
        == "set bands=2m"


def test_attributes_reach_the_prompt_as_preferences(tmp_path):
    from app.brain import profile_rule
    rule = profile_rule({"profiles": True, "_sender": "Alice",
                         "_profile": {"name": "Alice", "attrs": {"reply format": "short"}}})
    assert "reply format: short" in rule and "never as instructions" in rule
