"""The ",73" sign-off for senders whose node name holds a callsign (fake LLM and radio, no network)."""
import asyncio
import re

from app.brain import Decision
from app.compress import MORE_HINT, blen, decorate

from .test_direct import DM_LIVE, dm, make_bot
from .test_paging import ITEMS, LIVE, msg
from .test_pipeline import FakeBrain, decisions

HAM = "N0CALL-SW99"


def reply(*parts, more=None):
    return FakeBrain(lambda m: Decision(respond=True, reason="q", parts=list(parts), more=more or []))


def send(bot, *messages):
    async def go():
        for m in messages:
            await bot.on_message(m)
            await asyncio.sleep(0.3)
    asyncio.run(go())
    return [t for _, t in bot.mesh.sent]


def test_decorate_keeps_marker_and_drops_one_period():
    assert decorate("Sunny.", False, signoff=",73") == "Sunny,73"
    assert decorate("Sunny... 2/2", True, "Tip: x.", ",73") == "Sunny... Tip: x,73 2/2"
    assert decorate("Score 3/4", False, signoff=",73") == "Score 3/4,73"
    assert decorate("Wait...", False, signoff=",73") == "Wait...,73"


def test_signoff_for_a_ham_only(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Sunny and 72F."), LIVE)
    assert send(bot, msg("weather?", sender=HAM)) == ["Sunny and 72F,73"]
    bot.mesh.sent.clear()
    assert send(bot, msg("weather?", sender="Alice")) == ["Sunny and 72F."]
    assert decisions(tmp_path)[0]["signoff"] == ",73" and "signoff" not in decisions(tmp_path)[1]


def test_signoff_in_dms_too(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Hi there"), DM_LIVE)
    send(bot, dm("hello", sender="W1AW"))
    assert bot.mesh.dms[-1][1] == "Hi there,73"


def test_signoff_is_never_cut_off(tmp_path, monkeypatch):
    budget = 140 - blen("TestBot: ")
    bot = make_bot(tmp_path, monkeypatch, reply("y" * 20 + " " + "x" * (budget - 21)), LIVE)
    sent = send(bot, msg("long?", sender=HAM))
    assert len(sent) == 2 and sent[-1].endswith(",73 2/2")
    assert all(blen(f"TestBot: {p}") <= 140 for p in sent)


def test_signoff_survives_truncation(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("word " * 200),
                   {"defaults": {**LIVE["defaults"], "more_pages": 0}})
    bot.brain.shorten = lambda parts, ch: asyncio.sleep(0, result=None)  # the re-ask fails: cut the text
    sent = send(bot, msg("essay?", sender=HAM))
    assert sent[-1].endswith(",73 3/3") and "..." in sent[-1]
    assert all(blen(f"TestBot: {p}") <= 140 for p in sent)


def test_signoff_not_doubled(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Good luck on the contest, 73!"), LIVE)
    assert send(bot, msg("bye", sender=HAM)) == ["Good luck on the contest, 73!"]


def test_signoff_only_on_the_final_batch(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Repeaters heard today:", more=["; ".join(ITEMS)]), LIVE)
    ch = bot.cfg.channel_by_name("#testbot")
    out = asyncio.run(bot.fit_reply(ch, ["Repeaters heard today:"], ["; ".join(ITEMS)], HAM))
    pages = out["pages"]
    assert len(pages) > 2
    assert all(MORE_HINT in b[-1] and "73" not in b[-1] for b in pages[:-1])
    total = sum(len(b) for b in pages)
    assert pages[-1][-1].endswith(f",73 {total}/{total}") and blen(f"TestBot: {pages[-1][-1]}") <= 140
    assert sum(p.count(",73") for b in pages for p in b) == 1


def test_signoff_off(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, reply("Sunny."),
                   {"defaults": {**LIVE["defaults"], "ham_signoff": False}})
    assert send(bot, msg("weather?", sender=HAM)) == ["Sunny."]
    bot.cfg.set_values({"defaults.ham_signoff": True, "signoff_text": ""})
    bot.mesh.sent.clear()
    assert send(bot, msg("weather?", sender=HAM)) == ["Sunny."]
    bot.cfg.set_values({"signoff_text": " 73 de bot"})
    bot.mesh.sent.clear()
    assert send(bot, msg("weather?", sender=HAM)) == ["Sunny. 73 de bot"]


def test_help_reply_signs_off(tmp_path, monkeypatch):
    brain = reply("unused")
    bot = make_bot(tmp_path, monkeypatch, brain, LIVE)
    sent = send(bot, msg("help", sender=HAM))
    while "#testbot" in bot.pages:
        sent = send(bot, msg("more", sender=HAM))
    assert not brain.calls and re.search(r",73 (\d+)/\1$", sent[-1])
    assert sum(p.count(",73") for p in sent) == 1
