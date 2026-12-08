"""Node personas: an in-character opening line for chosen nodes, sent ahead of the normal answer."""
import asyncio

import pytest
import yaml

from app.brain import Decision
from app.config import Config
from app.schema import persona_rules
from app.tests.test_pipeline import CFG, FakeBrain, decisions, make_bot, msg, run

RULE = "ander | Address them as Dave, like a calm ship's computer"


class PBrain(FakeBrain):
    def __init__(self, reply=None, line="I'm afraid I heard that, Dave."):
        super().__init__(reply)
        self.line, self.persona_calls = line, []

    async def persona_line(self, how, sender, text, ch):
        self.persona_calls.append((how, sender, text))
        return self.line


def cfg(**np):
    return {**CFG, "node_personas": {"enabled": True, "rules": [RULE], "gap_s": 0.01, **np}}


def sub(tmp_path, name):
    (tmp_path / name).mkdir()
    return tmp_path / name


def answer(m):
    return Decision(respond=True, reason="q", parts=["The answer."])


def go(bot, *msgs, wait=0.4):
    async def inner():
        for m in msgs:
            await bot.on_message(m)
            await asyncio.sleep(wait)
    run(inner())


def test_rules_parse_and_match(tmp_path):
    assert persona_rules([" Dave | be dry ", ""]) == [("dave", "be dry")]
    for bad in ("no separator", "| nothing before", "nothing after |"):
        with pytest.raises(ValueError):
            persona_rules([bad])
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(cfg()))
    c = Config(p, data_dir=tmp_path / "data")
    assert c.persona_for("IN.ALL.Wanderer ").startswith("Address them as Dave")
    assert c.persona_for("Alice") == ""
    with pytest.raises(ValueError):
        c.set_values({"node_personas.rules": ["broken rule"]})
    c.set_values({"node_personas.enabled": False})
    assert c.persona_for("Wanderer") == ""


def test_persona_line_goes_out_before_the_answer(tmp_path, monkeypatch):
    brain = PBrain(answer)
    bot = make_bot(tmp_path, monkeypatch, brain, cfg())
    go(bot, msg("what's the weather?", sender="Wanderer-1"))
    assert [t for _, t in bot.mesh.sent] == ["I'm afraid I heard that, Dave.", "The answer."]
    assert brain.persona_calls[0][1:] == ("Wanderer-1", "what's the weather?")
    assert brain.calls == [["what's the weather?"]]          # the model answered without seeing the persona line
    d = decisions(tmp_path)[0]
    assert d["persona"] == {"text": "I'm afraid I heard that, Dave.", "outcome": "sent"} and d["outcome"] == "sent"


def test_other_nodes_get_no_persona_line(tmp_path, monkeypatch):
    brain = PBrain(answer)
    bot = make_bot(tmp_path, monkeypatch, brain, cfg())
    go(bot, msg("hello?", sender="Alice"))
    assert [t for _, t in bot.mesh.sent] == ["The answer."] and brain.persona_calls == []


def test_every_message_vs_when_answering(tmp_path, monkeypatch):
    silent = PBrain()                                          # the bot decides to stay quiet
    bot = make_bot(tmp_path, monkeypatch, silent, cfg())
    go(bot, msg("just chatting", sender="Wanderer"))
    assert [t for _, t in bot.mesh.sent] == ["I'm afraid I heard that, Dave."]

    silent2 = PBrain()
    bot2 = make_bot(sub(tmp_path, "b"), monkeypatch, silent2, cfg(when="when answering"))
    go(bot2, msg("just chatting", sender="Wanderer"))
    assert bot2.mesh.sent == [] and silent2.persona_calls == []

    bot3 = make_bot(sub(tmp_path, "c"), monkeypatch, PBrain(answer), cfg(when="when answering"))
    go(bot3, msg("a question?", sender="Wanderer"))
    assert [t for _, t in bot3.mesh.sent] == ["I'm afraid I heard that, Dave.", "The answer."]


def test_shadow_cooldown_and_model_failure(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, PBrain(answer), cfg())
    go(bot, msg("hi", sender="Wanderer", slot=2))          # #quiet is in shadow mode
    assert bot.mesh.sent == [] and decisions(tmp_path)[0]["persona"]["outcome"] == "shadow"

    bot2 = make_bot(sub(tmp_path, "b"), monkeypatch, PBrain(answer), cfg(cooldown_s=600))
    go(bot2, msg("one?", sender="Wanderer"), msg("two?", sender="Wanderer"))
    assert [t for _, t in bot2.mesh.sent] == ["I'm afraid I heard that, Dave.", "The answer.", "The answer."]

    bot3 = make_bot(sub(tmp_path, "c"), monkeypatch, PBrain(answer, line=""), cfg())
    go(bot3, msg("hi?", sender="Wanderer"))
    assert [t for _, t in bot3.mesh.sent] == ["The answer."]   # no line written: the answer still goes out
