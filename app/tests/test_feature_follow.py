"""Following feature requests: opt-in DMs when an admin changes a request's status (fake radio, no network)."""
import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import tools as T
from app.brain import tool_rules
from app.compress import blen
from app.features import FeatureList

from .test_direct import FakeMesh
from .test_web import auth, setup, with_client


class ContactMesh(FakeMesh):
    """FakeMesh that also knows a few contacts by name."""

    def __init__(self, contacts=None, ack=True):
        super().__init__(ack)
        self.contacts = contacts or {}

    async def contact_key(self, name):
        return next((k for n, k in self.contacts.items() if n.lower() == (name or "").lower()), None)


def live(bot, **extra):
    bot.cfg.set_values({"direct.mode": "live", "direct.part_gap_s": 0.01, **extra})


async def settle(bot):
    while bot.notify_tasks:
        await asyncio.gather(*list(bot.notify_tasks))


def test_follow_unfollow_dedupes(tmp_path):
    fl = FeatureList(tmp_path / "f.json")
    fl.add("Tide tables", "", "Alice", "#bot", "tides?")
    it = fl.follow(1, "Alice", "aa11")
    it = fl.follow(1, "alice", "aa22")  # same person, new key
    assert [(f["name"], f["key"]) for f in it["followers"]] == [("Alice", "aa22")]
    it = fl.follow(1, "Bob", "bb11")
    assert len(it["followers"]) == 2 and it["followers"][1]["since"]
    it = fl.unfollow(1, "ALICE")
    assert [f["name"] for f in it["followers"]] == ["Bob"]
    it = fl.unfollow(1, "Carol")  # not following: fine, unchanged
    assert [f["name"] for f in it["followers"]] == ["Bob"]
    assert [f["name"] for f in fl.load()[0]["followers"]] == ["Bob"]
    with pytest.raises(KeyError):
        fl.follow(9, "Alice", "aa11")
    with pytest.raises(KeyError):
        fl.unfollow(9, "Alice")


def test_mesh_contact_key_refreshes_once():
    from app.mesh import Mesh
    refreshed = []

    class Commands:
        async def get_contacts(self):
            refreshed.append(1)
            mc.known["Alice"] = {"adv_name": "Alice", "public_key": "a1" * 32}

    class MC:
        is_connected, commands, known = True, Commands(), {}

        def get_contact_by_name(self, name):
            return next((c for n, c in self.known.items() if n.lower() == name.lower()), None)

    mc = MC()
    mesh = Mesh(type("C", (), {"bot_name": "MeshBot"})(), None)
    mesh.mc = mc
    assert asyncio.run(mesh.contact_key("alice")) == "a1" * 32 and len(refreshed) == 1
    assert asyncio.run(mesh.contact_key("ALICE")) == "a1" * 32 and len(refreshed) == 1
    assert asyncio.run(mesh.contact_key("Bob")) is None and len(refreshed) == 2
    mc.is_connected = False
    assert asyncio.run(mesh.contact_key("Alice")) is None


def test_follow_refused_on_closed(tmp_path):
    fl = FeatureList(tmp_path / "f.json")
    fl.add("Tide tables", "", "Alice", "#bot", "tides?")
    fl.add("Lightning alerts", "", "Bob", "#bot", "lightning?")
    fl.update(1, {"status": "done"})
    fl.update(2, {"status": "declined"})
    for fid in (1, 2):
        with pytest.raises(ValueError):
            fl.follow(fid, "Alice", "aa11")


def test_tool_gating_and_rules():
    ch = {"feature_requests": True}
    assert "follow_feature" not in T.enabled_tools(ch)
    assert "follow_feature" not in T.enabled_tools({"_follow_features": True})
    on = {**ch, "_follow_features": True}
    assert "follow_feature" in T.enabled_tools(on) and T.DEFS["follow_feature"]["parameters"]["required"] == [
        "id", "follow"]
    assert "follow_feature" in tool_rules(on, 3) and "follow #N" in tool_rules(on, 3)
    assert "follow_feature" not in tool_rules(ch, 3)
    assert T.summarize_args("follow_feature", {"id": 3, "follow": False}) == "#3 unfollow"


def test_dm_follow_uses_dm_keys(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch)
    bot.mesh = ContactMesh()
    bot.features.add("Tide tables", "", "Alice", "#testbot", "tides?")
    bot.dm_keys["@Alice"] = "a1b2c3d4e5f6"
    ch = {**bot.cfg.dm_profile("Alice"), "_sender": "Alice"}
    text, meta = asyncio.run(bot.follow_feature(ch, {"id": 1, "follow": True}))
    assert text == "Alice will get a DM when #1 changes status (say 'unfollow #1' to stop)." and meta["follow"]
    assert bot.features.load()[0]["followers"][0]["key"] == "a1b2c3d4e5f6"
    text, meta = asyncio.run(bot.follow_feature(ch, {"id": 1, "follow": False}))
    assert "no longer" in text and meta["was_following"] and not bot.features.load()[0]["followers"]
    text, _ = asyncio.run(bot.follow_feature(ch, {"id": 1, "follow": False}))
    assert "wasn't following" in text
    with pytest.raises(T.ToolError):
        asyncio.run(bot.follow_feature(ch, {"id": 7, "follow": True}))
    bot.features.update(1, {"status": "done"})
    with pytest.raises(T.ToolError, match="Done"):
        asyncio.run(bot.follow_feature(ch, {"id": 1, "follow": True}))


def test_channel_follow_needs_a_contact(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch)
    bot.mesh = ContactMesh({"Bob": "bb" * 32})
    bot.features.add("Tide tables", "", "Alice", "#testbot", "tides?")
    ch = bot.cfg.channel_by_name("#testbot")
    with pytest.raises(T.ToolError, match="I can't DM Alice yet: DM me or send an advert first"):
        asyncio.run(bot.follow_feature({**ch, "_sender": "Alice"}, {"id": 1, "follow": True}))
    asyncio.run(bot.follow_feature({**ch, "_sender": "bob"}, {"id": 1, "follow": True}))
    assert bot.features.load()[0]["followers"] == [
        {"name": "bob", "key": "bb" * 32, "since": bot.features.load()[0]["followers"][0]["since"]}]


def test_dry_run_saves_nothing(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch)
    bot.mesh = ContactMesh()
    bot.features.add("Tide tables", "", "Alice", "#testbot", "tides?")
    ch = {**bot.cfg.channel_by_name("#testbot"), "_sender": "Alice", "_dry_run": True}
    text, meta = asyncio.run(bot.follow_feature(ch, {"id": 1, "follow": True}))
    assert text.startswith("Would") and meta["dry_run"]
    assert "followers" not in bot.features.load()[0]


def test_tool_refuses_when_notifications_off(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch)
    bot.features.add("Tide tables", "", "Alice", "#testbot", "tides?")
    bot.cfg.set_values({"features.notify_followers": False})
    with pytest.raises(T.ToolError, match="switched off"):
        asyncio.run(bot.follow_feature({"name": "@Alice", "dm": True, "_sender": "Alice"}, {"id": 1, "follow": True}))


def test_submitter_follows_automatically(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch)
    bot.mesh = ContactMesh({"Alice": "aa" * 32})
    ch = {**bot.cfg.channel_by_name("#testbot"), "_sender": "Alice", "_asked": "tides?"}
    text, meta = asyncio.run(bot.log_feature(ch, {"summary": "Tide tables", "details": "x"}))
    assert meta["following"] and "'unfollow #1'" in text
    assert bot.features.load()[0]["followers"][0] == {**bot.features.load()[0]["followers"][0],
                                                      "name": "Alice", "key": "aa" * 32}
    # someone else asking for the same thing adds an ask, not a follower
    asyncio.run(bot.log_feature({**ch, "_sender": "Bob"}, {"summary": "Tide tables", "details": ""}))
    assert [f["name"] for f in bot.features.load()[0]["followers"]] == ["Alice"]
    # a DM submitter uses the DM key; an unknown channel submitter still follows (key looked up at send time)
    bot.dm_keys["@Carl"] = "cc1234"
    dm = {**bot.cfg.dm_profile("Carl"), "_sender": "Carl", "_asked": "x"}
    asyncio.run(bot.log_feature(dm, {"summary": "Lightning alerts", "details": "x"}))
    asyncio.run(bot.log_feature({**ch, "_sender": "Dave"}, {"summary": "APRS map", "details": "x"}))
    fol = {i["summary"]: i["followers"][0] for i in bot.features.load()}
    assert fol["Lightning alerts"]["key"] == "cc1234" and fol["APRS map"] == {**fol["APRS map"], "name": "Dave", "key": ""}
    bot.cfg.set_values({"features.notify_followers": False})
    text, meta = asyncio.run(bot.log_feature(ch, {"summary": "Satellite passes", "details": "x"}))
    assert not meta["following"] and "unfollow" not in text


def test_status_patch_dms_each_follower(tmp_path, monkeypatch):
    async def fn(c, bot):
        bot.mesh = ContactMesh({"Bob": "bb" * 32})
        live(bot, **{"features.public_url": "https://bot.example.net"})
        bot.features.add("Tide tables", "", "Alice", "#testbot", "tides?")
        bot.features.follow(1, "Alice", "a1b2c3d4e5f6")
        bot.features.follow(1, "Bob", "")  # no stored key: looked up at send time
        bot.features.follow(1, "Carol", "")  # unknown contact: skipped
        r = await c.patch("/api/features/1", json={"status": "approved"}, headers=auth())
        assert r.status == 200 and (await r.json())["status"] == "approved"
        await settle(bot)
        text = "Feature request #1 'Tide tables' is now Planned. https://bot.example.net/#f1"
        assert bot.mesh.dms == [("a1b2c3d4e5f6", text), ("bb" * 32, text)]
        assert bot.history.recent("@Alice", 5, 1)[-1].own and bot.history.recent("@Bob", 5, 1)[-1].text == text
        assert sum(1 for s in bot.sent if s[1].startswith("@")) == 2  # counted toward the DM cap

        # notes-only and same-status edits send nothing
        await c.patch("/api/features/1", json={"notes": "soon"}, headers=auth())
        await c.patch("/api/features/1", json={"status": "approved"}, headers=auth())
        await settle(bot)
        assert len(bot.mesh.dms) == 2

        bot.cfg.set_values({"features.public_url": ""})
        await c.patch("/api/features/1", json={"status": "declined"}, headers=auth())
        await settle(bot)
        assert bot.mesh.dms[-1] == ("bb" * 32, "Feature request #1 'Tide tables' is now Declined.")
    with_client(tmp_path, monkeypatch, fn)


def test_long_summary_is_shortened_to_keep_the_url(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch)
    bot.cfg.set_values({"features.public_url": "https://bot.example.net"})
    bot.features.add("Very long " * 30, "", "Alice", "#testbot", "x")
    item = bot.features.update(1, {"status": "done"})
    text = bot.follower_text(item, 150)
    assert blen(text) <= 150 and text.endswith("...' is now Done. https://bot.example.net/#f1")


@pytest.mark.parametrize("settings", [{"direct.mode": "shadow"}, {"enabled": False},
                                      {"features.notify_followers": False}])
def test_nothing_sent_when_gated(tmp_path, monkeypatch, settings):
    async def fn(c, bot):
        bot.mesh = ContactMesh()
        live(bot)
        bot.cfg.set_values(settings)
        bot.features.add("Tide tables", "", "Alice", "#testbot", "tides?")
        bot.features.follow(1, "Alice", "a1b2c3d4e5f6")
        await c.patch("/api/features/1", json={"status": "approved"}, headers=auth())
        await settle(bot)
        assert bot.mesh.dms == [] and not bot.sent
    with_client(tmp_path, monkeypatch, fn)


def test_public_page_hides_followers(tmp_path, monkeypatch):
    from app.public import make_public_app
    bot = setup(tmp_path, monkeypatch)
    bot.features.add("Tide tables", "", "Zed", "#testbot", "tides?")
    bot.features.follow(1, "Alice", "a1b2c3d4e5f6")
    bot.features.follow(1, "Bob", "bb11")
    bot.cfg.set_values({"features.public_details": True})

    async def go():
        async with TestClient(TestServer(make_public_app(bot))) as c:
            page = await (await c.get("/")).text()
            page = page[page.index('<section id="can">'):]
            page = page[page.index("</section>"):]  # "What it can do" may name the follow command itself
            raw = await (await c.get("/features.json")).text()
            for leak in ("Alice", "Bob", "a1b2c3", "bb11", "follow"):
                assert leak not in page and leak not in raw, leak
            js = await (await c.get("/features.json")).json()
            assert all(set(f) <= {"id", "summary", "status", "asks", "created", "updated", "details"}
                       for f in js["features"])
    asyncio.run(go())
