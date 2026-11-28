"""Feature requests: the store, the model tool, and the web API."""
import asyncio
from urllib.parse import parse_qs, urlparse

import pytest

from app import tools as T
from app.brain import Decision, tool_rules
from app.features import FeatureList, issue_url, similar

from .test_web import auth, with_client


def test_add_dedupes_open_requests(tmp_path):
    fl = FeatureList(tmp_path / "f.json")
    a, new = fl.add("Lightning strike alerts", "Blitzortung data near a node", "Alice", "#bot", "any lightning?")
    assert new and a["id"] == 1 and a["status"] == "new"
    b, new = fl.add("Lightning strike alerts nearby", "", "Bob", "@Bob", "lightning near me?")
    assert not new and b["id"] == 1 and len(b["requests"]) == 2
    c, new = fl.add("Tide tables", "", "Bob", "#bot", "tides?")
    assert new and c["id"] == 2
    fl.update(1, {"status": "done"})
    d, new = fl.add("Lightning strike alerts", "", "Carl", "#bot", "lightning?")
    assert new and d["id"] == 3  # closed items don't swallow new asks
    assert fl.open_count() == 2
    with pytest.raises(ValueError):
        fl.update(2, {"status": "bogus"})
    fl.delete(2)
    assert [i["id"] for i in fl.load()] == [1, 3]


def test_similar():
    assert similar("Show APRS positions", "APRS positions on the map")
    assert not similar("Tide tables", "Lightning alerts")


def test_issue_url_has_no_names_or_channels(tmp_path):
    fl = FeatureList(tmp_path / "f.json")
    it, _ = fl.add("Tide tables", "Tide predictions for a place", "Alice Secret", "Family-private", "tides at x?")
    url = issue_url("https://github.com/o/r/issues/new", it)
    q = parse_qs(urlparse(url).query)
    assert q["title"] == ["Tide tables"] and "Tide predictions" in q["body"][0] and "1 time" in q["body"][0]
    assert "Alice" not in url and "Family" not in url and "tides at x" not in url


def test_tool_enabled_and_rule():
    ch = {"feature_requests": True}
    assert "request_feature" in T.enabled_tools(ch) and "request_feature" not in T.enabled_tools({})
    assert "request_feature once" in tool_rules(ch, 3)


def test_bot_logs_request_with_sender(tmp_path, monkeypatch):
    async def fn(c, bot):
        ch = {**bot.cfg.channel_by_name("#testbot"), "_sender": "Alice", "_asked": "lightning near me?"}
        text, meta = await bot.log_feature(ch, {"summary": "Lightning alerts", "details": "Blitzortung"})
        assert "#1" in text and meta["new"]
        text, _ = await bot.log_feature({**ch, "_dry_run": True}, {"summary": "Something else"})
        assert "not saved" in text
        items = bot.features.load()
        assert len(items) == 1 and items[0]["requests"][0]["sender"] == "Alice"
        assert items[0]["requests"][0]["channel"] == "#testbot"

        r = await c.get("/api/features", headers=auth())
        data = await r.json()
        assert data[0]["summary"] == "Lightning alerts" and "issues/new?" in data[0]["issue_url"]
        r = await c.patch("/api/features/1", json={"status": "approved", "notes": "good idea"}, headers=auth())
        assert (await r.json())["status"] == "approved"
        assert (await c.patch("/api/features/1", json={"status": "nope"}, headers=auth())).status == 400
        assert (await (await c.get("/api/status", headers=auth())).json())["features"]["new"] == 0
        assert (await c.delete("/api/features/1", headers=auth())).status == 200
        assert (await c.delete("/api/features/1", headers=auth())).status == 404
    with_client(tmp_path, monkeypatch, fn)


def test_evaluate_passes_the_asker_to_tools(tmp_path, monkeypatch):
    from .test_pipeline import FakeBrain, make_bot, msg
    seen = {}

    def reply(msgs):
        return Decision(respond=True, reason="q", parts=["ok"])
    brain = FakeBrain(reply)
    orig = brain.decide

    async def decide(prompt, ch, msgs):
        seen.update(ch)
        return await orig(prompt, ch, msgs)
    brain.decide = decide
    bot = make_bot(tmp_path, monkeypatch, brain)

    async def go():
        await bot.on_message(msg("can you show tides?"))
        await asyncio.sleep(0.3)
    asyncio.run(go())
    assert seen["_sender"] and seen["_asked"] == "can you show tides?"


def test_public_page_shows_no_private_data(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    from app.public import make_public_app
    from .test_web import setup
    bot = setup(tmp_path, monkeypatch)
    fl = bot.features
    fl.add("Tide tables", "Alice asked for tides at the pier", "Alice", "Family-private", "tides at the pier?")
    fl.add("Lightning alerts", "strikes near a node", "Bob", "#bot", "lightning?")
    fl.add("Spam idea", "", "Eve", "#bot", "junk")
    fl.add("Hidden one", "", "Eve", "#bot", "x")
    fl.add("<script>alert(1)</script> map", "", "Eve", "#bot", "x")
    fl.update(1, {"status": "approved", "notes": "secret admin note"})
    fl.update(3, {"status": "declined"})
    fl.update(4, {"public": False})

    async def go():
        async with TestClient(TestServer(make_public_app(bot))) as c:
            r = await c.get("/")
            page = await r.text()
            assert r.status == 200 and "Content-Security-Policy" in r.headers
            assert "Tide tables" in page and "Lightning alerts" in page and "Planned" in page
            for leak in ("Alice", "Bob", "Eve", "Family", "pier", "secret admin note", "Spam idea", "Hidden one",
                         "<script>"):
                assert leak not in page, leak
            assert "&lt;script&gt;" in page
            js = await (await c.get("/features.json")).json()
            assert {f["summary"] for f in js["features"]} == {"Tide tables", "Lightning alerts",
                                                              "<script>alert(1)</script> map"}
            assert all(set(f) == {"id", "summary", "status", "asks", "created", "updated"} for f in js["features"])
            assert (await c.get("/favicon.svg")).status == 200
            for path in ("/api/features", "/api/status", "/api/settings", "/static/app.js"):
                assert (await c.get(path)).status == 404
            assert (await c.post("/", data="x")).status == 405

            # details only when the admin turns them on, still without names or notes
            bot.cfg.set_values({"features.public_details": True})
            js = await (await c.get("/features.json")).json()
            tide = next(f for f in js["features"] if f["id"] == 1)
            assert tide["details"] == "Asked for tides at the pier"  # the admin's call, hence off by default
            assert "secret admin note" not in await (await c.get("/")).text()
    asyncio.run(go())


def test_public_url_shared_when_logging(tmp_path, monkeypatch):
    async def fn(c, bot):
        ch = {**bot.cfg.channel_by_name("#testbot"), "_sender": "Alice", "_asked": "tides?"}
        text, meta = await bot.log_feature(ch, {"summary": "Tide tables", "details": "x"})
        assert "http" not in text and meta["url"] == ""  # no URL set: never mentioned
        bot.cfg.set_values({"features.public_url": "https://bot.example.net/"})
        text, meta = await bot.log_feature(ch, {"summary": "Lightning alerts", "details": "x"})
        assert meta["url"] == "https://bot.example.net/#f2" and "https://bot.example.net/#f2" in text
        text, _ = await bot.log_feature(ch, {"summary": "Tide tables", "details": ""})  # an existing one
        assert "https://bot.example.net/#f1" in text
    with_client(tmp_path, monkeypatch, fn)


def test_rule_mentions_public_url():
    ch = {"feature_requests": True}
    assert "example" not in tool_rules(ch, 3)
    assert "https://bot.example.net/" in tool_rules({**ch, "_features_url": "https://bot.example.net"}, 3)
