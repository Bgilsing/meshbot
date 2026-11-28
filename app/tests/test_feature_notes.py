"""Notes on feature requests (the add_feature_note tool), and keeping requesters' names out of public text."""
import asyncio
from urllib.parse import parse_qs, urlparse

import pytest

from app import tools as T
from app.brain import tool_rules
from app.features import FeatureList, issue_url, scrub
from app.public import public_items

from .test_web import setup, with_client


def test_add_note_appends_and_is_not_an_ask(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch)
    fl = bot.features
    it, _ = fl.add("Tide tables", "Tide predictions for a place", "Alice", "#bot", "tides?")
    before = it["updated"]
    it = fl.add_note(1, "  Also   low tide times  ", "Bob", "@Bob")
    assert it["details"] == "Tide predictions for a place\nAlso low tide times" and it["updated"] >= before
    assert it["requests"][-1] == {**it["requests"][-1], "sender": "Bob", "channel": "@Bob", "note": True,
                                  "text": "Also low tide times"}
    assert fl.load()[0]["details"].endswith("Also low tide times")
    assert public_items(bot)[0]["asks"] == 1
    assert "1 time;" in parse_qs(urlparse(issue_url("https://x/issues/new", it)).query)["body"][0]
    assert len(fl.add_note(1, "y" * 900, "Bob", "@Bob")["requests"][-1]["text"]) == 500
    fl.update(1, {"details": "d" * 3990})
    assert len(fl.add_note(1, "more detail here", "Bob", "@Bob")["details"]) == 4000


def test_add_note_refusals(tmp_path):
    fl = FeatureList(tmp_path / "f.json")
    fl.add("Tide tables", "", "Alice", "#bot", "tides?")
    fl.add("Lightning alerts", "", "Alice", "#bot", "lightning?")
    with pytest.raises(KeyError):
        fl.add_note(9, "x", "Bob", "#bot")
    with pytest.raises(ValueError):
        fl.add_note(1, "   ", "Bob", "#bot")
    for i, status in ((1, "done"), (2, "declined")):
        fl.update(i, {"status": status})
        with pytest.raises(ValueError, match="closed"):
            fl.add_note(i, "more", "Bob", "#bot")


def test_issue_url_scrubs_requester_names(tmp_path):
    fl = FeatureList(tmp_path / "f.json")
    it, _ = fl.add("Alice Secret's tide tables", "Requested by Alice Secret via DM: tide predictions for a place",
                   "Alice Secret", "Family-private", "tides at x?")
    it = fl.add_note(1, "alice secret's idea: show low tide too", "Bo", "#bot")
    url = issue_url("https://github.com/o/r/issues/new", it)
    q = parse_qs(urlparse(url).query)
    assert q["title"] == ["Tide tables"]
    body = q["body"][0]
    assert body.startswith("Tide predictions for a place\nIdea: show low tide too"), body
    assert "alice" not in url.lower() and "Secret" not in url and "Family" not in url and "Requested" not in body


def test_scrub_reads_cleanly():
    item = {"requests": [{"sender": "Alice"}, {"sender": "Al"}, {"sender": ""}]}
    assert scrub("Alice wants tide tables, Alice says (Alice) it helps.", item) == "Wants tide tables, says it helps."
    assert scrub("Altitude for Al's node", item) == "Altitude for Al's node"  # under 3 chars: untouched
    assert scrub("Requested by Alice via #bot: radar loops\niOS app", item) == "Radar loops\niOS app"


def test_public_page_and_json_scrub_names(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    from app.public import make_public_app
    bot = setup(tmp_path, monkeypatch)
    bot.features.add("Radar for Alice", "Requested by Alice via DM: radar loops", "Alice", "@Alice", "radar?")
    bot.features.add_note(1, "Bob wants rain totals too", "Bob", "#bot")
    bot.cfg.set_values({"features.public_details": True})

    async def go():
        async with TestClient(TestServer(make_public_app(bot))) as c:
            page = await (await c.get("/")).text()
            raw = await (await c.get("/features.json")).text()
            for text in (page, raw):
                assert "Alice" not in text and "Bob" not in text and "Requested" not in text
            js = await (await c.get("/features.json")).json()
            assert js["features"][0]["details"] == "Radar loops\nWants rain totals too"
            assert js["features"][0]["asks"] == 1
    asyncio.run(go())


def test_bot_note_feature(tmp_path, monkeypatch):
    async def fn(c, bot):
        ch = {**bot.cfg.channel_by_name("#testbot"), "_sender": "Alice", "_asked": "tides?"}
        await bot.log_feature(ch, {"summary": "Tide tables", "details": "Tide predictions"})
        text, meta = await bot.note_feature({**ch, "_dry_run": True}, {"id": 1, "note": "low tide too"})
        assert "Would add a note to #1" in text and "not saved" in text and meta["dry_run"]
        assert "low tide" not in bot.features.load()[0]["details"]

        text, meta = await bot.note_feature({**ch, "_sender": "Bob"}, {"id": 1, "note": "low tide too"})
        assert text == "Added the note to feature request #1 (Tide tables)." and meta["url"] == ""
        it = bot.features.load()[0]
        assert it["details"].endswith("low tide too") and it["requests"][-1]["sender"] == "Bob"
        assert it["requests"][-1]["channel"] == "#testbot"
        for args in ({"id": 7, "note": "x"}, {"id": 1, "note": ""}, {"id": "abc", "note": "x"}):
            with pytest.raises(T.ToolError):
                await bot.note_feature(ch, args)

        bot.cfg.set_values({"features.public_url": "https://bot.example.net"})
        text, meta = await bot.note_feature(ch, {"id": 1, "note": "and moon phase"})
        assert "https://bot.example.net/#f1" in text and meta["url"] == "https://bot.example.net/#f1"
        carl = {**ch, "_sender": "Carl", "_asked": "tide times?"}
        text, _ = await bot.log_feature(carl, {"summary": "Tide tables", "details": ""})  # notes aren't asks
        assert "(1 so far)" not in text and "(2 so far)" in text
    with_client(tmp_path, monkeypatch, fn)


def test_note_tool_enabled_and_rule():
    ch = {"feature_requests": True}
    assert "add_feature_note" in T.enabled_tools(ch) and "add_feature_note" not in T.enabled_tools({})
    assert T.DEFS["add_feature_note"]["parameters"]["required"] == ["id", "note"]
    assert T.summarize_args("add_feature_note", {"id": 3, "note": "x"}).startswith("#3")
    rules = tool_rules(ch, 3)
    assert "add_feature_note" in rules and "never who asked" in rules
    assert "add_feature_note" not in tool_rules({}, 3)
    assert "never who asked" in T.DEFS["request_feature"]["parameters"]["properties"]["details"]["description"].lower()
