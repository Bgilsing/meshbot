"""Region collector: fake companion, fake CoreScope nodes, fake MQTT (no network, no radio)."""
import asyncio
import json
import time
from collections import deque
from datetime import datetime

import pytest
import yaml

from app import regions as RG
from app.config import Config, validate

from .test_pipeline import CFG

ME = "f4" * 32
K9 = "ad" * 32
TP = "3a" * 32
FAR = "01" * 32


def node(pk, name, heard_s=600, role="repeater"):
    return {"public_key": pk, "name": name, "role": role,
            "last_heard": datetime.fromtimestamp(time.time() - heard_s).astimezone().isoformat()}


class FakeMesh:
    connected = True
    self_key = ME

    def __init__(self, routes=None, regions=None, status=None, login=None):
        self.routes = routes or {}            # pk -> list of (path, mode) learned per login, last one repeats
        self.regions = regions or {}          # pk -> list of answers per try (None = silence)
        self.status = status or {}            # pk -> bool
        self.login_fail = login or {}         # pk -> exception
        self.contacts = {}
        self.calls = []

    async def advert_path(self, pk):
        return {"path_len": 1}

    async def ensure_contact(self, n):
        self.contacts.setdefault(n["public_key"], {"public_key": n["public_key"], "out_path_len": -1,
                                                   "out_path": "", "out_path_hash_mode": 0})

    async def get_contact(self, pk):
        return dict(self.contacts.get(pk) or {}) or None

    async def login(self, pk, pw, timeout, attempts):
        self.calls.append(("login", pk))
        if pk in self.login_fail:
            raise self.login_fail[pk]
        seq = self.routes[pk]
        path, mode = seq.pop(0) if len(seq) > 1 else seq[0]
        self.contacts[pk].update(out_path=path, out_path_hash_mode=mode, out_path_len=len(path) // (2 * (mode + 1)))
        return {}

    async def logout(self, pk):
        self.calls.append(("logout", pk))

    async def set_path(self, contact, path, mode):
        self.calls.append(("set_path", contact["public_key"], path))
        self.contacts[contact["public_key"]].update(out_path=path, out_path_hash_mode=mode, out_path_len=1)
        return True

    async def reset_path(self, pk):
        self.calls.append(("reset", pk))
        if pk in self.contacts:
            self.contacts[pk].update(out_path="", out_path_len=-1)

    async def regions_once(self, contact, timeout):
        pk = contact["public_key"]
        self.calls.append(("regions", pk, contact["out_path"]))
        seq = self.regions.get(pk) or [None]
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        return None if r is None else {"regions": r.split(","), "text": r, "clock": 1796345225}

    async def status_once(self, pk, timeout):
        self.calls.append(("status", pk))
        return {"uptime": 1} if self.status.get(pk) else None


class FakeTools:
    def __init__(self, nodes):
        self._nodes = nodes
        self.radio_log = deque(maxlen=200)
        self._radio_lock = asyncio.Lock()
        self.stats = None

    def radio_used_last_hour(self):
        return sum(1 for r in self.radio_log if r[1] != "regions")

    async def nodes(self):
        return list(self._nodes)

    def guest_password(self, name):
        return ""

    async def oh(self, endpoint, params=None, ttl=None):
        if self.stats is None:
            raise RuntimeError("no openHop")
        return self.stats


class FakePub:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def publish(self, topic, text):
        if self.fail:
            raise ConnectionError("broker down")
        self.sent.append((topic, json.loads(text)))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def sleep(_):
        return None
    monkeypatch.setattr(RG.asyncio, "sleep", sleep)


def make(tmp_path, nodes, mesh, rc=None, pub=None, busy=0.0, openhop_key=False):
    p = tmp_path / "config.yaml"
    conf = {**CFG, "enabled": True, "region_collector": {"enabled": True, "window_start": "00:00",
                                                          "window_end": "00:00", "allowed_first_hops": ["45c1"],
                                                          **(rc or {})}}
    p.write_text(yaml.safe_dump(conf))
    cfg = Config(p, data_dir=tmp_path / "data")
    if openhop_key:
        cfg.secrets.set("openhop_api_key", "k")
    col = RG.RegionCollector(cfg, mesh, FakeTools(nodes), tmp_path / "data", bot_busy=lambda: busy,
                             publisher=pub or FakePub())
    return col


def run(c):
    return asyncio.run(c)


# ---------- helpers ----------
def test_window_and_days():
    t = datetime(2026, 12, 7, 2, 30, tzinfo=RG.TZ)  # a Monday, 02:30 local
    now = t.timestamp()
    assert RG.in_window(now, "01:00", "06:00")
    assert not RG.in_window(now, "03:00", "06:00")
    assert RG.in_window(now, "22:00", "04:00")                       # crosses midnight
    assert RG.in_window(now, "22:00", "04:00", ["sun"])              # window started Sunday night
    assert not RG.in_window(now, "22:00", "04:00", ["mon"])
    assert RG.in_window(now, "05:00", "05:00", ["mon"])              # all day
    with pytest.raises(ValueError):
        RG.parse_hhmm("25:00")


def test_hops_and_payload():
    assert RG.split_hops("45C1DE13", 1) == ["45c1", "de13"]
    assert RG.first_hop_ok(["45c1", "de13"], ["45c1", "b82b"])
    assert not RG.first_hop_ok(["8dd4"], ["45c1"])
    assert RG.first_hop_ok(["45"], ["45c1"]) and RG.first_hop_ok([], ["45c1"]) and RG.first_hop_ok(["8dd4"], [])
    p = RG.payload(K9.upper(), ["*", "us-in"], "*,us-in", 123, 1796345225.5)
    assert p == {"type": "REGIONS", "timestamp": "2026-12-04T00:47:05.500Z", "target": K9,
                 "regions": ["*", "us-in"], "truncated": False, "repeater_clock": 123}
    assert RG.payload(K9, ["x"], "x" * 160, None, 0)["truncated"] is True
    assert "repeater_clock" not in RG.payload(K9, [], "", None, 0)


def test_config_validation(tmp_path):
    with pytest.raises(ValueError, match="HH:MM"):
        validate({**CFG, "region_collector": {"window_start": "1am"}})
    with pytest.raises(ValueError, match="unknown day"):
        validate({**CFG, "region_collector": {"days": ["funday"]}})
    validate({**CFG, "region_collector": {"window_start": "22:00", "window_end": "04:30", "days": ["Mon", "tue"]}})


# ---------- collecting ----------
def test_happy_path_learns_route_publishes_and_trusts(tmp_path):
    m = FakeMesh(routes={K9: [("45c1", 1)]}, regions={K9: ["*,us-in,fwa"]})
    pub = FakePub()
    col = make(tmp_path, [node(K9, "K9")], m, pub=pub)
    out = run(col.run_pass())
    assert out["asked"] == 1 and out["answered"] == 1 and out["published"] == 1
    topic, msg = pub.sent[0]
    assert topic == f"meshcore/client/{ME}/regions"
    assert msg["target"] == K9 and msg["regions"] == ["*", "us-in", "fwa"] and msg["repeater_clock"] == 1796345225
    st = col.state.node(K9)
    assert st["trusted"] and st["route"] == {"path": "45c1", "mode": 1} and st["fails"] == 0
    assert st["next_due"] > time.time() + 6 * 86400
    assert m.calls[-1] == ("reset", K9)                       # left on flood for the bot's own tools
    assert col.mt.radio_log[-1][1] == "regions" and col.mt.radio_log[-1][3].startswith("ok")
    saved = json.loads((tmp_path / "data" / "regions.json").read_text())
    assert saved["nodes"][K9]["regions"] == ["*", "us-in", "fwa"]


def test_disallowed_first_hop_refloods_then_rejects(tmp_path):
    m = FakeMesh(routes={K9: [("8dd4de13", 1)]})
    col = make(tmp_path, [node(K9, "K9")], m)
    res = run(col.collect(node(K9, "K9")))
    assert res["outcome"] == "route rejected (first hop 8dd4)"
    assert [c for c in m.calls if c[0] == "login"] == [("login", K9)] * 2 and col.flood_count() == 2
    assert not any(c[0] == "regions" for c in m.calls)
    st = col.state.node(K9)
    assert st["fails"] == 1 and not st["trusted"] and st["next_due"] > time.time() + 0.9 * 3600


def test_second_flood_can_fix_the_route(tmp_path):
    m = FakeMesh(routes={K9: [("8dd4", 1), ("45c1de13", 1)]}, regions={K9: ["*"]})
    col = make(tmp_path, [node(K9, "K9")], m)
    res = run(col.collect(node(K9, "K9")))
    assert res["regions"] == ["*"] and ("regions", K9, "45c1de13") in m.calls


def test_silence_but_status_answers_is_no_regions_reply(tmp_path):
    m = FakeMesh(routes={TP: [("45c1", 1)]}, regions={TP: [None]}, status={TP: True})
    col = make(tmp_path, [node(TP, "TP")], m, rc={"region_attempts": 2})
    res = run(col.collect(node(TP, "TP")))
    assert res["outcome"] == "no regions reply"
    assert sum(1 for c in m.calls if c[0] == "regions") == 2 and ("status", TP) in m.calls
    st = col.state.node(TP)
    assert st["route"] and st["fails"] == 1
    assert st["next_due"] > time.time() + 3.9 * 3600           # 4x the first backoff: likely old firmware


def test_dead_route_is_distrusted_and_refloods_next_time(tmp_path):
    m = FakeMesh(routes={FAR: [("45c1a01d8152", 1)]}, regions={FAR: [None]}, status={FAR: False})
    col = make(tmp_path, [node(FAR, "Far")], m)
    st = col.state.node(FAR)
    st.update(trusted=True, route={"path": "45c1a01d8152", "mode": 1})
    res = run(col.collect(node(FAR, "Far")))
    assert res["outcome"] == "no reply; route distrusted"
    assert ("set_path", FAR, "45c1a01d8152") in m.calls and not any(c[0] == "login" for c in m.calls)
    assert col.state.node(FAR)["route"] is None and not col.state.node(FAR)["trusted"]
    m.calls.clear()
    run(col.collect(node(FAR, "Far")))
    assert ("login", FAR) in m.calls                           # re-learned by flooding


def test_trusted_route_with_bad_first_hop_is_not_reused(tmp_path):
    m = FakeMesh(routes={K9: [("45c1", 1)]}, regions={K9: ["*"]})
    col = make(tmp_path, [node(K9, "K9")], m)
    col.state.node(K9).update(trusted=True, route={"path": "8dd4", "mode": 1})
    run(col.collect(node(K9, "K9")))
    assert ("login", K9) in m.calls and not any(c[0] == "set_path" for c in m.calls)


def test_login_problems_and_long_routes(tmp_path):
    m = FakeMesh(routes={K9: [("45c1aaaabbbbcccc", 1)]}, login={TP: TimeoutError()})
    col = make(tmp_path, [], m, rc={"max_hops": 3})
    assert run(col.collect(node(TP, "TP")))["outcome"] == "no login reply"
    assert run(col.collect(node(K9, "K9")))["outcome"] == "route too long (4 hops)"


# ---------- gates, targets, publishing ----------
def test_quiet_gates(tmp_path):
    m = FakeMesh()
    col = make(tmp_path, [], m, busy=time.time() - 10)
    assert "bot was active" in run(col.quiet())
    col = make(tmp_path, [], m, openhop_key=True)
    col.mt.stats = {"utilization_percent": 25.0, "rx_count": 10}
    assert run(col.quiet()).startswith("airtime 25.0%")
    col.mt.stats = {"utilization_percent": 1.0, "rx_count": 100}
    col._rx = (time.time() - 60, 10)                            # 90 packets in a minute
    assert "mesh busy" in run(col.quiet())
    col.mt.stats = {"utilization_percent": 1.0, "rx_count": 102}
    col._rx = (time.time() - 60, 100)
    assert run(col.quiet()) == ""
    for _ in range(40):
        col.floods.append(time.time())
    assert run(col.quiet()) == "flood login cap reached"
    col.floods.clear()
    col.cfg.secrets.set("openhop_api_key", None)
    for _ in range(40):
        col.mt.radio_log.append((time.time(), "regions", "n", "ok"))
    assert run(col.quiet()) == ""                                 # the collector's own requests don't count
    for _ in range(36):
        col.mt.radio_log.append((time.time(), "x", "n", "ok"))
    assert "using its radio budget" in run(col.quiet())         # bot used 36 > 45 - 10


def test_outside_window_does_nothing(tmp_path):
    m = FakeMesh(routes={K9: [("45c1", 1)]}, regions={K9: ["*"]})
    now = datetime.now(RG.TZ)
    start = f"{(now.hour + 2) % 24:02d}:00"
    end = f"{(now.hour + 3) % 24:02d}:00"
    col = make(tmp_path, [node(K9, "K9")], m, rc={"window_start": start, "window_end": end})
    assert run(col.run_pass())["note"] == "outside the time window" and m.calls == []
    assert run(col.run_pass(ignore_window=True))["answered"] == 1


def test_targets_filter_and_order(tmp_path):
    nodes = [node(K9, "K9"), node(TP, "TP"), node(FAR, "Old", heard_s=10 * 86400),
             node("bb" * 32, "🚫 hidden"), node(ME, "Me"), node("cc" * 32, "Phone", role="companion"),
             node("dd" * 32, "Skip me"), node("ee" * 32, "Backing off")]
    col = make(tmp_path, nodes, FakeMesh(), rc={"exclude": ["skip me"]})
    col.state.node(K9).update(asked=1, answered=1, regions=["*"])   # answered before: lowest priority
    col.state.node("ee" * 32).update(asked=1, fails=2, next_due=time.time() + 3600)
    got = [n["public_key"] for n in run(col.targets(time.time()))]
    assert got == [TP, K9]
    assert set(col.state.data["nodes"]) == {K9, "ee" * 32}       # picking targets creates no state
    col.state.save()
    assert set(RG.RegionState(tmp_path / "data" / "regions.json").data["nodes"]) == {K9, "ee" * 32}


def test_publish_failure_goes_to_outbox_then_flushes(tmp_path):
    m = FakeMesh(routes={K9: [("45c1", 1)]}, regions={K9: ["*"]})
    pub = FakePub(fail=True)
    col = make(tmp_path, [node(K9, "K9")], m, pub=pub)
    out = run(col.run_pass())
    assert out["answered"] == 1 and out["published"] == 0 and len(col.state.data["outbox"]) == 1
    assert "broker down" in col.status()["error"]
    pub.fail = False
    out = run(col.run_pass())                                   # nothing due, but the outbox is flushed
    assert out["published"] == 1 and col.state.data["outbox"] == [] and pub.sent[0][1]["target"] == K9


def test_stops_mid_pass_when_the_bot_gets_busy(tmp_path):
    m = FakeMesh(routes={K9: [("45c1", 1)], TP: [("45c1", 1)]}, regions={K9: ["*"], TP: ["*"]})
    col = make(tmp_path, [node(K9, "K9"), node(TP, "TP")], m)
    busy = {"t": 0.0}
    col.bot_busy = lambda: busy["t"]
    orig = col.collect

    async def collect(n):
        r = await orig(n)
        busy["t"] = time.time()                                 # a message arrives during the first repeater
        return r
    col.collect = collect
    out = run(col.run_pass())
    assert out["asked"] == 1 and out["note"].startswith("stopped: bot was active")


def test_own_echoes_dont_stop_the_pass(tmp_path, monkeypatch):
    """Packets heard while we transmit (our flood's echoes, replies) must not count as the mesh being busy: the
    rate is measured only over the quiet end of the gap between repeaters."""
    clock = {"t": 1_800_000_000.0}
    monkeypatch.setattr(RG.time, "time", lambda: clock["t"])

    async def sleep(s):
        clock["t"] += s
    monkeypatch.setattr(RG.asyncio, "sleep", sleep)
    rx = {"n": 1000}
    m = FakeMesh(routes={K9: [("45c1", 1)], TP: [("45c1", 1)], FAR: [("45c1", 1)]},
                 regions={K9: ["*"], TP: ["*"], FAR: ["*"]})
    orig = m.regions_once

    async def noisy(contact, timeout):
        rx["n"] += 50                     # our own request floods the home repeater with echoes
        clock["t"] += 5
        return await orig(contact, timeout)
    m.regions_once = noisy
    heard = lambda s: datetime.fromtimestamp(clock["t"] - s).astimezone().isoformat()
    nodes = [{**node(pk, n), "last_heard": heard(600)} for pk, n in ((K9, "K9"), (TP, "TP"), (FAR, "Far"))]
    nodes.append({**node("21" * 32, "Home openHop"), "last_heard": heard(60)})
    col = make(tmp_path, nodes, m, openhop_key=True, busy=0.0)

    async def oh(endpoint, params=None, ttl=None):
        return {"utilization_percent": 0.5, "rx_count": rx["n"], "public_key": "21" * 32}
    col.mt.oh = oh
    out = run(col.run_pass())
    assert out["asked"] == 3 and out["answered"] == 3 and not out["note"]
    assert "21" * 32 not in col.state.data["nodes"]           # openHop's own node is never asked


def test_scan_request_jumps_the_queue_and_backoff_even_outside_the_window(tmp_path):
    m = FakeMesh(routes={K9: [("45c1", 1)], TP: [("45c1", 1)]}, regions={K9: ["*,nei"], TP: ["*"]})
    now = datetime.now(RG.TZ)
    win = {"window_start": f"{(now.hour + 2) % 24:02d}:00", "window_end": f"{(now.hour + 3) % 24:02d}:00"}
    col = make(tmp_path, [node(K9, "K9"), node(TP, "TP")], m, rc=win)
    col.state.node(TP).update(asked=1, fails=3, next_due=time.time() + 86400)   # backing off
    done = []

    async def hook(req, res):
        done.append((req["name"], res.get("regions"), [b["name"] for b in req["by"]]))
    col.on_request_done = hook
    r = col.request(node(TP, "TP"), "Alice", "aabbcc")
    assert r == {"position": 1, "already": False} and col.wake.is_set()
    assert col.request(node(TP, "TP"), "Bob", None)["already"]                  # second asker joins
    out = run(col.run_pass())
    assert out["asked"] == 1 and out["answered"] == 1                            # only the request, K9 waits
    assert done == [("TP", ["*"], ["Alice", "Bob"])] and col.requests() == []
    assert "recent" in col.request(node(TP, "TP"), "Carol", None)                # answered < 1 h ago


def test_scan_request_limits_and_expiry(tmp_path):
    col = make(tmp_path, [], FakeMesh(), rc={"requests_per_sender_per_day": 2, "max_pending_requests": 3})
    col.request(node(K9, "K9"), "Alice", None)
    col.request(node(TP, "TP"), "alice", None)
    with pytest.raises(ValueError, match="scan requests for today"):
        col.request(node(FAR, "Far"), "ALICE", None)
    col.request(node(FAR, "Far"), "Bob", None)
    with pytest.raises(ValueError, match="queue is full"):
        col.request(node("ab" * 32, "X"), "Carol", None)
    done = []

    async def hook(req, res):
        done.append(res["outcome"])
    col.on_request_done = hook
    for r in col.requests():
        r["ts"] -= 2 * 86400
    run(col._expire_requests(time.time()))
    assert col.requests() == [] and len(done) == 3 and done[0].startswith("expired")


def test_pick_repeater_and_regions_text():
    from app.main import pick_repeater, regions_text
    from app import tools as T
    nodes = [{"public_key": "AB" * 32, "name": "Example.Net R5"}, {"public_key": "ab12" + "0" * 60, "name": "R50"},
             {"public_key": "cd" * 32, "name": "Sonic"}]
    assert pick_repeater(nodes, "example.net r5")["name"] == "Example.Net R5"
    assert pick_repeater(nodes, "sonic")["public_key"] == "cd" * 32
    assert pick_repeater(nodes, "cdcd")["name"] == "Sonic"
    with pytest.raises(T.ToolError, match="matches 2"):
        pick_repeater(nodes, "r5")
    with pytest.raises(T.ToolError, match="no repeater"):
        pick_repeater(nodes, "nowhere")
    assert regions_text(["*"]) == "no named flood regions (only *)"
    assert regions_text(["*", "us-in", "nei"]) == "us-in, nei (+ *)"
    assert "scan_repeater" in T.enabled_tools({"mesh_data": True, "_region_requests": True})
    assert "scan_repeater" not in T.enabled_tools({"mesh_data": True})


def test_window_times_round_trip_through_yaml(tmp_path):
    """An unquoted 22:00 in YAML reads back as 1320 (base 60): saving must quote it, reading must cope either way."""
    from app.schema import hhmm
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(CFG) + "region_collector:\n  window_end: 10:30\n")
    cfg = Config(p, data_dir=tmp_path / "data")
    assert cfg.value("region_collector.window_end") == "10:30"          # legacy unquoted value still works
    for v in ("22:00", "7:05", "00:00", "23:45"):
        cfg.set_values({"region_collector.window_start": v})
        assert Config(p, data_dir=tmp_path / "data").value("region_collector.window_start") == hhmm(v)
    assert '"23:45"' in p.read_text()
    for bad in ("24:00", "9", "ab:cd", "12:60"):
        with pytest.raises(ValueError):
            cfg.set_values({"region_collector.window_start": bad})
    assert RG.parse_hhmm(1320) == 1320 and RG.parse_hhmm("22:00") == 1320


def test_ignore_window_runs_any_time(tmp_path):
    m = FakeMesh(routes={K9: [("45c1", 1)]}, regions={K9: ["*"]})
    now = datetime.now(RG.TZ)
    win = {"window_start": f"{(now.hour + 2) % 24:02d}:00", "window_end": f"{(now.hour + 3) % 24:02d}:00",
           "ignore_window": True}
    col = make(tmp_path, [node(K9, "K9")], m, rc=win)
    assert run(col.run_pass())["answered"] == 1
    st = col.status()
    assert st["ignore_window"] and st["in_window"] is True
