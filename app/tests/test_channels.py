"""The active channel list: hashtag channels with a recent post, from CoreScope's channel activity."""
import asyncio
import time
from datetime import datetime, timezone

import yaml

from app import tools as T
from app.config import Config
from app.main import channels_request
from app.meshdata import MeshTools
from app.tests.test_pipeline import CFG, FakeBrain, decisions, make_bot, msg, run


def iso(days_ago):
    return datetime.fromtimestamp(time.time() - days_ago * 86400, timezone.utc).isoformat().replace("+00:00", "Z")


CHANNELS = {"channels": [
    {"name": "#old", "hash": "#old", "lastActivity": iso(120), "messageCount": 9, "lastMessage": "secret", "lastSender": "X"},
    {"name": "#chat", "hash": "#chat", "lastActivity": iso(0.1), "messageCount": 50, "lastMessage": "hi", "lastSender": "Y"},
    {"name": "Public", "hash": "Public", "lastActivity": iso(0.01), "messageCount": 900},
    {"name": "#wx", "hash": "#wx", "lastActivity": iso(3), "messageCount": 4},
    {"name": "#hidden", "hash": "#hidden", "lastActivity": iso(1), "messageCount": 4},
    {"name": "#never", "hash": "#never", "lastActivity": None, "messageCount": 0},
]}


def tools(tmp_path, **mesh):
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump({**CFG, "mesh": {"corescope_url": "http://cs", "channels_exclude": ["#Hidden"], **mesh}}))
    mt = MeshTools(Config(p, data_dir=tmp_path / "data"))
    calls = []

    async def cs(path, params=None, ttl=None):
        calls.append((path, params))
        return CHANNELS
    mt.cs = cs
    return mt, calls


def test_channels_request_matches_only_the_command():
    for t in ("channels", "/channels", "!channels", "Channels?", "active channels", "list channels please",
              "@TestBot channels", "show the active channels"):
        assert channels_request(t, "TestBot"), t
    for t in ("which channels do you like", "channel", "my channels are broken", "channels are fun", ""):
        assert not channels_request(t, "TestBot"), t


def test_active_channels_filters_sorts_and_hides_content(tmp_path):
    mt, calls = tools(tmp_path)
    text, meta = run(mt.active_channels())
    assert text == "Active channels, last 90 days (2): #chat 2.4h, #wx 3d."
    assert meta == {"channels": 2} and calls == [("/api/channels", None)]
    assert "secret" not in text and "Public" not in text


def test_window_region_and_cap_are_settings(tmp_path):
    mt, calls = tools(tmp_path, channels_days=365, channels_region="AAA,BBB", channels_max=2, channels_exclude=[])
    text, meta = run(mt.active_channels())
    assert text.startswith("Active channels, last 365 days (4): #chat 2.4h, #hidden ")
    assert text.endswith("(+2 more).") and meta == {"channels": 4}
    assert calls == [("/api/channels", {"region": "AAA,BBB"})]
    mt2, _ = tools(tmp_path, channels_days=2, channels_exclude=["#chat"])
    assert run(mt2.active_channels())[0].startswith("Active channels, last 2 days (1): #hidden")
    mt3, _ = tools(tmp_path, channels_days=1, channels_exclude=["#chat"])
    assert run(mt3.active_channels()) == ("No hashtag channel has had a post in the last 1 day.", {"channels": 0})


def test_fewest_posts_drops_rarely_heard_channels(tmp_path):
    mt, _ = tools(tmp_path, channels_min_posts=10)
    assert run(mt.active_channels())[0] == "Active channels, last 90 days (1): #chat 2.4h."


def test_model_tool_is_offered_with_mesh_data(tmp_path):
    assert "mesh_channels" in T.enabled_tools({"mesh_data": True})
    assert "mesh_channels" not in T.enabled_tools({})
    mt, _ = tools(tmp_path)
    assert run(mt.run("mesh_channels", {}, {}))[0].startswith("Active channels")


class Tools:
    def __init__(self, fail=False):
        self.fail = fail

    async def active_channels(self):
        if self.fail:
            raise RuntimeError("CoreScope down")
        return "Active channels, last 90 days (2): #chat 2h, #wx 3d.", {"channels": 2}


def cfg():
    return {**CFG, "channels": [{"name": "#testbot", "slot": 1, "mesh_data": True}, {"name": "#plain", "slot": 2}]}


def go(bot, m):
    async def inner():
        await bot.on_message(m)
        await asyncio.sleep(0.3)
    run(inner())


def test_channels_command_answers_without_a_model_call(tmp_path, monkeypatch):
    brain = FakeBrain()
    bot = make_bot(tmp_path, monkeypatch, brain, cfg())
    bot.meshtools = Tools()
    go(bot, msg("/channels"))
    assert [t for _, t in bot.mesh.sent] == ["Active channels, last 90 days (2): #chat 2h, #wx 3d."]
    assert brain.calls == [] and decisions(tmp_path)[0]["channels"] is True
    go(bot, msg("channels", sender="Bob", slot=2))       # mesh data off there: an ordinary message for the model
    assert brain.calls == [["channels"]]


def test_channels_command_says_so_when_corescope_is_down(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), cfg())
    bot.meshtools = Tools(fail=True)
    go(bot, msg("channels"))
    assert [t for _, t in bot.mesh.sent] == ["I can't read the channel activity right now. Try again in a bit."]
