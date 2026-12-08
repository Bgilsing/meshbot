"""The 'ping' command: 'pong' plus how the ping arrived, without a model call."""
import asyncio

from app.main import ping_request, pong_text
from app.tests.test_pipeline import CFG, FakeBrain, decisions, make_bot, msg, run


def cfg(**general):
    chans = [{"name": "#testbot", "slot": 1, "ping_command": True},
             {"name": "#quiet", "slot": 2, "mode": "shadow", "ping_command": True},
             {"name": "#called", "slot": 3, "mode": "announce", "ping_command": True},
             {"name": "#noping", "slot": 4}]
    return {**CFG, "channels": chans, **general}


class Tools:
    """Stands in for MeshTools.heard()."""

    def __init__(self, heard=None):
        self.result, self.calls = heard or {}, []

    async def heard(self, channel, sender, text, hops, wait):
        self.calls.append((channel, sender, text, hops, wait))
        return self.result


def go(bot, *msgs, wait=0.3):
    async def inner():
        for m in msgs:
            await bot.on_message(m)
        await asyncio.sleep(wait)
    run(inner())


def texts(bot):
    return [t for _, t in bot.mesh.sent]


def test_ping_request_matches_only_a_bare_ping():
    for t in ("ping", "/ping", "!ping", "Ping!", "@TestBot ping", "TestBot: /ping", "@[TestBot] ping?"):
        assert ping_request(t, "TestBot"), t
    for t in ("pinging the repeater", "ping me later", "what is ping", "pong", "/pingall", ""):
        assert not ping_request(t, "TestBot"), t


def test_pong_text_fits_and_drops_the_least_important_first():
    full = {"via": "Relay One > Relay Two", "observers": 3}
    assert pong_text("Alice", 2, full, 140, True) == \
        "@[Alice] pong: 2 hops, via Relay One > Relay Two, 3 observers"
    assert pong_text("Alice", 0, {}, 140, False) == "pong: direct"
    assert pong_text("Alice", 1, {"observers": 1}, 140, False) == "pong: 1 hop, 1 observer"
    short = pong_text("Alice", 2, full, 40, True)
    assert short == "@[Alice] pong: 2 hops, 3 observers"                   # the route goes first
    assert pong_text("A very long node name here", 2, full, 25, True) == "pong: 2 hops, 3 observers"
    assert pong_text("Alice", None, {}, 140, True) == "@[Alice] pong"
    assert "SNR" not in pong_text("Alice", 2, full, 140, True)


def test_ping_gets_a_pong_without_a_model_call(tmp_path, monkeypatch):
    brain = FakeBrain()
    bot = make_bot(tmp_path, monkeypatch, brain, cfg())
    go(bot, msg("/ping"))
    assert texts(bot) == ["@[Alice] pong: 2 hops"] and brain.calls == []
    d = decisions(tmp_path)[0]
    assert d["ping"] and d["outcome"] == "sent" and d["reason"] == "ping (no model call)"


def test_ping_is_off_by_default_and_follows_the_mode(tmp_path, monkeypatch):
    brain = FakeBrain()
    bot = make_bot(tmp_path, monkeypatch, brain, cfg())
    go(bot, msg("ping", slot=4))                      # option off: an ordinary message for the model
    assert texts(bot) == [] and brain.calls == [["ping"]]
    go(bot, msg("ping", sender="Bob", slot=2))        # shadow: logged, not sent
    assert texts(bot) == [] and decisions(tmp_path)[-1]["outcome"] == "shadow"
    go(bot, msg("ping", sender="Carol", slot=3))      # announce: answers without being called
    assert texts(bot) == ["@[Carol] pong: 2 hops"]


def test_ping_cooldown_per_sender(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), cfg())
    go(bot, msg("ping"), msg("ping"), msg("ping", sender="Bob"))
    assert sorted(texts(bot)) == ["@[Alice] pong: 2 hops", "@[Bob] pong: 2 hops"]
    bot2 = make_bot(tmp_path / "b", monkeypatch, FakeBrain(), cfg(ping_cooldown_s=0)) if (tmp_path / "b").mkdir() is None else None
    go(bot2, msg("ping"))
    go(bot2, msg("ping"))
    assert len(texts(bot2)) == 2


def test_route_and_observers_are_added_when_mesh_data_is_on(tmp_path, monkeypatch):
    c = cfg()
    c["channels"][0]["mesh_data"] = True
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), c)
    bot.meshtools = Tools({"via": "Hilltop > Downtown", "observers": 4})
    go(bot, msg("ping"))
    assert texts(bot) == ["@[Alice] pong: 2 hops, via Hilltop > Downtown, 4 observers"]
    assert bot.meshtools.calls == [("#testbot", "Alice", "ping", 2, 3.0)]


def test_heard_reads_route_and_observers_from_corescope(tmp_path):
    import yaml
    from app.config import Config
    from app.meshdata import MeshTools
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump({**CFG, "mesh": {"corescope_url": "http://cs"}}))
    mt = MeshTools(Config(p, data_dir=tmp_path / "data"))
    calls = []
    msgs = {"messages": [{"sender": "Alice", "text": "ping", "packetHash": "abcd", "observers": ["O1", "O2", "O1"]}]}
    pkt = {"observations": [{"observer_id": "FAR", "path_json": '["11AA", "22BB", "33CC"]'},
                            {"observer_id": "O1", "path_json": '["11AA", "22BB"]'}]}

    async def cs(path, params=None, ttl=None):
        calls.append(path)
        return msgs if path.endswith("/messages") else pkt

    async def nodes():
        return [{"public_key": "11aa" + "0" * 60, "name": "Hilltop"}, {"public_key": "22bb" + "0" * 60, "name": "Downtown"}]
    mt.cs, mt.nodes = cs, nodes
    assert run(mt.heard("#testbot", "Alice", "ping", 2, 2)) == {"observers": 2, "via": "Hilltop > Downtown",
                                                                "relays": 3}
    assert calls == ["/api/channels/%23testbot/messages", "/api/packets/abcd"]
    assert run(mt.heard("#testbot", "Alice", "ping", 0, 2)) == {"observers": 2, "relays": 3}  # direct: no route
    pkt["observations"] += [{"observer_id": "A", "observer_name": "Valley", "path_json": "[]", "snr": 3.25, "rssi": -90},
                            {"observer_id": "B", "observer_name": "Hilltop Obs", "path_json": "[]", "snr": 7.5, "rssi": -80},
                            {"observer_id": "C", "observer_name": "Silent", "path_json": "[]", "snr": 0, "rssi": 0},
                            {"observer_id": "D", "observer_name": "Far", "path_json": '["11aa"]', "snr": 12, "rssi": -60}]
    got = run(mt.heard("#testbot", "Alice", "ping", 0, 2))
    assert got["direct"] == {"name": "Hilltop Obs", "snr": 7.5} and got["relays"] == 3   # best direct copy; 11aa once
    pkt["observations"] = [o for o in pkt["observations"] if o.get("observer_name") in (None, "Silent")]
    assert run(mt.heard("#testbot", "Alice", "ping", 0, 2))["direct"] == {"name": "Silent", "snr": None}
    assert run(mt.heard("#testbot", "Bob", "ping", 2, 1.2)) == {}                       # not ingested in time
    assert run(mt.heard("#testbot", "Alice", "ping", 2, 0)) == {}                       # waiting switched off

    async def broken(path, params=None, ttl=None):
        raise RuntimeError("CoreScope down")
    mt.cs = broken
    assert run(mt.heard("#testbot", "Alice", "ping", 2, 1)) == {}                       # never raises


def test_pong_shows_own_signal_and_reach_and_drops_in_order():
    from app.main import pong_text
    h = {"via": "Hilltop > Downtown", "direct": {"name": "Valley", "snr": 7.5}, "relays": 8, "observers": 3}
    full = "@[Alice] pong: 2 hops, via Hilltop > Downtown, heard by Valley at 7.5dB, 8 repeaters relayed, 3 observers"
    assert pong_text("Alice", 2, h, 150, True) == full
    assert pong_text("Alice", 2, h, 90, True) == "@[Alice] pong: 2 hops, heard by Valley at 7.5dB, 8 repeaters relayed, 3 observers"
    assert pong_text("Alice", 2, h, 70, True) == "@[Alice] pong: 2 hops, heard by Valley at 7.5dB, 8 repeaters relayed"
    assert pong_text("Alice", 2, h, 50, True) == "@[Alice] pong: 2 hops, heard by Valley at 7.5dB"
    assert pong_text("Alice", 2, h, 25, True) == "@[Alice] pong: 2 hops"
    assert pong_text("Al", 1, {"direct": {"name": "Valley", "snr": None}, "relays": 1}, 150, False) == \
        "pong: 1 hop, heard by Valley, 1 repeater relayed"
    assert pong_text("Al", 0, {"direct": {"name": "V", "snr": -3.0}}, 150, False) == "pong: direct, heard by V at -3dB"
