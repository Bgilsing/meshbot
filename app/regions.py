"""Region collector: asks repeaters, over the radio, which regions (scopes) they serve, and publishes each answer to
CoreScope on its client-regions MQTT topic (meshcore/client/<companion key>/regions, needs clientRegions enabled).

One repeater at a time, inside a time window, only while the mesh is quiet. Repeaters answer the anonymous REGIONS
request only over a direct route, so a route is learned by flooding a guest login first. A route is trusted only
after a request over it got an answer, and only if its first hop is one of the allowed home repeaters. Silence is
classified with one status probe: a status answer means the repeater is reachable but doesn't answer REGIONS (old
firmware); no status means the route is bad, so it is dropped and re-learned by flooding next time. Every repeater
backs off exponentially after failures. State lives in data/regions.json so restarts keep it.

People can also ask the bot to scan a repeater (the scan_repeater tool): the request skips that repeater's backoff, goes
first in the next pass (outside the window too, if allowed) and the result is handed to `on_request_done`, which DMs
the requester."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import atomic_write

log = logging.getLogger("meshbot.regions")

SECTION = "region_collector"
TZ = ZoneInfo("America/Indiana/Indianapolis")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
TRUNCATE_HINT = 150   # region CSV this long may have been cut by the firmware's reply budget


# ---------- pure helpers (unit-tested) ----------
def parse_hhmm(s: str) -> int:
    """'HH:MM' (or minutes after midnight, how YAML 1.1 reads an unquoted 22:00) -> minutes after midnight.
    Raises ValueError."""
    if isinstance(s, int) and not isinstance(s, bool):
        if not 0 <= s < 1440:
            raise ValueError(f"bad time {s!r}, use HH:MM")
        return s
    h, _, m = str(s).strip().partition(":")
    h, m = int(h), int(m or 0)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"bad time {s!r}, use HH:MM")
    return h * 60 + m


def in_window(now: float, start: str, end: str, days: list[str] | None = None) -> bool:
    """True when local time `now` is inside [start, end). start == end = all day. A window may cross midnight;
    then the day check applies to the day the window started."""
    t = datetime.fromtimestamp(now, TZ)
    mins = t.hour * 60 + t.minute
    a, b = parse_hhmm(start), parse_hhmm(end)
    if a == b:
        inside, day = True, t
    elif a < b:
        inside, day = a <= mins < b, t
    else:
        inside = mins >= a or mins < b
        day = t if mins >= a else datetime.fromtimestamp(now - 86400, TZ)
    if not inside:
        return False
    days = [d.strip().lower()[:3] for d in (days or []) if str(d).strip()]
    return not days or DAYS[day.weekday()] in days


def split_hops(path_hex: str, hash_mode: int) -> list[str]:
    w = 2 * (max(int(hash_mode or 0), 0) + 1)
    p = (path_hex or "").lower()
    return [p[i:i + w] for i in range(0, len(p) - len(p) % w, w)]


def first_hop_ok(hops: list[str], allowed: list[str]) -> bool:
    """Route must start at one of `allowed` (hex key prefixes). A zero-hop route has no first hop: allowed.
    Empty `allowed` = any first hop."""
    allowed = [a.strip().lower() for a in allowed or [] if a.strip()]
    if not hops or not allowed:
        return True
    h = hops[0]
    return any(h.startswith(a) or a.startswith(h) for a in allowed)


def backoff_s(fails: int, first_h: float, cap_days: float) -> float:
    return min(first_h * 3600 * (2 ** max(fails - 1, 0)), cap_days * 86400)


def payload(target: str, regions: list[str], text: str, clock: int | None, now: float) -> dict:
    """CoreScope client-regions message (docs/client-regions.md)."""
    out = {"type": "REGIONS",
           "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds")
           .replace("+00:00", "Z"),
           "target": target.lower(), "regions": list(regions), "truncated": len(text) >= TRUNCATE_HINT}
    if clock is not None:
        out["repeater_clock"] = int(clock)
    return out


# ---------- state ----------
class RegionState:
    """data/regions.json: {"nodes": {pubkey: {...}}, "outbox": [unpublished payloads]}."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        try:
            self.data = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = {}
        self.data.setdefault("nodes", {})
        self.data.setdefault("outbox", [])
        self.data.setdefault("requests", [])   # [{pk, name, ts, by: [{name, key}]}] waiting for a scan
        self.data.setdefault("req_log", [])    # [[ts, sender]] for the per-sender daily cap
        for pk in [k for k, v in self.data["nodes"].items() if not v.get("asked")]:
            del self.data["nodes"][pk]  # never asked: nothing worth keeping

    def peek(self, pk: str) -> dict:
        """A repeater's state without creating it."""
        return self.data["nodes"].get(pk) or {}

    def node(self, pk: str) -> dict:
        return self.data["nodes"].setdefault(pk, {"fails": 0, "next_due": 0})

    def save(self) -> None:
        with self._lock:
            try:
                atomic_write(self.path, json.dumps(self.data, indent=1))
            except OSError as e:
                log.warning("could not save %s: %s", self.path, e)


# ---------- collector ----------
class RegionCollector:
    def __init__(self, cfg, mesh, meshtools, data_dir: Path, bot_busy=None, publisher=None):
        self.cfg, self.mesh, self.mt = cfg, mesh, meshtools
        self.state = RegionState(data_dir / "regions.json")
        self.bot_busy = bot_busy or (lambda: 0.0)   # -> time of the bot's last send/receive
        self.publisher = publisher or MqttPublisher(cfg)
        self.floods: deque = deque(maxlen=200)       # times of flood logins
        self._rx: tuple[float, int] | None = None    # last (time, openHop rx_count)
        self._home_key = ""                          # openHop's own node key (never a target)
        self._lock = asyncio.Lock()
        self.wake = asyncio.Event()                  # set by a new scan request so the loop runs a pass soon
        self.on_request_done = None                  # async (request, result) -> None, e.g. DM the requesters
        self.running = False
        self.last: dict = {}
        self.error = ""

    def c(self) -> dict:
        return self.cfg.section(SECTION)

    # ----- scan requests -----
    def requests(self) -> list[dict]:
        return self.state.data["requests"]

    def request(self, node: dict, sender: str, key: str | None) -> dict:
        """Queue a scan of `node` for `sender`. Returns {"position", "already"} or, when it answered within the
        last hour, {"recent": state}. Raises ValueError with a reason to tell the asker."""
        c = self.c()
        pk, now = str(node["public_key"]).lower(), time.time()
        st = self.state.peek(pk)
        if st.get("regions") is not None and now - float(st.get("answered") or 0) < 3600:
            return {"recent": st}
        who = sender.strip().lower()
        log_ = self.state.data["req_log"] = [r for r in self.state.data["req_log"] if now - r[0] < 86400]
        reqs = self.requests()
        mine = next((r for r in reqs if r["pk"] == pk), None)
        if mine:
            if who and not any(b["name"].lower() == who for b in mine["by"]):
                mine["by"].append({"name": sender, "key": key})
                self.state.save()
            return {"position": reqs.index(mine) + 1, "already": True}
        if who and sum(1 for r in log_ if r[1] == who) >= int(c["requests_per_sender_per_day"]):
            raise ValueError(f"you've used your {c['requests_per_sender_per_day']} scan requests for today")
        if len(reqs) >= int(c["max_pending_requests"]):
            raise ValueError("the scan queue is full right now; try again later")
        reqs.append({"pk": pk, "name": str(node.get("name") or pk[:8]), "ts": now,
                     "lat": node.get("lat"), "lon": node.get("lon"),
                     "by": [{"name": sender, "key": key}] if who else []})
        log_.append([now, who])
        self.state.save()
        self.wake.set()
        log.info("scan requested for %s (%s) by %s", node.get("name"), pk[:8], sender or "?")
        return {"position": len(reqs), "already": False}

    async def _finish_request(self, req: dict, res: dict) -> None:
        if req in self.requests():
            self.requests().remove(req)
        self.state.save()
        if self.on_request_done:
            try:
                await self.on_request_done(req, res)
            except Exception as e:
                log.warning("scan request reply for %s failed: %s", req.get("name"), e)

    async def _expire_requests(self, now: float) -> None:
        limit = float(self.c()["request_expire_h"]) * 3600
        for r in [r for r in self.requests() if now - float(r["ts"]) > limit]:
            await self._finish_request(r, {"outcome": "expired: the mesh never got quiet enough"})

    # ----- gates -----
    async def quiet(self) -> str:
        """'' when the mesh is quiet enough to transmit, else why not."""
        c = self.c()
        if not self.cfg.enabled:
            return "bot transmit switch is off"
        if not self.mesh.connected:
            return "companion not connected"
        idle = time.time() - float(self.bot_busy() or 0)
        if idle < float(c["quiet_after_bot_s"]):
            return f"bot was active {idle:.0f}s ago"
        cap = int(self.cfg.value("mesh.radio_max_per_hour"))
        if self.mt.radio_used_last_hour() > cap - int(c["reserve_for_bot"]):
            return "the bot is using its radio budget"
        if self.flood_count() >= int(c["max_floods_per_hour"]):
            return "flood login cap reached"
        st = await self._stats()
        if st is None:
            return ""  # no openHop stats: only the bot-activity and budget gates apply
        util = st.get("utilization_percent")
        if isinstance(util, (int, float)) and util > float(c["max_airtime_pct"]):
            return f"airtime {util:.1f}% > {float(c['max_airtime_pct']):g}%"
        rx, now = st.get("rx_count"), time.time()
        if isinstance(rx, int):
            prev, self._rx = self._rx, (now, rx)
            if prev and 10 <= now - prev[0] <= 900 and rx >= prev[1]:
                per_min = (rx - prev[1]) / ((now - prev[0]) / 60)
                if per_min > float(c["max_rx_per_min"]):
                    return f"mesh busy ({per_min:.1f} packets/min)"
        return ""

    async def _stats(self) -> dict | None:
        if not self.cfg.openhop_api_key:
            return None
        try:
            st = await self.mt.oh("stats", ttl=0)
        except Exception as e:
            log.debug("openHop stats unavailable: %s", e)
            return None
        if st.get("public_key"):
            self._home_key = str(st["public_key"]).lower()
        return st

    async def settle(self, wait: float) -> None:
        """Wait `wait` seconds, restarting the packet count after the first few, so the rate the quiet check sees
        covers only the quiet end of the wait (at most 30 s), not the echoes of our own flood login and replies."""
        pre = max(min(5.0, wait / 3), wait - 30.0)
        window = wait - pre
        await asyncio.sleep(pre)
        st = await self._stats()
        if st is not None and isinstance(st.get("rx_count"), int):
            self._rx = (time.time(), st["rx_count"])
        await asyncio.sleep(window)

    def flood_count(self) -> int:
        now = time.time()
        return sum(1 for t in self.floods if now - t < 3600)

    # ----- targets -----
    async def targets(self, now: float) -> list[dict]:
        c = self.c()
        nodes = await self.mt.nodes()
        excl = [x.strip().lower() for x in c["exclude"] if x.strip()]
        me = (self.mesh.self_key or "")
        out = []
        for n in nodes:
            pk = str(n.get("public_key") or "").lower()
            name = str(n.get("name") or "")
            if n.get("role") != "repeater" or len(pk) != 64 or pk in (me, self._home_key) or name.startswith("🚫"):
                continue
            if any(pk.startswith(x) or name.lower() == x for x in excl):
                continue
            heard = _ts(n.get("last_heard") or n.get("last_seen"))
            if heard is None or now - heard > float(c["heard_within_days"]) * 86400:
                continue
            st = self.state.peek(pk)
            if now < float(st.get("next_due") or 0):
                continue
            tier = 0 if not st.get("asked") else 1 if st.get("fails") else 2
            out.append({**n, "public_key": pk, "_tier": tier})
        hops = {}
        for n in out:  # nearest first: the companion's last advert path (local lookup, nothing sent)
            try:
                a = await self.mesh.advert_path(n["public_key"])
            except Exception:
                a = None
            hops[n["public_key"]] = a["path_len"] if a else 99
        out = [n for n in out if hops[n["public_key"]] == 99 or hops[n["public_key"]] <= int(c["max_hops"]) + 2]
        out.sort(key=lambda n: (n["_tier"], hops[n["public_key"]],
                                float(self.state.peek(n["public_key"]).get("answered") or 0)))
        return out

    # ----- one pass -----
    async def run_pass(self, ignore_window: bool = False) -> dict:
        if self._lock.locked():
            return {"note": "already running"}
        async with self._lock:
            self.running = True
            try:
                out = await self._pass(ignore_window)
            finally:
                self.running = False
            self.last = {**out, "ts": time.time()}
            self.state.save()
            return out

    async def _pass(self, ignore_window: bool) -> dict:
        self.cfg.reload()
        c = self.c()
        now = time.time()
        out = {"asked": 0, "answered": 0, "published": 0, "note": ""}
        await self._expire_requests(now)
        in_win = ignore_window or c["ignore_window"] or in_window(now, c["window_start"], c["window_end"], c["days"])
        reqs = list(self.requests()) if c["user_requests"] else []
        if not in_win and not (reqs and c["requests_anytime"]):
            return {**out, "note": "outside the time window"}
        out["published"] += await self.flush_outbox()
        await self.settle(30.0)  # fresh packet-rate baseline (also learns openHop's own key)
        why = await self.quiet()
        if why:
            return {**out, "note": why}
        requested = {r["pk"]: r for r in reqs}
        todo = [{"public_key": r["pk"], "name": r["name"], "role": "repeater", "lat": r.get("lat"),
                 "lon": r.get("lon"), "_request": r} for r in reqs]
        if in_win:
            todo += [n for n in await self.targets(now) if n["public_key"] not in requested]
        out["due"] = len(todo)
        for i, node in enumerate(todo[:max(int(c["max_targets_per_run"]), len(reqs))]):
            if i:
                await self.settle(float(c["target_gap_s"]))
                self.cfg.reload()
                c = self.c()
                why = await self.quiet()
                if why:
                    out["note"] = f"stopped: {why}"
                    break
            res = await self.collect(node)
            out["asked"] += 1
            if res.get("regions") is not None:
                out["answered"] += 1
                out["published"] += await self.publish(res["payload"])
            self.state.save()
            if node.get("_request"):
                await self._finish_request(node["_request"], res)
        return out

    # ----- one repeater -----
    async def collect(self, node: dict) -> dict:
        """Get one repeater's regions. Records the outcome in state; returns {"outcome", "regions"?, "payload"?}."""
        c = self.c()
        pk, name = node["public_key"], str(node.get("name") or node["public_key"][:8])
        st = self.state.node(pk)
        st.update(name=name, asked=time.time())
        res = {"outcome": "error"}
        async with self.mt._radio_lock:
            t0 = time.time()
            try:
                res = await self._collect(node, st, c)
            except Exception as e:
                res = {"outcome": f"error: {type(e).__name__}: {e}"[:160]}
            finally:
                await self.mesh.reset_path(pk)  # leave the contact on flood for the bot's own tools
                self.mt.radio_log.append((t0, "regions", name, res["outcome"][:120]))
        ok = res.get("regions") is not None
        if ok:
            st.update(fails=0, answered=time.time(), regions=res["regions"], clock=res.get("clock"),
                      next_due=time.time() + float(c["refresh_days"]) * 86400 * random.uniform(0.9, 1.1))
        else:
            st["fails"] = int(st.get("fails") or 0) + 1
            first = float(c["retry_backoff_h"]) * (4 if res["outcome"] == "no regions reply" else 1)
            st["next_due"] = time.time() + backoff_s(st["fails"], first, float(c["max_backoff_days"]))
        st["outcome"] = res["outcome"]
        log.info("regions %s (%s): %s%s", name, pk[:8], res["outcome"],
                 f" {','.join(res['regions'])}" if ok else "")
        return res

    async def _collect(self, node: dict, st: dict, c: dict) -> dict:
        pk = node["public_key"]
        allowed = list(c["allowed_first_hops"])
        timeout = float(c["request_timeout_s"])
        await self.mesh.ensure_contact(node)
        contact = await self.mesh.get_contact(pk)
        route = st.get("route") if st.get("trusted") else None
        if route and contact and first_hop_ok(split_hops(route["path"], route["mode"]), allowed):
            if not await self.mesh.set_path(contact, route["path"], route["mode"]):
                route = None
        else:
            route = None
        if route is None:
            route = await self._learn_route(node, c, allowed)
            if isinstance(route, str):
                st.update(trusted=False, route=None)
                return {"outcome": route}
        contact = await self.mesh.get_contact(pk)
        st["route"] = route
        hops = split_hops(route["path"], route["mode"])
        tries = int(c["region_attempts"])
        for n in range(tries):
            if n:
                await asyncio.sleep(float(c["retry_gap_s"]))
            r = await self.mesh.regions_once(contact, timeout)
            if r is not None:
                st["trusted"] = True
                return {"outcome": f"ok ({len(hops)} hops)", "regions": r["regions"], "clock": r["clock"],
                        "payload": payload(pk, r["regions"], r["text"], r["clock"], time.time())}
        # Silence: is the route dead, or does the repeater just not answer REGIONS?
        await asyncio.sleep(float(c["retry_gap_s"]))
        alive = await self.mesh.status_once(pk, timeout)
        fails = int(st.get("route_fails") or 0) + (0 if alive else 1)
        st["route_fails"] = fails
        if not alive and fails >= int(c["distrust_after"]):
            st.update(trusted=False, route=None, route_fails=0)
            return {"outcome": "no reply; route distrusted"}
        if alive:
            st["route_fails"] = 0
            return {"outcome": "no regions reply"}
        return {"outcome": "no reply"}

    async def _learn_route(self, node: dict, c: dict, allowed: list[str]) -> dict | str:
        """Flood a guest login so the companion learns a fresh direct route. Returns {"path", "mode"} or a reason."""
        pk = node["public_key"]
        pw = self.mt.guest_password(str(node.get("name") or ""))
        for n in range(2):  # a second flood if the first route comes back through a disallowed first hop
            if self.flood_count() >= int(c["max_floods_per_hour"]):
                return "flood login cap reached"
            self.floods.append(time.time())
            try:
                await self.mesh.login(pk, pw, float(c["login_timeout_s"]) * int(c["login_attempts"]),
                                      int(c["login_attempts"]))
            except PermissionError:
                return "login refused (guest password?)"
            except (TimeoutError, asyncio.TimeoutError):
                return "no login reply"
            finally:
                try:
                    await self.mesh.logout(pk)
                except Exception:
                    pass
            ct = await self.mesh.get_contact(pk) or {}
            mode = int(ct.get("out_path_hash_mode") or 0)
            path = str(ct.get("out_path") or "")
            if int(ct.get("out_path_len", -1)) < 0:
                return "login ok but no route learned"
            hops = split_hops(path, mode)
            if len(hops) > int(c["max_hops"]):
                return f"route too long ({len(hops)} hops)"
            if first_hop_ok(hops, allowed):
                return {"path": path, "mode": mode}
            log.info("regions %s: route starts at %s, not an allowed first hop; flooding again",
                     node.get("name"), hops[0])
            await self.mesh.reset_path(pk)
        return f"route rejected (first hop {hops[0]})"

    # ----- publishing -----
    async def publish(self, msg: dict) -> int:
        """Publish now; on failure keep it in the outbox for the next pass. Returns 1 when published."""
        if await self._send(msg):
            return 1
        self.state.data["outbox"] = (self.state.data["outbox"] + [msg])[-500:]
        return 0

    async def flush_outbox(self) -> int:
        box, self.state.data["outbox"] = self.state.data["outbox"], []
        done = 0
        for i, msg in enumerate(box):
            if await self._send(msg):
                done += 1
            else:
                self.state.data["outbox"] = box[i:] + self.state.data["outbox"]
                break
        return done

    async def _send(self, msg: dict) -> bool:
        me = self.mesh.self_key
        if not me:
            return False
        try:
            await self.publisher.publish(f"meshcore/client/{me}/regions", json.dumps(msg))
            self.error = ""
            return True
        except Exception as e:
            self.error = f"MQTT publish failed: {type(e).__name__}: {e}"[:200]
            log.warning("%s", self.error)
            return False

    # ----- status for the dashboard -----
    def status(self) -> dict:
        c = self.c()
        nodes = self.state.data["nodes"]
        now = time.time()
        return {"enabled": bool(c["enabled"]), "running": self.running,
                "window": f"{c['window_start']}-{c['window_end']}", "ignore_window": bool(c["ignore_window"]),
                "in_window": True if c["ignore_window"] else _safe_window(now, c),
                "answered": sum(1 for s in nodes.values() if s.get("regions") is not None),
                "failing": sum(1 for s in nodes.values() if s.get("fails")),
                "known": len(nodes), "outbox": len(self.state.data["outbox"]),
                "floods_last_hour": self.flood_count(), "last": self.last or None, "error": self.error or None,
                "requests": [{"name": r["name"], "ts": r["ts"], "by": [b["name"] for b in r["by"]]}
                             for r in self.requests()]}

    def table(self) -> list[dict]:
        rows = [{"key": pk, **s} for pk, s in self.state.data["nodes"].items()]
        return sorted(rows, key=lambda r: (r.get("regions") is None, str(r.get("name") or "")))


def _safe_window(now: float, c: dict) -> bool | None:
    try:
        return in_window(now, c["window_start"], c["window_end"], c["days"])
    except ValueError:
        return None


def _ts(v) -> float | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class MqttPublisher:
    """Publishes with a short-lived connection per call (passes are minutes apart)."""

    def __init__(self, cfg):
        self.cfg = cfg

    async def publish(self, topic: str, text: str) -> None:
        import aiomqtt
        c = self.cfg.section(SECTION)
        user = str(c["mqtt_username"] or "") or None
        pw = self.cfg.secrets.get("region_mqtt_password") or None
        async with aiomqtt.Client(hostname=str(c["mqtt_host"]), port=int(c["mqtt_port"]), username=user,
                                  password=pw, identifier=f"meshbot-regions-{random.randrange(1 << 30):x}",
                                  timeout=15) as client:
            await client.publish(topic, text, qos=1, retain=False)
