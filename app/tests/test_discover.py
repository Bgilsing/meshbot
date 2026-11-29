"""'help', the public "what it can do" section, the first-contact hint, contextual tips and the channel tip."""
import asyncio
import logging
import time

from app import main as M
from app import tools as T
from app.brain import Decision, runtime_rules
from app.compress import MORE_HINT, blen
from app.engagement import FIRST_CONTACT, TIPS, candidates

from .test_direct import DM_LIVE, dm, make_bot
from .test_paging import ITEMS, LIVE, msg
from .test_pipeline import FakeBrain, decisions

TIPS_ON = {"enabled": True}
HAM = "N0CALL-SW99"
HELP_TIP = next(t["text"] for t in TIPS if t["id"] == "help")
PROFILE_TIP = next(t["text"] for t in TIPS if t["id"] == "profile")


def cfg(defaults=None, **extra):
    # hamtools is off here so with_hamtools() decides when it's on
    return {"defaults": {**LIVE["defaults"], "hamtools": False, **(defaults or {})}, "tips": TIPS_ON, **extra}


def reply(*parts, more=None, tools=()):
    return FakeBrain(lambda m: Decision(respond=True, reason="q", parts=list(parts), more=more or [],
                                        searches=[{"tool": t, "query": "x"} for t in tools]))


def send(bot, *messages):
    async def go():
        for m in messages:
            await bot.on_message(m)
            await asyncio.sleep(0.3)
    asyncio.run(go())
    return [t for _, t in bot.mesh.sent]


def with_hamtools(monkeypatch) -> dict:
    """Fake the hamtools tool (#6): on for a conversation flagged _ham, or everywhere once switch["on"] is set."""
    orig, switch = T.enabled_tools, {"on": False}
    monkeypatch.setattr(T, "enabled_tools",
                        lambda ch: orig(ch) + (["hamtools"] if switch["on"] or ch.get("_ham") else []))
    return switch


# ---------- help ----------
def test_help_request():
    for t in ("help", "Help!", "@TestBot help", "TestBot: commands", "[TestBot] menu", "what can you do?", "?",
              "TestBot ?", "/help", "help please"):
        assert M.help_request(t, "TestBot"), t
    for t in ("can you help me with my antenna", "help me", "what can you do about noise?", "??? no", "menus",
              "", "helpful", "TestBot what's the weather"):
        assert not M.help_request(t, "TestBot"), t


def test_help_skips_the_model_and_lists_capabilities(tmp_path, monkeypatch):
    brain = reply("unused")
    bot = make_bot(tmp_path, monkeypatch, brain, cfg({"max_parts": 6}))
    sent = send(bot, msg("@TestBot help"))
    assert not brain.calls
    text = " ".join(sent)
    assert sent[0].startswith("I can: ") and "Weather and alerts" in text and "Ham callsign lookup" in text
    assert "web" not in text.lower()  # web search is off here
    assert "Hams:" not in text and "#can" not in text and "Tip:" not in text
    rec = decisions(tmp_path)[-1]
    assert rec["reason"] == "help (no model call)" and rec["outcome"] == "sent" and rec["model"] == ""


def test_help_pages_with_more(tmp_path, monkeypatch):
    brain = reply("unused")
    bot = make_bot(tmp_path, monkeypatch, brain, cfg({"max_parts": 1, "web_search": True, "mesh_data": True}))
    first = send(bot, msg("help"))
    assert len(first) == 1 and first[0].endswith(MORE_HINT)
    sent = send(bot, msg("more", sender="Bob"))
    assert len(sent) == 2 and sent[1].removesuffix(MORE_HINT).split(" ")[-1].startswith("2/")
    while "#testbot" in bot.pages:
        sent = send(bot, msg("more"))
    assert not brain.calls and not sent[-1].endswith(MORE_HINT)
    assert all(blen(f"TestBot: {p}") <= 140 for p in sent)
    assert "Mesh info" in " ".join(sent) and "Look things up on the web" in " ".join(sent)


def test_help_hamtools_line_and_public_link(tmp_path, monkeypatch):
    with_hamtools(monkeypatch)
    bot = make_bot(tmp_path, monkeypatch, reply("unused"), cfg({"max_parts": 6}))
    bot.cfg.set_values({"features.public_url": "https://bot.example.net/"})
    assert "Hams:" not in " ".join(send(bot, msg("help", sender=HAM)))  # hamtools isn't on here
    ch = bot.cfg.channel_by_name("#testbot")
    assert "Hams: ask for hamtools." in bot.help_text({**ch, "_ham": True}, HAM)
    assert "Hams:" not in bot.help_text({**ch, "_ham": True}, "Alice")  # not a ham
    assert bot.help_text(ch, "Alice").endswith("More: https://bot.example.net/#can")


def test_help_command_off_goes_to_the_model(tmp_path, monkeypatch):
    brain = reply("I do many things.")
    bot = make_bot(tmp_path, monkeypatch, brain, cfg({"help_command": False}))
    assert send(bot, msg("help")) == ["I do many things."] and len(brain.calls) == 1


def test_help_in_dm_respects_caps(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("unused"), {**DM_LIVE, "tips": TIPS_ON,
                   "direct": {**DM_LIVE["direct"], "per_sender_per_hour": 1, "max_parts": 6}})
    send(bot, dm("help"), dm("help"))
    assert len(bot.mesh.dms) >= 1 and bot.mesh.dms[0][1].startswith("I can: ")
    assert decisions(tmp_path)[-1]["outcome"] == "blocked:sender_hourly_cap"
    assert FIRST_CONTACT not in bot.mesh.dms[0][1]  # never on a help reply


def test_rules_mention_help():
    ch = {"name": "#x", "packet_text_bytes": 140, "max_parts": 3}
    assert "say 'help'" in runtime_rules("TestBot", ch)
    assert "say 'help'" not in runtime_rules("TestBot", {**ch, "help_command": False})


# ---------- first-contact hint ----------
def test_first_contact_hint_once_per_dm_sender(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Hi there."), {**DM_LIVE, "tips": TIPS_ON})
    send(bot, dm("hello"), dm("again"), dm("hello", sender="Bob", key="bb11bb11bb11"))
    texts = [t for _, t in bot.mesh.dms]
    assert texts[0] == "Hi there. " + FIRST_CONTACT
    assert texts[1] == "Hi there."  # no hint, and the help tip counts as seen
    assert texts[2] == "Hi there. " + FIRST_CONTACT
    assert decisions(tmp_path)[0]["tip"] == "first_contact"


def test_first_contact_hint_not_on_channels(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Hi there."), cfg())
    assert FIRST_CONTACT not in " ".join(send(bot, msg("hello")))


def test_first_contact_hint_only_when_it_fits(tmp_path, monkeypatch):
    long = "z" * 140
    bot = make_bot(tmp_path, monkeypatch, reply(long), {**DM_LIVE, "tips": TIPS_ON})
    send(bot, dm("hello"))
    assert bot.mesh.dms[0][1] == long and "tip" not in decisions(tmp_path)[0]


def test_first_contact_hint_setting(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Hi."), {**DM_LIVE, "tips": {"enabled": True,
                                                                           "first_contact_hint": False}})
    send(bot, dm("hello"))
    assert FIRST_CONTACT not in bot.mesh.dms[0][1]


# ---------- contextual tips ----------
def test_tip_shown_then_suppressed_then_shown_again(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Answer."), cfg())
    now = [time.time()]
    bot.engagement.clock = lambda: now[0]
    sent = send(bot, msg("q1"))
    assert sent[-1] == "Answer. " + HELP_TIP and decisions(tmp_path)[-1]["tip"] == "help"
    assert send(bot, msg("q2"))[-1] == "Answer."
    now[0] += 6 * 86400
    assert send(bot, msg("q3"))[-1] == "Answer."
    now[0] += 2 * 86400  # past the 7-day interval
    assert send(bot, msg("q4"))[-1] == "Answer. " + HELP_TIP
    assert send(bot, msg("q5", sender="Bob"))[-1] == "Answer. " + HELP_TIP  # per person


def test_specific_tip_comes_first(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Sunny.", tools=["weather"]), cfg())
    assert send(bot, msg("weather?"))[-1] == "Sunny. " + PROFILE_TIP
    assert send(bot, msg("weather?"))[-1] == "Sunny. " + HELP_TIP  # profile tip seen: the next one
    bot.profiles.set("Bob", location="62701")
    assert send(bot, msg("weather?", sender="Bob"))[-1] == "Sunny. " + HELP_TIP  # Bob has a profile


def test_tip_with_signoff_order(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Sunny."), cfg())
    assert send(bot, msg("weather?", sender=HAM))[-1] == "Sunny. " + HELP_TIP[:-1] + ",73"


def test_tip_never_when_it_does_not_fit(tmp_path, monkeypatch):
    text = "w" * (140 - blen("TestBot: ") - 10)
    bot = make_bot(tmp_path, monkeypatch, reply(text), cfg())
    assert send(bot, msg("q"))[-1] == text and "tip" not in decisions(tmp_path)[-1]
    assert bot.engagement.count() == 0  # not counted as seen


def test_tip_never_on_a_paged_reply(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Repeaters:", more=["; ".join(ITEMS)]), cfg())
    sent = send(bot, msg("list repeaters"))
    while "#testbot" in bot.pages:
        sent = send(bot, msg("more"))
    assert not any("Tip:" in p for p in sent)


def test_tip_skipped_when_its_tool_is_off(tmp_path, monkeypatch):
    ctx = {"used": set(), "callsign": True, "tools": {"weather", "help"}, "dm_tools": set()}
    assert [t["id"] for t in candidates(ctx)] == ["help"]
    assert [t["id"] for t in candidates({**ctx, "tools": {"hamtools", "help"}})] == ["hamtools", "help"]
    assert [t["id"] for t in candidates({**ctx, "callsign": False, "tools": {"hamtools"}})] == []
    switch = with_hamtools(monkeypatch)
    bot = make_bot(tmp_path, monkeypatch, reply("Ok."), cfg({"help_command": False}))
    assert send(bot, msg("q", sender=HAM))[-1] == "Ok,73"  # no hamtools, no help: no tip at all
    switch["on"] = True
    ham_tip = next(t["text"] for t in TIPS if t["id"] == "hamtools")
    assert send(bot, msg("q2", sender=HAM))[-1] == "Ok. " + ham_tip[:-1] + ",73"


def test_tips_off(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Answer."), cfg(tips={"enabled": False}))
    assert send(bot, msg("q"))[-1] == "Answer."
    (tmp_path / "b").mkdir()
    bot2 = make_bot(tmp_path / "b", monkeypatch, reply("Hi."), {**DM_LIVE, "tips": {"enabled": False}})
    send(bot2, dm("hello"))
    assert bot2.mesh.dms[0][1] == "Hi."


def test_tips_not_recorded_in_shadow(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Answer."), cfg({"mode": "shadow"}))
    send(bot, msg("q"))
    assert decisions(tmp_path)[-1]["outcome"] == "shadow" and bot.engagement.count() == 0


def test_tips_are_short():
    assert all(blen(t["text"]) <= 70 for t in TIPS)


# ---------- channel tip ----------
def test_tip_loop_posts_on_a_live_channel_and_rotates(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("unused"),
                   cfg(tips={"enabled": True, "channel": "#testbot", "channel_interval_h": 24}))
    first = asyncio.run(bot.post_tip())
    assert first.startswith("I'm TestBot: say 'TestBot help' to see what I can do. Today's tip: ")
    assert bot.mesh.sent == [(1, first)] and blen(f"TestBot: {first}") <= 140
    assert asyncio.run(bot.post_tip()) == "" and len(bot.mesh.sent) == 1  # not due yet
    bot.state["last_channel_tip"] -= 25 * 3600
    second = asyncio.run(bot.post_tip())
    assert second and second != first and bot.mesh.sent[-1] == (1, second)
    assert bot.history.recent("#testbot", 10, 1)[-1].own  # recorded in history
    assert M.STATE.exists() and bot._load_state()["channel_tip_index"] == 2


def test_tip_loop_only_logs_in_shadow(tmp_path, monkeypatch, caplog):
    bot = make_bot(tmp_path, monkeypatch, reply("unused"),
                   cfg(tips={"enabled": True, "channel": "#quiet"}))
    with caplog.at_level(logging.INFO, logger="meshbot"):
        text = asyncio.run(bot.post_tip())
    assert text and bot.mesh.sent == [] and "SHADOW would post tip" in caplog.text


def test_tip_loop_off(tmp_path, monkeypatch):
    for tips in ({"enabled": True}, {"enabled": False, "channel": "#testbot"}, {"enabled": True, "channel": "#nope"}):
        bot = make_bot(tmp_path, monkeypatch, reply("unused"), cfg(tips=tips))
        assert asyncio.run(bot.post_tip()) == "" and bot.mesh.sent == []


# ---------- public page ----------
def test_public_page_lists_capabilities_without_leaks(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    from app.public import make_public_app
    from .test_web import setup
    bot = setup(tmp_path, monkeypatch)
    bot.features.add("Tide tables", "Alice asked at the pier", "Alice", "Family-private", "tides?")
    bot.cfg.set_values({"direct.web_search": True, "features.public_capabilities_intro": "<b>DM</b> me",
                        "tips.channel": "#secretchan"})
    bot.profiles.set("Carol", location="62701", about="likes knots")

    async def go():
        async with TestClient(TestServer(make_public_app(bot))) as c:
            page = await (await c.get("/")).text()
            assert '<section id="can">' in page and "What TestBot can do" in page
            assert page.index('id="can"') < page.index("Tide tables")
            assert "Look things up on the web" in page and "Weather and alerts" in page
            assert "&lt;b&gt;DM&lt;/b&gt; me" in page and "<b>" not in page
            for leak in ("Alice", "Carol", "knots", "Family", "pier", "#testbot", "#secretchan", "#quiet"):
                assert leak not in page, leak
    asyncio.run(go())


def test_tip_never_advertises_what_was_just_covered(tmp_path, monkeypatch):
    def mk(d):
        d.mkdir()
        return d
    switch = with_hamtools(monkeypatch)
    switch["on"] = True
    ham_tip = next(t["text"] for t in TIPS if t["id"] == "hamtools")
    # the reply already talks about hamtools (the model answered without calling the tool)
    bot = make_bot(tmp_path, monkeypatch, reply("hamtools menu: hf, repeaters, resources."), cfg({"help_command": False}))
    assert ham_tip[:-1] not in send(bot, msg("what can hams do?", sender=HAM))[-1]
    # the question mentions it
    bot = make_bot(mk(tmp_path / "b"), monkeypatch, reply("Sure."), cfg({"help_command": False}))
    assert ham_tip[:-1] not in send(bot, msg("Hamtools", sender=HAM))[-1]
    # the tool itself was used for this reply
    bot = make_bot(mk(tmp_path / "c"), monkeypatch, reply("Best now: 20m.", tools=["hamtools"]), cfg({"help_command": False}))
    assert ham_tip[:-1] not in send(bot, msg("bands?", sender=HAM))[-1]
    # unrelated question: the tip still shows
    bot = make_bot(mk(tmp_path / "d"), monkeypatch, reply("Ok."), cfg({"help_command": False}))
    assert ham_tip[:-1] in send(bot, msg("hi", sender=HAM))[-1]
