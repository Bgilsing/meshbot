"""New repeater alerts: fake geocoding and fake CoreScope nodes, fake radio (no network)."""
import asyncio
import json
import logging

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import geo
from app import main as M
from app import web as W

from .test_direct import make_bot
from .test_pipeline import FakeBrain
from .test_web import PW, auth

NOW = 1_800_000_000.0
H = 3600
CENTRE = (40.0, -85.0)


def rpt(key, dlat=0.0, dlon=0.0, name=None, role="repeater", first_seen=NOW - 3 * H, **kw):
    return {"public_key": key * 8, "name": name or f"Rpt-{key}", "role": role, "lat": CENTRE[0] + dlat,
            "lon": CENTRE[1] + dlon, "first_seen": first_seen, "last_seen": NOW, **kw}


def setup(tmp_path, monkeypatch, nodes, ra=None, extra=None):
    conf = {"repeater_alerts": {"enabled": True, "channel": "#testbot", "location": "Testville", **(ra or {})},
            **(extra or {})}
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), conf)
    calls = []

    async def locate(client, place):
        calls.append(place)
        return CENTRE[0], CENTRE[1], "Testville, IN"

    async def fake_nodes():
        return list(nodes)
    monkeypatch.setattr(geo, "locate", locate)
    bot.meshtools.nodes = fake_nodes
    bot.geocalls = calls
    return bot


def check(bot, now=NOW):
    return asyncio.run(bot.check_new_repeaters(now=now))


def test_first_run_seeds_without_posting(tmp_path, monkeypatch, caplog):
    nodes = [rpt("a", 0.5), rpt("b", -1.0, 1.0)]
    bot = setup(tmp_path, monkeypatch, nodes)
    with caplog.at_level(logging.INFO, logger="meshbot"):
        r = check(bot)
    assert r == {"checked": 2, "in_radius": 2, "new": 0, "pending": 0, "posted": False, "text": "", "note": "seeded"}
    assert bot.mesh.sent == [] and "seeded 2 repeaters" in caplog.text
    st = bot.state["repeater_alerts"]
    assert st["seeded"] and set(st["seen"]) == {"a" * 8, "b" * 8}
    assert check(bot)["new"] == 0 and bot.mesh.sent == []  # nothing changed, nothing posted
    assert bot.geocalls == ["Testville", "Testville"]


def test_new_repeater_posted_on_live_channel(tmp_path, monkeypatch):
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes)
    check(bot)
    nodes.append(rpt("c", 0.1, name="Hilltop"))
    r = check(bot)
    assert r["posted"] and r["new"] == 1 and r["pending"] == 0
    assert r["text"] == "New repeater within 150 mi of Testville, IN: Hilltop (7 mi N, first seen 3h ago)"
    assert bot.mesh.sent == [(1, r["text"])]
    st = bot.state["repeater_alerts"]
    assert st["last_post"] == NOW and st["posts_today"] == [NOW] and st["pending"] == []
    assert any(m.text == r["text"] and m.own for m in bot.history.recent("#testbot", 10))
    assert not check(bot, NOW + 7 * H)["posted"]  # never announced twice


def test_out_of_range_no_position_and_other_roles_ignored(tmp_path, monkeypatch):
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes, {"radius_mi": 50})
    check(bot)
    nodes += [rpt("f", 3.0),                                   # ~207 mi away
              {**rpt("g"), "lat": None, "lon": None}, {**rpt("h"), "lat": 0, "lon": 0},
              {k: v for k, v in rpt("i").items() if k not in ("lat", "lon")},
              rpt("j", 0.2, role="companion"), rpt("k", 0.2, role="room")]
    r = check(bot)
    assert r["in_radius"] == 1 and r["new"] == 0 and not r["posted"] and bot.mesh.sent == []


def test_min_gap_holds_then_posts(tmp_path, monkeypatch):
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes, {"min_gap_h": 6})
    check(bot)
    nodes.append(rpt("b", 0.2, name="First"))
    assert check(bot)["posted"]
    nodes.append(rpt("c", 0.0, 0.3, name="Second", first_seen=NOW))
    r = check(bot, NOW + 2 * H)
    assert not r["posted"] and r["pending"] == 1 and r["note"] == "waiting for the minimum gap"
    assert len(bot.mesh.sent) == 1
    r = check(bot, NOW + 6 * H + 1)
    assert r["posted"] and "Second (16 mi E, first seen 6h ago)" in r["text"] and r["pending"] == 0
    assert len(bot.mesh.sent) == 2


def test_max_per_day(tmp_path, monkeypatch):
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes, {"min_gap_h": 0, "max_per_day": 2})
    check(bot)
    for i, k in enumerate("bcd"):
        nodes.append(rpt(k, 0.1 * (i + 1)))
        check(bot, NOW + i * H)
    assert len(bot.mesh.sent) == 2
    assert bot.state["repeater_alerts"]["pending"][0]["key"] == "d" * 8
    assert check(bot, NOW + 3 * H)["note"] == "daily cap reached"
    r = check(bot, NOW + 24 * H + 1)  # the first post has aged out of the 24 h window
    assert r["posted"] and "Rpt-d" in r["text"] and len(bot.mesh.sent) == 3


def test_shadow_logs_and_keeps_pending_until_live(tmp_path, monkeypatch, caplog):
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes, {"channel": "#quiet"})
    check(bot)
    nodes.append(rpt("b", 0.2, name="Ridge"))
    with caplog.at_level(logging.INFO, logger="meshbot"):
        r = check(bot)
    assert not r["posted"] and r["pending"] == 1 and r["note"] == "shadow" and bot.mesh.sent == []
    assert "[#quiet] SHADOW would post: New repeater within 150 mi of Testville, IN: Ridge" in caplog.text
    assert bot.state["repeater_alerts"]["last_post"] == 0 and bot.state["repeater_alerts"]["posts_today"] == []
    bot.cfg.set_channels([{"name": "#testbot", "slot": 1}, {"name": "#quiet", "slot": 2, "mode": "live"}])
    r = check(bot, NOW + 60)
    assert r["posted"] and bot.mesh.sent == [(2, r["text"])] and "Ridge" in r["text"]


def test_kill_switch_blocks_posting(tmp_path, monkeypatch, caplog):
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes)
    check(bot)
    bot.cfg.set_values({"enabled": False})
    nodes.append(rpt("b", 0.2))
    with caplog.at_level(logging.INFO, logger="meshbot"):
        r = check(bot)
    assert not r["posted"] and r["note"] == "disabled" and r["pending"] == 1 and bot.mesh.sent == []
    assert "DISABLED would post" in caplog.text
    bot.cfg.set_values({"enabled": True})
    assert check(bot)["posted"]


def test_more_than_max_listed(tmp_path, monkeypatch):
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes, {"max_listed": 2})
    check(bot)
    nodes += [rpt(k, 0.05 * (i + 1), name=f"N{i}") for i, k in enumerate("bcde")]
    r = check(bot)
    assert r["posted"] and r["text"].startswith("New repeaters within 150 mi of Testville, IN: N0 (3 mi N")
    assert "N1 (" in r["text"] and "N2" not in r["text"] and " +2 more" in r["text"]


def test_long_list_fits_max_parts(tmp_path, monkeypatch):
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes, {"max_listed": 20})
    check(bot)
    nodes += [rpt(chr(98 + i), 0.01 * (i + 1), name=f"A-very-long-repeater-name-{i}") for i in range(20)]
    r = check(bot)
    assert r["posted"] and 1 < len(bot.mesh.sent) <= 3 and "more" in bot.mesh.sent[-1][1]
    assert all(len(f"TestBot: {t}".encode()) <= 140 for _, t in bot.mesh.sent)


def test_state_survives_restart(tmp_path, monkeypatch):
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes, {"channel": "#quiet"})
    check(bot)
    nodes.append(rpt("b", 0.2))
    check(bot)
    saved = json.loads((tmp_path / "data" / "state.json").read_text())["repeater_alerts"]
    assert saved["seeded"] and saved["pending"][0]["key"] == "b" * 8
    bot2 = setup(tmp_path, monkeypatch, nodes, {"channel": "#quiet"})
    r = check(bot2)
    assert r["new"] == 0 and r["pending"] == 1 and r.get("note") == "shadow"


def test_changed_area_reseeds_silently(tmp_path, monkeypatch):
    nodes = [rpt("a", 0.5), rpt("far", 2.5)]
    bot = setup(tmp_path, monkeypatch, nodes, {"radius_mi": 50})
    check(bot)
    bot.cfg.set_values({"repeater_alerts.radius_mi": 300})
    r = check(bot)
    assert r["note"] == "seeded" and not r["posted"] and bot.mesh.sent == []


def test_needs_channel_and_location(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch, [], {"location": ""})
    with pytest.raises(ValueError):
        check(bot)
    with pytest.raises(ValueError, match="not a configured channel"):
        bot.cfg.set_values({"repeater_alerts.channel": "#nowhere"})


def test_loop_checks_and_logs_errors_once(tmp_path, monkeypatch, caplog):
    bot = setup(tmp_path, monkeypatch, [rpt("a", 0.5)])
    sleeps, calls = [], []

    async def boom(now=None):
        calls.append(1)
        raise RuntimeError("corescope down")

    async def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) > 3:
            raise asyncio.CancelledError
    bot.check_new_repeaters = boom
    monkeypatch.setattr(M.asyncio, "sleep", fake_sleep)
    with caplog.at_level(logging.WARNING, logger="meshbot"), pytest.raises(asyncio.CancelledError):
        asyncio.run(bot.repeater_alert_loop())
    assert sleeps == [60, 1800, 1800, 1800] and len(calls) == 3
    assert caplog.text.count("corescope down") == 1
    assert bot.repeater_alert_status()["error"] == "RuntimeError: corescope down"


def test_web_endpoint_needs_auth_and_returns_summary(tmp_path, monkeypatch):
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes)
    monkeypatch.setattr(W, "INITIAL_PW", tmp_path / "data" / "initial_password.txt")
    monkeypatch.setenv("WEB_PASSWORD", PW)
    bot.mesh.channel_status, bot.mesh.companion_name, bot.mesh.last_error, bot.mesh.sent_count = {}, "TestBot", None, 0
    bot.brain.ping, bot.brain.model_chain = None, lambda ch: ["fake-model"]

    async def go():
        async with TestClient(TestServer(W.make_app(bot))) as c:
            assert (await c.post("/api/repeater_alerts/check")).status == 401
            r = await c.post("/api/repeater_alerts/check", headers=auth())
            assert r.status == 200 and (await r.json())["note"] == "seeded"
            nodes.append(rpt("b", 0.2, name="Newbie"))
            body = await (await c.post("/api/repeater_alerts/check", headers=auth())).json()
            assert body["posted"] and body["new"] == 1 and "Newbie" in body["text"]
            ra = (await (await c.get("/api/status", headers=auth())).json())["repeater_alerts"]
            assert ra["enabled"] and ra["seeded"] and ra["pending"] == 0 and ra["last_post"]
            nodes.append(rpt("c", 0.3))  # within min_gap_h: held, not posted
            body = await (await c.post("/api/repeater_alerts/check", headers=auth())).json()
            assert not body["posted"] and body["pending"] == 1
    asyncio.run(go())
    assert len(bot.mesh.sent) == 1


def test_announce_mode_posts_alerts_and_answers_only_direct_calls(tmp_path, monkeypatch):
    from app.brain import Decision
    from app.mesh import Incoming
    nodes = [rpt("a", 0.5)]
    bot = setup(tmp_path, monkeypatch, nodes, {"channel": "#quiet"})
    bot.brain = FakeBrain(lambda m: Decision(respond=True, reason="q", parts=["Reply to " + m[-1].text]))
    bot.cfg.set_channels([{"name": "#testbot", "slot": 1}, {"name": "#quiet", "slot": 2, "mode": "announce"}])
    check(bot)
    nodes.append(rpt("b", 0.2, name="Ridge"))
    r = check(bot)
    assert r["posted"] and bot.mesh.sent == [(2, r["text"])]

    async def say(*texts):
        for text in texts:
            await bot.on_message(Incoming(slot=2, sender="Al", text=text, sender_ts=None, snr=4.0, hops=1, live=True))
        await asyncio.sleep(0.4)
    asyncio.run(say("what's the weather?", "help", "more", "anyone know a good antenna?"))
    assert bot.brain.calls == [] and bot.mesh.sent == [(2, r["text"])]  # heard, kept in history, not answered
    assert any(m.text == "help" for m in bot.history.recent("#quiet", 10))
    # a direct call is answered, even when chatter lands right after it
    asyncio.run(say("@[TestBot] where is Ridge?", "nice, new repeater"))
    assert len(bot.brain.calls) == 1 and bot.mesh.sent[-1][1] == "Reply to @[TestBot] where is Ridge?"


def test_calls_bot():
    assert M.calls_bot("@[MeshBot] hi", "MeshBot") and M.calls_bot("meshbot: weather?", "MeshBot")
    assert M.calls_bot("@MeshBot more", "MeshBot")
    assert not M.calls_bot("ask meshbot later", "MeshBot") and not M.calls_bot("MeshBotX hi", "MeshBot")
    assert not M.calls_bot("@[Al] hi", "MeshBot")
