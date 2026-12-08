"""One-time profile edit links: the link store, profiles tied to a radio key, the DM command and the web page."""
import asyncio
import json
import re
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import public as PUB
from app import tools as T
from app.links import LinkStore
from app.main import profile_link_request
from app.profiles import NotOwner, ProfileStore, public_view, same_key

from .test_direct import DM_LIVE, dm, make_bot, run
from .test_pipeline import FakeBrain, decisions

URL = "https://bot.example"
LIVE = {**DM_LIVE, "features": {"public_url": URL}}
KEY, OTHER = "a1b2c3d4e5f6", "ffff00001111"


def go(bot, *msgs, wait=0.3):
    async def inner():
        for m in msgs:
            await bot.on_message(m)
            await asyncio.sleep(wait)
    run(inner())


def link_of(bot):
    """The token in the last DM the bot sent."""
    m = re.search(re.escape(URL) + r"/p/([\w-]+)$", bot.mesh.dms[-1][1])
    assert m, bot.mesh.dms[-1][1]
    return m.group(1)


def web(bot, fn):
    PUB._hits.clear()

    async def inner():
        async with TestClient(TestServer(PUB.make_public_app(bot))) as c:
            await fn(c)
    run(inner())


# ---------- link store ----------
def test_link_store_is_one_time_hashed_and_expires(tmp_path, monkeypatch):
    ls = LinkStore(tmp_path / "links.json")
    t = ls.issue("edit", "alice", 60, key=KEY, name="Alice")
    assert len(t) == 22 and t not in (tmp_path / "links.json").read_text()        # only a hash is stored
    assert (tmp_path / "links.json").stat().st_mode & 0o777 == 0o600
    assert ls.peek("edit", t)["name"] == "Alice" and ls.peek("edit", t)            # looking doesn't use it up
    assert ls.peek("verify", t) is None and ls.peek("edit", "nope") is None
    assert ls.consume("edit", t)["key"] == KEY and ls.consume("edit", t) is None and ls.peek("edit", t) is None
    old = ls.issue("edit", "alice", 60)
    new = ls.issue("edit", "alice", 60)
    assert ls.peek("edit", old) is None and ls.peek("edit", new)                   # a new link cancels the old
    assert ls.issued("edit", "alice", 3600) == 3 and ls.issued("edit", "bob", 3600) == 0
    late = ls.issue("edit", "bob", 60)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 61)
    assert ls.peek("edit", late) is None and ls.consume("edit", late) is None


# ---------- profiles belong to a radio key ----------
def test_profile_key_binding(tmp_path):
    ps = ProfileStore(tmp_path / "profiles.json")
    assert same_key("A1B2C3", "a1b2c3d4e5f6") and not same_key("a1b2", "ffff") and not same_key("", "a1")
    ps.set("Alice", location="62701")
    ps.authorize("Alice", OTHER)                       # not tied yet: anyone with the name passes
    ps.claim("Alice", KEY)
    ps.claim("Alice", OTHER)                           # already tied: a second claim changes nothing
    assert ps.get("Alice")["key"] == KEY
    ps.authorize("Alice", KEY)
    ps.authorize("Alice", None)                        # no key (admin, playground)
    with pytest.raises(NotOwner):
        ps.authorize("alice", OTHER)
    assert public_view(ps.get("Alice")) == {k: v for k, v in ps.get("Alice").items() if k != "key"}
    assert ps.release("Alice") and not ps.release("Alice")
    ps.authorize("Alice", OTHER)


def test_dm_profile_tool_claims_and_refuses_other_radios(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), LIVE)
    ch = {**bot.cfg.dm_profile("Alice"), "_sender": "Alice"}
    blank = {"location": "", "units": "", "about": "", "attributes": []}
    bot.dm_keys["@Alice"] = KEY
    run(bot.profile_tool(ch, {**blank, "action": "set", "location": "62701"}))
    assert bot.profiles.get("Alice")["key"] == KEY
    assert bot.profile_ctx(ch, "Alice")["_profile"]["location"] == "62701"
    bot.dm_keys["@Alice"] = OTHER                      # another node now calls itself Alice
    for action in ("show", "set", "clear"):
        with pytest.raises(T.ToolError, match="belongs to another node"):
            run(bot.profile_tool(ch, {**blank, "action": action, "location": "x"}))
    assert bot.profile_ctx(ch, "Alice") == {}          # and the model isn't shown the profile
    assert bot.profiles.get("Alice")["location"] == "62701"
    chan = {**bot.cfg.channel_by_name("#testbot"), "profiles": True}
    assert "key" not in bot.profile_ctx(chan, "Alice")["_profile"]


# ---------- asking for the link ----------
def test_profile_link_request_matches_only_the_command():
    for t in ("edit my profile", "Edit profile.", "/profile", "!profile", "profile link", "my profile page",
              "@TestBot edit my profile please"):
        assert profile_link_request(t, "TestBot"), t
    for t in ("show my profile", "clear my profile", "profile", "edit my profile to say hi", "what is a profile"):
        assert not profile_link_request(t, "TestBot"), t


def test_dm_command_sends_a_link_kept_out_of_logs(tmp_path, monkeypatch, caplog):
    brain = FakeBrain()
    bot = make_bot(tmp_path, monkeypatch, brain, LIVE)
    with caplog.at_level("DEBUG"):
        go(bot, dm("edit my profile"))
    key, text = bot.mesh.dms[-1]
    token = link_of(bot)
    assert key == KEY and text.startswith("Edit your profile here (works 30 min, for one save): ")
    assert len(text.encode()) <= 150 and brain.calls == []
    assert bot.links.peek("edit", token)["name"] == "Alice"
    assert token not in caplog.text
    assert token not in json.dumps(decisions(tmp_path))
    assert token not in " ".join(m.text for m in bot.history.recent("@Alice", 50, 12))
    assert decisions(tmp_path)[0]["profile_link"] and decisions(tmp_path)[0]["outcome"] == "sent"


def test_link_limits_and_refusals(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), LIVE)
    for _ in range(3):
        go(bot, dm("edit my profile"), wait=0.15)
    assert len(bot.mesh.dms) == 3
    go(bot, dm("edit my profile"))
    assert "several profile links this hour" in bot.mesh.dms[-1][1] and URL not in bot.mesh.dms[-1][1]
    bot.profiles.set("Bob", location="x")
    bot.profiles.claim("Bob", KEY)
    go(bot, dm("edit my profile", sender="Bob", key=OTHER))            # Bob's name on another radio
    assert "belongs to another node" in bot.mesh.dms[-1][1] and URL not in bot.mesh.dms[-1][1]


def test_no_link_without_a_public_url_or_when_switched_off(tmp_path, monkeypatch):
    brain = FakeBrain()
    bot = make_bot(tmp_path, monkeypatch, brain, DM_LIVE)              # no public URL: an ordinary message
    go(bot, dm("edit my profile"))
    assert bot.mesh.dms == [] and brain.calls == [["edit my profile"]]
    assert "profile_link" not in T.enabled_tools({**bot.cfg.dm_profile("x"), **bot.cfg.tool_flags()})
    bot2 = make_bot(tmp_path / "b", monkeypatch, FakeBrain(), LIVE) if (tmp_path / "b").mkdir() is None else None
    assert "profile_link" in T.enabled_tools({**bot2.cfg.dm_profile("x"), **bot2.cfg.tool_flags()})
    assert "profile_link" not in T.enabled_tools({**bot2.cfg.channel_by_name("#testbot"), "profiles": True,
                                                  **bot2.cfg.tool_flags()})
    bot2.cfg.set_values({"profile_links.enabled": False})
    assert "profile_link" not in T.enabled_tools({**bot2.cfg.dm_profile("x"), **bot2.cfg.tool_flags()})


def test_model_tool_sends_the_link_itself(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), LIVE)
    ch = {**bot.cfg.dm_profile("Alice"), "_sender": "Alice"}
    bot.dm_keys["@Alice"] = KEY
    text, _ = run(bot.profile_link_tool(ch))
    assert text.startswith("Sent as a separate message") and URL not in text      # the model never sees the link
    assert link_of(bot)
    dry, _ = run(bot.profile_link_tool({**ch, "_dry_run": True}))
    assert dry.startswith("Would send") and len(bot.mesh.dms) == 1
    shadow = {**ch, "mode": "shadow"}
    assert run(bot.profile_link_tool(shadow))[0].startswith("Would send") and len(bot.mesh.dms) == 1


# ---------- the web page ----------
def test_page_saves_once_and_uses_the_link_up(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), LIVE)
    bot.profiles.set("Alice", location="Old Town")
    bot.profiles.set_attrs("Alice", {"bands": "2m", "old note": "x"})
    go(bot, dm("edit my profile"))
    token = link_of(bot)

    async def fn(c):
        for _ in range(2):                                             # opening it twice doesn't use it up
            r = await c.get(f"/p/{token}")
            page = await r.text()
            assert r.status == 200 and "Old Town" in page and 'name="attr:bands"' in page and "<script" not in page
        assert r.headers["Cache-Control"] == "no-store" and "form-action 'self'" in r.headers["Content-Security-Policy"]
        assert r.headers["Referrer-Policy"] == "no-referrer"
        r = await c.post(f"/p/{token}", data={"location": "62701", "units": "metric", "about": "ham <b>",
                                             "attr:bands": "2m, 70cm", "attr:old note": "",
                                             "newk0": "Home Repeater", "newv0": "W9XYZ"})
        page = await r.text()
        assert r.status == 200 and "Saved." in page and "&lt;b&gt;" in page and "<b>" not in page.split("Saved.")[1][:80]
        for method in (c.get, c.post):                                 # used up
            r = await method(f"/p/{token}")
            assert r.status == 404 and "has expired" in await r.text()
    web(bot, fn)
    p = bot.profiles.get("Alice")
    assert (p["location"], p["units"], p["about"], p["key"]) == ("62701", "metric", "ham <b>", KEY)
    assert p["attrs"] == {"bands": "2m, 70cm", "home repeater": "W9XYZ"}


def test_page_rejects_bad_input_without_using_the_link(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), LIVE)
    go(bot, dm("edit my profile"))
    token = link_of(bot)

    async def fn(c):
        r = await c.post(f"/p/{token}", data={"location": "62701", "units": "kelvin", "about": ""})
        assert r.status == 400 and "Units must be imperial or metric." in await r.text()
        r = await c.post(f"/p/{token}", data={"location": "62701", "units": "", "about": "", "newk0": "!!!", "newv0": "x"})
        assert r.status == 400
        r = await c.post(f"/p/{token}", data={"location": "62701", "units": "", "about": ""})
        assert r.status == 200
    web(bot, fn)
    assert bot.profiles.get("Alice")["location"] == "62701"


def test_unknown_used_and_expired_links_look_the_same_and_are_rate_limited(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), LIVE)
    expired = bot.links.issue("edit", "alice", -1, key=KEY, name="Alice")

    async def fn(c):
        a = await c.get("/p/" + "x" * 22)
        b = await c.get(f"/p/{expired}")
        assert a.status == b.status == 404 and await a.text() == await b.text()
        assert (await c.get("/")).status == 200                        # the public list is still there
        codes = [(await c.get("/p/guess", headers={"X-Forwarded-For": "203.0.113.9"})).status for _ in range(35)]
        assert codes[:30] == [404] * 30 and codes[30:] == [429] * 5
        assert (await c.get("/p/guess", headers={"X-Forwarded-For": "203.0.113.10"})).status == 404
        big = await c.post("/p/guess", data={"about": "x" * 40000}, headers={"X-Forwarded-For": "203.0.113.11"})
        assert big.status in (404, 413)
    web(bot, fn)


def test_admin_can_release_a_key(tmp_path, monkeypatch):
    from .test_web import auth, with_client

    async def fn(c, bot):
        bot.profiles.set("Alice", location="62701")
        bot.profiles.claim("Alice", KEY)
        assert (await c.post("/api/profiles/Alice/release")).status == 401
        assert (await c.post("/api/profiles/Alice/release", headers=auth())).status == 200
        assert "key" not in bot.profiles.get("Alice")
        assert (await c.post("/api/profiles/Alice/release", headers=auth())).status == 404
    with_client(tmp_path, monkeypatch, fn)
