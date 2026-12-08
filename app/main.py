"""meshbot: an LLM that listens on MeshCore channels (through openHop) and answers when it judges it should."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime

import httpx

from . import geo
from .brain import Brain, Decision
from .callsign import callsign_in
from .compress import blen, clean, cut_bytes, decorate, fit, paginate, part_budget
from . import engagement as E
from . import tools as T
from .config import DATA, Config, atomic_write, bootstrap, dm_name, is_dm, load_prompt
from .features import CLOSED, FeatureList, asks
from .history import History, Msg
from .links import LinkStore
from .mailer import MailError, Mailer
from .profiles import (NotOwner, ProfileStore, describe, email_ready, email_state, key as profile_key, mask_email,
                       public_view, same_key, valid_email)
from . import resources as R
from .mesh import Incoming, Mesh
from .meshdata import MeshTools, ago as ago_text
from .regions import RegionCollector
from .public import GROUPS

log = logging.getLogger("meshbot")

DECISIONS = DATA / "decisions.jsonl"
STATE = DATA / "state.json"  # small runtime state that survives restarts (last advert)
# Channel modes: "announce" = the bot's own posts (repeater alerts, channel tips) go out, but it never replies there.
# In announce mode the bot still answers someone who calls it directly (@[Bot] ..., which is also how a MeshCore
# reply to one of its messages starts) and ignores everything else.
POST_MODES = ("live", "announce")  # scheduled announcements transmit
PAGES_TTL = 1800  # unsent pages of a long answer are dropped after this many seconds without a "more"
RA_MAX_SEEN, RA_MAX_PENDING = 5000, 50  # repeater alerts: keys remembered / held for the next post


def bearing(a: tuple[float, float], b: tuple[float, float]) -> str:
    """Compass point (N, NE...) from a to b."""
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    y = math.sin(lo2 - lo1) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(lo2 - lo1)
    return T._compass(math.degrees(math.atan2(y, x)))


def more_request(text: str, bot_name: str) -> int | None:
    """None unless the message only asks for the next page: "more", "next", "@Bot more", "page 3"...
    Returns 0 for "the next page", or the page number asked for."""
    t = re.sub(r"^@?\[?" + re.escape(bot_name.lower()) + r"\]?[\s:,]*", "", (text or "").strip().lower())
    m = re.fullmatch(r"(?:(?:more|next)(?: page)?(?: please)?|please more|continue|go on|page\s*(\d{1,2}))"
                     r"[\s.!?]*", t)
    if not m:
        return None
    return int(m.group(1)) if m.group(1) else 0


def calls_bot(text: str, bot_name: str) -> bool:
    """True when a message calls the bot directly: '@[Bot] ...' (a mention or a reply), '@Bot ...' or 'Bot: ...'."""
    t, b = (text or "").strip().lower(), bot_name.lower()
    return f"@[{b}]" in t or bool(re.match(r"@?" + re.escape(b) + r"\b", t))


def may_answer(ch: dict, text: str, bot_name: str) -> bool:
    """Whether this conversation's mode lets the bot answer this message at all."""
    mode = ch.get("mode")
    return mode != "off" and (mode != "announce" or calls_bot(text, bot_name))


def addressed_elsewhere(text: str, bot_name: str) -> str:
    """The @[Name] mentions in a channel message when they're all other people and the bot isn't named; else ''."""
    names = re.findall(r"@\[([^\]]+)\]", text or "")
    if not names or bot_name.lower() in (text or "").lower():
        return ""
    return ", ".join(names)


def help_request(text: str, bot_name: str) -> bool:
    """True when the message only asks what the bot can do: "help", "@Bot commands", "Bot: ?", "what can you do"."""
    t = re.sub(r"^@?\[?" + re.escape(bot_name.lower()) + r"\]?[\s:,]*", "", (text or "").strip().lower())
    return bool(re.fullmatch(r"(?:[/!]?(?:help|commands|menu)(?: please)?|what can you do|\?)[\s.!?]*", t))


def channels_request(text: str, bot_name: str) -> bool:
    """True when the message only asks for the active channel list: "channels", "/channels", "active channels"."""
    t = re.sub(r"^@?\[?" + re.escape(bot_name.lower()) + r"\]?[\s:,]*", "", (text or "").strip().lower())
    return bool(re.fullmatch(r"(?:[/!]?channels(?: list)?|(?:list|active|show)(?: the)?(?: active)? channels)"
                             r"(?: please)?[\s.!?]*", t))


def profile_link_request(text: str, bot_name: str) -> bool:
    """True when the message only asks for the profile edit link: "edit my profile", "profile link", "/profile"."""
    t = re.sub(r"^@?\[?" + re.escape(bot_name.lower()) + r"\]?[\s:,]*", "", (text or "").strip().lower())
    return bool(re.fullmatch(r"(?:[/!]profile|(?:my )?profile (?:link|page|edit)|edit (?:my )?profile)"
                             r"(?: please)?[\s.!?]*", t))


def clean_name(s) -> str:
    return " ".join(str(s or "").split())[:40]


def email_request(text: str, bot_name: str) -> tuple[str, str] | None:
    """(recipient, message) for "email Bob: running late" (also "mail", "e-mail", "email to Bob: ..."); else None."""
    t = re.sub(r"^@?\[?" + re.escape(bot_name) + r"\]?[\s:,]*", "", (text or "").strip(), flags=re.I)
    m = re.fullmatch(r"(?:e-?mail|mail)\s+(?:to\s+)?([^:\n]{1,40}?)\s*:\s*(\S.*)", t, flags=re.I | re.S)
    return (m.group(1).strip(), m.group(2).strip()) if m else None


def email_code_request(text: str, bot_name: str) -> str | None:
    """The code in "confirm 482913" (also "code 482913", "confirm code: 482 913"); None for anything else."""
    t = re.sub(r"^@?\[?" + re.escape(bot_name.lower()) + r"\]?[\s:,]*", "", (text or "").strip().lower())
    m = re.fullmatch(r"(?:confirm|code|verify)(?: (?:email|code|my email))?[\s:]*(\d[\d \-]{4,8}\d)[\s.!]*", t)
    code = re.sub(r"\D", "", m.group(1)) if m else ""
    return code if len(code) == 6 else None


def ping_request(text: str, bot_name: str) -> bool:
    """True when the message is only a ping: "ping", "/ping", "!ping", "@Bot ping"."""
    t = re.sub(r"^@?\[?" + re.escape(bot_name.lower()) + r"\]?[\s:,]*", "", (text or "").strip().lower())
    return bool(re.fullmatch(r"[/!]?ping[\s.!?]*", t))


def pong_text(sender: str, hops: int | None, heard: dict, limit: int, mention: bool) -> str:
    """'@[Alice] pong: 2 hops, via A > B, heard by Hilltop at 7.5dB, 8 repeaters relayed, 3 observers' in at most
    `limit` bytes; the least important facts are dropped first when it doesn't fit. The SNR is the sender's own
    signal at an observer that heard them directly, never the bot's radio (that only measures its last hop)."""
    facts = []   # (text, rank): when it doesn't fit, the highest rank goes first
    if hops is not None:
        facts.append(("direct" if hops == 0 else f"{hops} hop{'' if hops == 1 else 's'}", 0))
    if heard.get("via"):
        facts.append((f"via {heard['via']}", 4))
    d = heard.get("direct") or {}
    if d.get("name"):
        facts.append((f"heard by {d['name']}" + (f" at {d['snr']:g}dB" if d.get("snr") is not None else ""), 1))
    if heard.get("relays"):
        n = heard["relays"]
        facts.append((f"{n} repeater{'' if n == 1 else 's'} relayed", 2))
    if heard.get("observers"):
        n = heard["observers"]
        facts.append((f"{n} observer{'' if n == 1 else 's'}", 3))
    for head in ([f"@[{sender}] pong"] if mention else []) + ["pong"]:
        keep = list(facts)
        while True:
            text = head + (": " + ", ".join(t for t, _ in keep) if keep else "")
            if blen(text) <= limit or not keep:
                break
            keep.remove(max(keep, key=lambda f: f[1]))  # the route first (longest), the hop count last
        if blen(text) <= limit:
            return text
    return "pong"


def status_label(status: str) -> str:
    """A feature request status as the public page names it ("approved" -> "Planned")."""
    return dict(GROUPS).get(status) or str(status).capitalize()


def msg_dict(m: Msg) -> dict:
    return {"ts": m.ts, "sender": m.sender, "text": m.text, "own": m.own}


class LogBuffer(logging.Handler):
    """Last N log lines, for the web UI."""

    def __init__(self, n: int = 500):
        super().__init__()
        self.lines: deque = deque(maxlen=n)
        self.seq = 0
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record):
        self.seq += 1
        self.lines.append((self.seq, record.levelname, self.format(record)))


def regions_text(regions: list[str]) -> str:
    named = [r for r in regions if r != "*"]
    if not named:
        return "no named flood regions (only *)"
    return ", ".join(named) + (" (+ *)" if "*" in regions else "")


def pick_repeater(nodes: list[dict], q: str) -> dict:
    """The repeater meant by `q`: exact name, then hex key prefix (4+), then a unique name substring."""
    ql = q.lower().strip()
    hits = [n for n in nodes if str(n.get("name") or "").lower() == ql]
    if not hits and len(ql) >= 4 and all(ch in "0123456789abcdef" for ch in ql):
        hits = [n for n in nodes if str(n["public_key"]).lower().startswith(ql)]
    if not hits:
        hits = [n for n in nodes if ql in str(n.get("name") or "").lower()]
    if len(hits) == 1:
        return {**hits[0], "public_key": str(hits[0]["public_key"]).lower()}
    if not hits:
        raise T.ToolError(f"no repeater called {q!r} on the map")
    names = ", ".join(sorted(str(n.get("name")) for n in hits)[:6])
    raise T.ToolError(f"{q!r} matches {len(hits)} repeaters ({names}); which one?")


class Bot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.history = History(DATA / "history.db")
        self.brain = Brain(cfg)
        self.mesh = Mesh(cfg, self.on_message)
        self.meshtools = MeshTools(cfg, self.mesh)
        self.brain.meshtools = self.meshtools
        self.gen: dict[str, int] = defaultdict(int)       # bumps on every new message per channel
        self.timers: dict[str, asyncio.Task] = {}
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.sent: list[tuple[float, str, str]] = []       # (time, channel, trigger sender) per reply
        self.last_reply: dict[str, float] = {}
        self.started = time.time()
        self.llm_status: dict = {}                         # last call: ok/error, latency, time
        self.logbuf: LogBuffer | None = None
        self.dm_keys: dict[str, str] = {}                  # "@Name" -> sender key prefix (where DM replies go)
        self.adverts: deque = deque(maxlen=10)             # (time, source, flood, error|None)
        self.state = self._load_state()
        # name -> {"pages", "next", "ts"} of a long answer; kept in state.json so a restart doesn't lose "more"
        self.pages: dict[str, dict] = self.state.setdefault("pages", {})
        for k in [k for k, p in self.pages.items() if time.time() - float(p.get("ts") or 0) > PAGES_TTL]:
            self.pages.pop(k)
        self.brain.advert_hook = self.request_advert
        self.features = FeatureList(DATA / "features.json")
        self.brain.feature_hook = self.log_feature
        self.brain.feature_note_hook = self.note_feature
        self.profiles = ProfileStore(DATA / "profiles.json")
        self.brain.profile_hook = self.profile_tool
        self.links = LinkStore(DATA / "links.json")
        self.brain.profile_link_hook = self.profile_link_tool
        self.mailer = Mailer(self.cfg, DATA)
        self.brain.email_hook = self.email_tool
        self.brain.follow_hook = self.follow_feature
        self.resources = R.STORE = R.ResourceList(DATA / "resources.json")  # hamtools resources reads R.STORE
        self.notify_tasks: set[asyncio.Task] = set()       # follower DMs in flight (kept so they aren't GC'd)
        self.ra_last: dict = {}                            # last repeater alert check summary (Dashboard)
        self._ra_err = ""                                  # last repeater alert loop error (logged once)
        self._ra_lock = asyncio.Lock()
        self.engagement = E.Engagement(DATA / "engagement.json")
        self.last_activity = 0.0                           # last live message heard or sent (region collector)
        self.persona_last: dict[str, float] = {}           # node name (lower) -> time of its last persona line
        self.ping_last: dict[str, float] = {}              # node name (lower) -> time of its last pong
        self.regions = RegionCollector(cfg, self.mesh, self.meshtools, DATA, bot_busy=self.busy_since)
        self.regions.on_request_done = self.region_request_done
        self.brain.region_hook = self.region_request
        self._rc_err = ""
        self._rc_task: asyncio.Task | None = None

    # ---------- small persistent state ----------
    def _load_state(self) -> dict:
        try:
            return json.loads(STATE.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save_state(self) -> None:
        try:
            atomic_write(STATE, json.dumps(self.state, indent=1))
        except OSError as e:
            log.warning("could not save %s: %s", STATE, e)

    def conversation(self, name: str) -> dict | None:
        """Settings for a channel name or a DM conversation ("@Name")."""
        if is_dm(name):
            return self.cfg.dm_profile(name[1:])
        return self.cfg.channel_by_name(name)

    # ---------- intake ----------
    async def on_message(self, inc: Incoming) -> None:
        if inc.live:
            self.last_activity = time.time()
        self.cfg.reload()
        if inc.dm:
            ch = self.cfg.dm_profile(inc.sender)
            self.dm_keys[ch["name"]] = inc.sender_key
        else:
            ch = self.cfg.channel_by_slot(inc.slot)
        if not ch:
            log.debug("message on unconfigured slot %s ignored", inc.slot)
            return
        name = ch["name"]
        if inc.sender.lower() == self.cfg.bot_name.lower():
            return  # our own packet echoed back; already stored when sent
        m = self.history.add(name, inc.sender, inc.text, snr=inc.snr, hops=inc.hops, sender_ts=inc.sender_ts)
        if m is None:
            return
        log.info("[%s] %s: %s%s", name, inc.sender, inc.text, "" if inc.live else "  (backlog)")
        if not inc.live or self.cfg.ignored(inc.sender):
            return
        ping = bool(ch.get("ping_command")) and ch.get("mode") != "off" and ping_request(inc.text, self.cfg.bot_name)
        if not ping and not may_answer(ch, inc.text, self.cfg.bot_name):
            return
        self.gen[name] += 1
        old = self.timers.get(name)
        if old and not old.done():
            old.cancel()
        if ping:  # a command, so it also answers on an announce channel without the bot being called
            asyncio.create_task(self.ping_reply(name, m))
            return
        page = self._page_wanted(name, inc.text)
        if page is not None:  # "more" (from anyone): send the next held page, no model call
            asyncio.create_task(self.next_page(name, m, page))
            return
        if more_request(inc.text, self.cfg.bot_name) is not None and (
                ch.get("dm") or self.cfg.bot_name.lower() in inc.text.lower()):
            asyncio.create_task(self.nothing_more(name, m))  # say so plainly; the model would invent a reason
            return
        if ch.get("dm") and ch.get("profiles") and self.cfg.tool_flags()["_profile_links"] \
                and profile_link_request(inc.text, self.cfg.bot_name):
            asyncio.create_task(self.profile_link_reply(name, m))  # the link itself, no model call
            return
        if ch.get("dm") and ch.get("profiles") and self.cfg.tool_flags()["_email"] \
                and email_code_request(inc.text, self.cfg.bot_name):
            asyncio.create_task(self.email_code_reply(name, m, email_code_request(inc.text, self.cfg.bot_name)))
            return
        if ch.get("dm") and ch.get("profiles") and self.cfg.tool_flags()["_email"] \
                and email_request(inc.text, self.cfg.bot_name):
            asyncio.create_task(self.email_relay_reply(name, m, *email_request(inc.text, self.cfg.bot_name)))
            return
        if ch.get("mesh_data") and channels_request(inc.text, self.cfg.bot_name):
            asyncio.create_task(self.channels_reply(name, m))  # from CoreScope's channel activity, no model call
            return
        if ch.get("help_command", True) and help_request(inc.text, self.cfg.bot_name):
            asyncio.create_task(self.help_reply(name, m))  # the list of what it can do, no model call
            return
        self.timers[name] = asyncio.create_task(self._debounce(name, self.gen[name], float(ch["debounce_s"])))

    async def _debounce(self, name: str, gen: int, delay: float) -> None:
        await asyncio.sleep(delay)
        # Evaluate in its own task so a later message's cancel() only ever hits a sleeping timer.
        asyncio.create_task(self.evaluate(name, gen))

    # ---------- thinking ----------
    def _track_llm(self, d: Decision) -> None:
        self.llm_status = {"time": time.time(), "ok": d.error is None, "error": d.error, "latency_s": d.latency_s}

    async def evaluate(self, name: str, gen: int) -> None:
        async with self.locks[name]:
            if gen != self.gen[name]:
                return
            self.cfg.reload()
            ch = self.conversation(name)
            if not ch or ch.get("mode") == "off":
                return
            msgs = self.history.recent(name, int(ch["history"]), float(ch["history_max_age_h"]))
            if ch.get("mode") == "announce":
                # Answer the latest message that called the bot, even if chatter arrived after it.
                hit = [i for i, m in enumerate(msgs) if not m.own and calls_bot(m.text, self.cfg.bot_name)]
                if not hit or any(m.own for m in msgs[hit[-1]:]):
                    return
                msgs = msgs[:hit[-1] + 1]
                ch = {**ch, "eagerness": "high"}  # it was called directly
            if not msgs or msgs[-1].own or self.cfg.ignored(msgs[-1].sender):
                return
            trigger = msgs[-1]
            ch = {**ch, **self.profile_ctx(ch, trigger.sender)}
            how = self.cfg.persona_for(trigger.sender)
            persona, before_answer = None, ""
            if how and self.cfg.value("node_personas.when") == "every message":
                persona = await self.persona_line(name, ch, gen, trigger, how)
            elif how:
                before_answer = how
            others = "" if ch.get("dm") else addressed_elsewhere(trigger.text, self.cfg.bot_name)
            if others:  # "@[Someone] ..." is for them, not us: no model call
                d = Decision(respond=False, reason=f"addressed to @{others}, not me (no model call)")
            else:
                d = await self.brain.decide(load_prompt(name, self.cfg.prompts_dir),
                                            {**ch, "_sender": trigger.sender, "_asked": trigger.text}, msgs)
                self._track_llm(d)
            rec = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), "channel": name,
                   "mode": ch.get("mode"), "eagerness": ch.get("eagerness"),
                   "model": d.model, "fallback": d.fallback, "attempts": d.attempts,
                   "trigger": {"id": trigger.id, "sender": trigger.sender, "text": trigger.text},
                   "thread": [msg_dict(m) for m in msgs],
                   "respond": d.respond, "reason": d.reason, "parts_raw": d.parts, "more_raw": d.more,
                   "raw": d.raw[:4000],
                   "latency_s": d.latency_s, "usage": d.usage, "error": d.error, "searches": d.searches,
                   "web_search": bool(ch.get("web_search"))}
            if persona:
                rec["persona"] = persona
            try:
                rec.update(await self._act(name, ch, gen, trigger, d, before_answer))
            finally:
                self._log_decision(rec, trigger.id)

    async def fit_reply(self, ch: dict, parts: list[str], more: list[str] | None = None, sender: str = "") -> dict:
        """Fit model output to packets, with one shorten re-ask if it overflows. When the model handed over a
        long answer (`more`) and paging is on, it is split into pages instead: out["pages"] holds them all and
        out["parts"] the first. A ham `sender` gets the sign-off on the very last packet; room is kept for it.
        out["_last"] is for add_tip() and is popped before logging."""
        bot, ptb, maxp = self.cfg.bot_name, int(ch["packet_text_bytes"]), int(ch["max_parts"])
        out: dict = {}
        prefix = not ch.get("dm")
        signoff = self.signoff(ch, sender, parts + (more or []))
        res = blen(signoff)
        npages = int(ch.get("more_pages") or 0)
        if npages >= 2 and (more or fit(parts, bot, ptb, maxp, False, prefix, res).overflow):
            # Extra detail, or an answer that's too long: number it over the whole answer and hold the rest
            # for "more" rather than shortening it (the model puts the most relevant facts first).
            pages = paginate(parts + (more or []), bot, ptb, maxp, npages, prefix=prefix, reserve=res)
            if len(pages) > 1:
                return self._sign({"parts": pages[0], "pages": pages, "resplit": True, "truncated": False}, signoff)
        parts = parts + (more or [])
        f = fit(parts, bot, ptb, maxp, allow_truncate=False, prefix=prefix, reserve=res)
        if f.overflow:
            shorter = await self.brain.shorten(parts, ch)
            out["shortened"] = shorter
            f = fit(shorter or parts, bot, ptb, maxp, allow_truncate=True, prefix=prefix, reserve=res)
        out.update({"parts": f.parts, "resplit": f.resplit, "truncated": f.truncated})
        return self._sign(out, signoff)

    def signoff(self, ch: dict, sender: str, parts: list[str]) -> str:
        """The ham sign-off (",73") for a sender whose name holds a callsign, or "". Never doubled, never big."""
        text = str(self.cfg.value("signoff_text") or "").strip()
        if not text or not ch.get("ham_signoff", True) or not callsign_in(sender):
            return ""
        if re.search(r"(?:^|\W)73\W*$", " ".join(parts).strip()):
            return ""
        text = (" " + text) if text[0].isalnum() else text  # "73 de X" reads as its own words
        room = part_budget(int(ch["packet_text_bytes"]), self.cfg.bot_name, 1, not ch.get("dm"))
        return text if blen(text) * 4 <= room else ""

    @staticmethod
    def _sign(out: dict, signoff: str) -> dict:
        """Put the sign-off on the last packet of the last batch (room was kept for it)."""
        batches = out.get("pages") or [out["parts"]]
        final = batches[-1]
        if not final:
            return out
        marked = sum(len(b) for b in batches) > 1
        out["_last"] = (final[-1], marked, signoff)
        if signoff:
            final[-1] = decorate(final[-1], marked, signoff=signoff)
            out["signoff"] = signoff
        return out

    def add_tip(self, ch: dict, out: dict, tip: str) -> bool:
        """Add a tip to the reply's last packet before the sign-off, only if it fits. Not on paged replies."""
        last = out.get("_last")
        if not last or not tip or out.get("pages"):
            return False
        new = decorate(last[0], last[1], tip, last[2])
        if blen(new) > part_budget(int(ch["packet_text_bytes"]), self.cfg.bot_name, 1, not ch.get("dm")):
            return False
        out["parts"][-1] = new
        return True

    def tools_here(self, ch: dict) -> list[str]:
        """Tool names on in this conversation, plus "help" when the help command is."""
        names = T.enabled_tools({**ch, **self.cfg.tool_flags()})
        return names + (["help"] if ch.get("help_command", True) else [])

    def plan_tip(self, ch: dict, sender: str, out: dict, used: set, asked: str = "") -> str:
        """Add the first-contact hint or one contextual tip when due and it fits. Returns its id or ""."""
        if not self.cfg.value("tips.enabled") or not sender or out.get("pages"):
            return ""
        if (ch.get("dm") and self.cfg.value("tips.first_contact_hint") and ch.get("help_command", True)
                and not self.engagement.met(sender)):
            return "first_contact" if self.add_tip(ch, out, E.FIRST_CONTACT) else ""
        text = " ".join([asked, *(p for b in (out.get("pages") or [out.get("parts") or []]) for p in b)]).lower()
        ctx = {"used": used, "text": text, "dm": bool(ch.get("dm")), "callsign": bool(callsign_in(sender)),
               "has_profile": bool(self.profiles.get(sender)), "tools": set(self.tools_here(ch)),
               "dm_tools": set(self.tools_here(self.cfg.dm_profile(sender)))}
        interval = float(self.cfg.value("tips.interval_days")) * 86400
        for tip in E.candidates(ctx):
            if self.engagement.due(sender, tip["id"], interval) and self.add_tip(ch, out, tip["text"]):
                return tip["id"]
        return ""

    def _engaged(self, ch: dict, sender: str, out: dict) -> None:
        """After a reply went out: remember the DM contact and the tip shown."""
        if out.get("outcome") != "sent" or not sender:
            return
        if ch.get("dm"):
            self.engagement.meet(sender)
        if out.get("tip"):  # the first-contact hint is the 'help' tip's job done
            self.engagement.shown(sender, "help" if out["tip"] == "first_contact" else out["tip"])

    async def persona_line(self, name: str, ch: dict, gen: int, trigger: Msg, how: str) -> dict | None:
        """Node personas: send one in-character line to the trigger's sender ahead of the real answer. Follows the
        conversation's mode, the transmit switch and its rate limits, but doesn't use up the reply caps itself.
        Returns {"text", "outcome"}, or None when nothing was written (cooldown, model failure)."""
        who, now = trigger.sender.lower(), time.time()
        cool = float(self.cfg.value("node_personas.cooldown_s"))
        if cool and now - self.persona_last.get(who, 0) < cool:
            return None
        text = await self.brain.persona_line(how, trigger.sender, trigger.text, ch)
        if not text:
            log.info("[%s] no persona line for %s (model gave none)", name, trigger.sender)
            return None
        if ch.get("mode") not in POST_MODES or not self.cfg.enabled:
            why = "SHADOW" if ch.get("mode") not in POST_MODES else "DISABLED"
            log.info("[%s] %s would send persona line: %s", name, why, text)
            return {"text": text, "outcome": why.lower()}
        blocked = self._guard(name, ch, trigger.sender)
        if blocked or gen != self.gen[name]:
            log.info("[%s] persona line not sent (%s): %s", name, blocked or "newer message", text)
            return {"text": text, "outcome": "blocked:" + blocked if blocked else "superseded"}
        self.persona_last[who] = now
        sent = await self._transmit(name, ch, [text])
        if sent:
            await asyncio.sleep(float(self.cfg.value("node_personas.gap_s")))
        return {"text": text, "outcome": "sent" if sent else "send_failed"}

    async def _act(self, name: str, ch: dict, gen: int, trigger: Msg, d: Decision, persona_how: str = "") -> dict:
        if d.error:
            log.warning("[%s] no decision (%s)", name, d.error)
            return {"outcome": "error"}
        if not d.respond:
            log.info("[%s] stay quiet: %s (%.1fs)", name, d.reason, d.latency_s)
            return {"outcome": "silent"}
        if gen != self.gen[name]:
            log.info("[%s] newer messages arrived while thinking; re-evaluating", name)
            return {"outcome": "superseded"}

        out = await self.fit_reply(ch, d.parts, d.more, trigger.sender)
        tip = self.plan_tip(ch, trigger.sender, out, {s.get("tool") for s in d.searches if isinstance(s, dict)},
                            trigger.text)
        if tip:
            out["tip"] = tip
        out.pop("_last", None)
        self._hold_pages(name, out)
        if persona_how:  # Node personas, "when answering": the line goes out just ahead of the answer
            persona = await self.persona_line(name, ch, gen, trigger, persona_how)
            if persona:
                out["persona"] = persona
        out = await self._deliver(name, ch, trigger, out, d.reason)
        self._engaged(ch, trigger.sender, out)
        return out

    def _hold_pages(self, name: str, out: dict) -> None:
        pages = out.pop("pages", None)
        if pages:
            self.pages[name] = {"pages": pages, "next": 1, "ts": time.time()}
            out["later_pages"] = pages[1:]
        elif self.pages.pop(name, None) is None:  # a new answer replaces an older long one
            return
        self._save_state()

    def help_text(self, ch: dict, sender: str) -> str:
        """What 'help' answers: the capabilities here, the hamtools hint for hams, the public page link."""
        caps = T.capabilities({**ch, **self.cfg.tool_flags()})
        text = ("I can: " + "; ".join(caps) + ".") if caps else "I can answer questions from what I know."
        if ch.get("ping_command"):
            text += " 'ping' shows how your signal reached me."
        if "hamtools" in self.tools_here(ch) and callsign_in(sender):
            text += " Hams: ask for hamtools."
        base = str(self.cfg.value("features.public_url") or "").strip().rstrip("/")
        if base:
            text += f" More: {base}/#can"
        return text

    async def help_reply(self, name: str, trigger: Msg) -> None:
        """Answer 'help' from settings alone (no model call), paged like a long answer."""
        ch = self.conversation(name)
        if ch:
            await self._canned_reply(name, trigger, self.help_text(ch, trigger.sender), "help")

    async def _canned_reply(self, name: str, trigger: Msg, text: str, kind: str) -> None:
        """Send `text` as the answer to a command (help, channels...): no model call, paged like a long answer,
        through the usual mode, caps and decision log (the record carries `kind`: True)."""
        async with self.locks[name]:
            self.cfg.reload()
            ch = self.conversation(name)
            if not ch:
                return
            npages = int(ch.get("more_pages") or 0)
            signoff = self.signoff(ch, trigger.sender, [text])
            pages = paginate([text], self.cfg.bot_name, int(ch["packet_text_bytes"]), int(ch["max_parts"]),
                             npages if npages >= 2 else 1, prefix=not ch.get("dm"), reserve=blen(signoff))
            out = self._sign({"parts": pages[0], **({"pages": pages} if len(pages) > 1 else {})}, signoff)
            out.pop("_last", None)
            self._hold_pages(name, out)
            reason = f"{kind} (no model call)"
            rec = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), "channel": name,
                   "mode": ch.get("mode"), "eagerness": ch.get("eagerness"), "model": "", "fallback": False,
                   "attempts": [], "trigger": {"id": trigger.id, "sender": trigger.sender, "text": trigger.text},
                   "thread": [msg_dict(trigger)], "respond": True, "reason": reason, "parts_raw": [text], "raw": "",
                   "latency_s": 0, "usage": {}, "error": None, "searches": [], kind: True}
            try:
                out = await self._deliver(name, ch, trigger, out, reason)
                self._engaged(ch, trigger.sender, out)
                rec.update(out)
            finally:
                self._log_decision(rec, trigger.id)

    async def channels_reply(self, name: str, trigger: Msg) -> None:
        """Answer 'channels' with the active hashtag channels (no model call), paged like a long answer."""
        try:
            text, _ = await self.meshtools.active_channels()
        except Exception as e:
            log.warning("[%s] channel list unavailable: %s", name, e)
            text = "I can't read the channel activity right now. Try again in a bit."
        await self._canned_reply(name, trigger, text, "channels")

    async def ping_reply(self, name: str, trigger: Msg) -> None:
        """Answer 'ping' with 'pong' and how the ping arrived (no model call). One pong per sender per
        ping_cooldown_s; the route and observer count come from CoreScope when it has them in time."""
        self.cfg.reload()
        ch = self.conversation(name)
        if not ch:
            return
        who, now = trigger.sender.lower(), time.time()
        cool = float(self.cfg.value("ping_cooldown_s"))
        if cool and now - self.ping_last.get(who, 0) < cool:
            log.info("[%s] ping from %s ignored (cooldown)", name, trigger.sender)
            return
        self.ping_last[who] = now
        heard = {}
        if not ch.get("dm") and ch.get("mesh_data"):
            heard = await self.meshtools.heard(name, trigger.sender, trigger.text, trigger.hops,
                                               float(self.cfg.value("ping_wait_s")))
        limit = part_budget(int(ch["packet_text_bytes"]), self.cfg.bot_name, 1, not ch.get("dm"))
        text = pong_text(trigger.sender, trigger.hops, heard, limit, mention=not ch.get("dm"))
        reason = "ping (no model call)"
        rec = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), "channel": name,
               "mode": ch.get("mode"), "eagerness": ch.get("eagerness"), "model": "", "fallback": False,
               "attempts": [], "trigger": {"id": trigger.id, "sender": trigger.sender, "text": trigger.text},
               "thread": [msg_dict(trigger)], "respond": True, "reason": reason, "parts_raw": [text], "raw": "",
               "latency_s": round(time.time() - now, 2), "usage": {}, "error": None, "searches": [], "ping": True}
        async with self.locks[name]:
            try:
                rec.update(await self._deliver(name, ch, trigger, {"parts": [text]}, reason))
            finally:
                self._log_decision(rec, trigger.id)

    def _page_wanted(self, name: str, text: str) -> int | None:
        """Index of the held page a "more" message asks for, or None (then the model handles the message)."""
        p = self.pages.get(name)
        if not p or time.time() - p["ts"] > PAGES_TTL:
            return None
        n = more_request(text, self.cfg.bot_name)
        if n is None:
            return None
        idx = p["next"] if n == 0 else n - 1
        return idx if 0 < idx < len(p["pages"]) else None

    async def next_page(self, name: str, trigger: Msg, idx: int) -> None:
        async with self.locks[name]:
            self.cfg.reload()
            ch = self.conversation(name)
            p = self.pages.get(name)
            if not ch or not p or idx >= len(p["pages"]):
                return
            p["next"], p["ts"] = idx + 1, time.time()
            if p["next"] >= len(p["pages"]):
                self.pages.pop(name, None)
            self._save_state()
            total = len(p["pages"])
            reason = f"batch {idx + 1}/{total} on request (no model call)"
            rec = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), "channel": name,
                   "mode": ch.get("mode"), "eagerness": ch.get("eagerness"), "model": "", "fallback": False,
                   "attempts": [], "trigger": {"id": trigger.id, "sender": trigger.sender, "text": trigger.text},
                   "thread": [msg_dict(trigger)], "respond": True, "reason": reason, "parts_raw": [], "raw": "",
                   "latency_s": 0, "usage": {}, "error": None, "searches": [], "page": [idx + 1, total]}
            try:
                rec.update(await self._deliver(name, ch, trigger, {"parts": list(p["pages"][idx])}, reason))
            finally:
                self._log_decision(rec, trigger.id)

    async def nothing_more(self, name: str, trigger: Msg) -> None:
        """A "more" to the bot with no long answer held: a fixed reply, no model call."""
        async with self.locks[name]:
            self.cfg.reload()
            ch = self.conversation(name)
            if not ch or not may_answer(ch, trigger.text, self.cfg.bot_name):
                return
            reason = "'more' with nothing held (no model call)"
            text = (f"Nothing more held: the last answer was complete or is over {PAGES_TTL // 60} min old. "
                    "Ask again for a fresh one.")
            rec = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), "channel": name,
                   "mode": ch.get("mode"), "eagerness": ch.get("eagerness"), "model": "", "fallback": False,
                   "attempts": [], "trigger": {"id": trigger.id, "sender": trigger.sender, "text": trigger.text},
                   "thread": [msg_dict(trigger)], "respond": True, "reason": reason, "parts_raw": [], "raw": "",
                   "latency_s": 0, "usage": {}, "error": None, "searches": []}
            try:
                rec.update(await self._deliver(name, ch, trigger, {"parts": [text]}, reason))
            finally:
                self._log_decision(rec, trigger.id)

    async def _deliver(self, name: str, ch: dict, trigger: Msg, out: dict, reason: str) -> dict:
        """Shadow/kill switch/caps, then transmit `out["parts"]`. Returns `out` with the outcome."""
        if ch.get("mode") not in POST_MODES or not self.cfg.enabled:  # announce got here only via a direct call
            why = "SHADOW" if ch.get("mode") not in POST_MODES else "DISABLED"
            log.info("[%s] %s would send (%s): %s", name, why, reason, " | ".join(out["parts"]))
            out["outcome"] = "shadow" if ch.get("mode") not in POST_MODES else "disabled"
            return out
        blocked = self._guard(name, ch, trigger.sender)
        if blocked:
            log.info("[%s] reply blocked by %s: %s", name, blocked, " | ".join(out["parts"]))
            out["outcome"] = "blocked:" + blocked
            return out

        self.sent.append((time.time(), name, trigger.sender))
        self.last_reply[name] = time.time()
        sent = await self._transmit(name, ch, out["parts"])
        out["outcome"] = "sent" if sent == len(out["parts"]) else f"send_failed_after_{sent}"
        return out

    async def _transmit(self, name: str, ch: dict, parts: list[str]) -> int:
        sent = 0
        for i, part in enumerate(parts):
            if i:
                await asyncio.sleep(float(ch["part_gap_s"]))
            if ch.get("dm"):
                key = self.dm_keys.get(name)
                if not key or not await self.mesh.send_dm(key, part):
                    break
            elif not await self.mesh.send(int(ch["slot"]), part):
                break
            self.history.add(name, self.cfg.bot_name, part, own=True)
            sent += 1
            log.info("[%s] SENT %s", name, part)
        return sent

    def _guard(self, name: str, ch: dict, sender: str) -> str | None:
        now = time.time()
        self.sent = [s for s in self.sent if now - s[0] < 3600]
        if now - self.last_reply.get(name, 0) < float(ch["cooldown_s"]):
            return "cooldown"
        if ch.get("dm"):
            if sum(1 for s in self.sent if is_dm(s[1])) >= int(ch["max_replies_per_hour"]):
                return "dm_hourly_cap"
        elif sum(1 for s in self.sent if s[1] == name) >= int(ch["max_replies_per_hour"]):
            return "channel_hourly_cap"
        if sum(1 for s in self.sent if s[2].lower() == sender.lower()) >= int(ch["per_sender_per_hour"]):
            return "sender_hourly_cap"
        return None

    def _log_decision(self, rec: dict, trigger_id: int | None) -> None:
        rec["id"] = self.history.add_decision(rec, trigger_id)
        DATA.mkdir(parents=True, exist_ok=True)
        with DECISIONS.open("a") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # ---------- used by the web UI (never transmit unless named so) ----------
    async def playground(self, channel: str, thread: list[dict], prompt_override: str | None = None,
                         overrides: dict | None = None) -> dict:
        ch = self.conversation(channel) or {**self.cfg.channel_defaults(), "name": channel}
        ch = {**ch, **(overrides or {}), "_dry_run": True}  # tools never transmit adverts from here
        asker = next((t["sender"] for t in reversed(thread) if not t.get("own")), None) or ch.get("sender")
        if asker:
            ch = {"_sender": asker, "_asked": thread[-1].get("text", ""), **ch, **self.profile_ctx(ch, asker)}
        now = time.time()
        msgs = [Msg(i, channel, t.get("ts") or now - (len(thread) - i) * 30, t["sender"], t["text"],
                    bool(t.get("own")), hops=t.get("hops")) for i, t in enumerate(thread)]
        prompt = prompt_override if prompt_override is not None else load_prompt(channel, self.cfg.prompts_dir)
        d = await self.brain.decide(prompt, ch, msgs)
        self._track_llm(d)
        res = {"respond": d.respond, "reason": d.reason, "parts_raw": d.parts, "more_raw": d.more, "raw": d.raw,
               "latency_s": d.latency_s, "usage": d.usage, "error": d.error, "system": d.system, "user": d.user,
               "searches": d.searches, "model": d.model, "fallback": d.fallback, "attempts": d.attempts}
        if d.respond and not d.error:
            res.update(await self.fit_reply(ch, d.parts, d.more, asker or ""))
            res.pop("_last", None)
            if res.get("pages"):
                res["later_pages"] = res.pop("pages")[1:]
            res["bytes"] = [blen(p if ch.get("dm") else f"{self.cfg.bot_name}: {p}") for p in res["parts"]]
        return res

    async def replay(self, decision_id: int, prompt_override: str | None = None) -> dict:
        rec = self.history.decision(decision_id)
        if not rec:
            raise KeyError("no such decision")
        new = await self.playground(rec["channel"], rec["thread"], prompt_override)
        return {"old": {k: rec.get(k) for k in ("id", "time", "channel", "trigger", "respond", "reason", "parts",
                                                "outcome")}, "new": new}

    async def manual_send(self, channel: str, text: str) -> dict:
        ch = self.cfg.channel_by_name(channel)
        if not ch:
            raise KeyError("unknown channel")
        text = clean(text)
        budget = part_budget(int(ch["packet_text_bytes"]), self.cfg.bot_name, 1)
        if not text or blen(text) > budget:
            raise ValueError(f"message must be 1-{budget} bytes (is {blen(text)})")
        n = await self._transmit(channel, ch, [text])
        if not n:
            raise RuntimeError("send failed (companion not connected?)")
        return {"sent": text}

    # ---------- adverts ----------
    def last_advert(self) -> tuple[float, str]:
        return float(self.state.get("last_advert") or 0), str(self.state.get("last_advert_source") or "")

    async def advertise(self, source: str) -> dict:
        """Send our advert now (the one place all triggers go through). Raises on failure."""
        flood = bool(self.cfg.value("advert.flood"))
        try:
            await self.mesh.send_advert(flood)
        except Exception as e:
            self.adverts.append((time.time(), source, flood, str(e)[:200]))
            log.warning("advert (%s) failed: %s", source, e)
            raise
        now = time.time()
        self.state.update(last_advert=now, last_advert_source=source)
        self._save_state()
        self.adverts.append((now, source, flood, None))
        log.info("advert sent (%s, %s)", "flood" if flood else "zero-hop", source)
        return {"sent": True, "flood": flood, "source": source}

    async def log_feature(self, ch: dict, args: dict) -> tuple[str, dict]:
        """The request_feature model tool. A dry run in the Playground/replay."""
        summary = str(args.get("summary") or "").strip()
        if not summary:
            raise T.ToolError("summary is required")
        if ch.get("_dry_run"):
            url = self.feature_url()
            return (f"Would log feature request: {summary} (playground: not saved)."
                    + (f" They can follow it online at {url} - include this link in your reply." if url else "")), \
                {"dry_run": True, "url": url}
        try:
            it, new = self.features.add(summary, str(args.get("details") or ""), str(ch.get("_sender") or ""),
                                        str(ch.get("name") or ""), str(ch.get("_asked") or ""))
        except ValueError as e:
            raise T.ToolError(str(e))
        n = asks(it)
        log.info("feature request #%d %s: %s", it["id"], "logged" if new else f"+1 ({n} asks)", it["summary"])
        text = (f"Logged as feature request #{it['id']} for the developer to review." if new else
                f"Already on the list as #{it['id']} ({it['summary']}); added this ask ({n} so far).")
        url = self.feature_url(it["id"])
        if url:
            text += f" They can follow it online at {url} - include this link in your reply."
        followed = new and await self.auto_follow(ch, it["id"])
        if followed:
            text += (f" They'll get a DM when its status changes (they can say 'unfollow #{it['id']}' to stop); "
                     "tell them so.")
        return text, {"id": it["id"], "new": new, "url": url, "following": followed}

    async def auto_follow(self, ch: dict, fid: int) -> bool:
        """Whoever submits a request follows it. The DM key is stored when known; otherwise it's looked up from
        the contacts when a status DM goes out."""
        name = str(ch.get("_sender") or "").strip()
        if not name or not self.cfg.value("features.notify_followers"):
            return False
        key = self.dm_keys.get(ch["name"]) if ch.get("dm") else None
        if not key:
            try:
                key = await self.mesh.contact_key(name)
            except Exception as e:
                log.debug("contact lookup for %s failed: %s", name, e)
        try:
            self.features.follow(fid, name, key or "")
        except (KeyError, ValueError):
            return False
        log.info("feature request #%d: submitter %s follows", fid, name)
        return True

    async def note_feature(self, ch: dict, args: dict) -> tuple[str, dict]:
        """The add_feature_note model tool: more detail on a logged request. A dry run in the Playground/replay."""
        try:
            fid = int(args.get("id"))
        except (TypeError, ValueError):
            raise T.ToolError("id must be a feature request number")
        if ch.get("_dry_run"):
            return f"Would add a note to #{fid} (playground: not saved).", {"dry_run": True, "id": fid}
        try:
            it = self.features.add_note(fid, str(args.get("note") or ""), str(ch.get("_sender") or ""),
                                        str(ch.get("name") or ""))
        except KeyError:
            raise T.ToolError(f"there is no feature request #{fid}")
        except ValueError as e:
            raise T.ToolError(str(e))
        log.info("feature request #%d: note added", fid)
        text = f"Added the note to feature request #{fid} ({it['summary']})."
        url = self.feature_url(fid)
        if url:
            text += f" They can follow it online at {url} - include this link in your reply."
        return text, {"id": fid, "url": url}

    def profile_ctx(self, ch: dict, sender: str) -> dict:
        """{"_profile": ...} for the newest sender when profiles are on here and they saved one; else {}."""
        if not ch.get("profiles") or not sender:
            return {}
        p = self.profiles.get(sender)
        if not p:
            return {}
        if not ch.get("dm"):
            return {"_profile": public_view(p)}   # a channel name proves nothing: no private fields
        radio = self.dm_keys.get(ch.get("name") or "")
        if p.get("key") and radio and not same_key(p["key"], radio):
            return {}                              # same name, another radio: not their profile
        return {"_profile": p}

    async def profile_tool(self, ch: dict, args: dict) -> tuple[str, dict]:
        """The my_profile model tool: DMs only (channel names can be spoofed, and a channel reply is broadcast)."""
        if not ch.get("dm"):
            raise T.ToolError("profiles are managed by direct message: DM me to view or change your profile")
        who = str(ch.get("_sender") or ch.get("sender") or "").strip()
        if not who:
            raise T.ToolError("don't know who is asking")
        action = str(args.get("action") or "show").strip().lower()
        dry = bool(ch.get("_dry_run"))
        radio = None if dry else self.dm_keys.get(ch.get("name") or "")
        try:
            self.profiles.authorize(who, radio)
        except NotOwner as e:
            raise T.ToolError(str(e))
        note = " (playground: not saved)" if dry else ""
        if action == "show":
            desc = describe(self.profiles.get(who))
            return (f"Saved profile for {who}: {desc}." if desc else f"No saved profile for {who}."), {"action": "show"}
        if action == "clear":
            if dry:
                return f"Would forget {who}'s profile{note}.", {"action": "clear", "dry_run": True}
            gone = self.profiles.clear(who)
            log.info("profile of %s %s", who, "cleared" if gone else "clear asked (none saved)")
            return (f"Forgot everything saved for {who}." if gone else f"Nothing was saved for {who}."), \
                {"action": "clear", "cleared": gone}
        if action != "set":
            raise T.ToolError("action must be show, set or clear")
        fields = {}
        for k in ("location", "units", "about"):
            v = str(args.get(k) or "").strip()
            if v:
                fields[k] = "" if v.lower() in ("none", "clear", "-") else v
        mail = {k: str(args.get(k) or "").strip() for k in ("email", "email_enabled", "email_code")}
        if any(mail.values()):
            if any(fields.values()) or args.get("attributes"):
                raise T.ToolError("change the email on its own, then the rest of the profile")
            if dry:
                return f"Would update {who}'s email settings{note}.", {"action": "set", "dry_run": True}
            return await self.email_change(who, radio, **mail), {"action": "set", "fields": ["email"]}
        attrs = {}
        for a in args.get("attributes") or []:
            if isinstance(a, dict) and str(a.get("name") or "").strip():
                v = str(a.get("value") or "").strip()
                attrs[str(a["name"]).strip()] = "" if v.lower() in ("none", "clear", "-", "") else v
        if not fields and not attrs:
            raise T.ToolError("nothing to save: give a location, units, about or a named attribute")
        if fields.get("units"):
            fields["units"] = fields["units"].strip().lower()
            if fields["units"] not in ("imperial", "metric"):
                raise T.ToolError("units must be imperial or metric")
        tail = (" I use the location as their default for weather and local questions. They can say \"clear my "
                "profile\" any time.")
        if dry:
            old = self.profiles.get(who) or {}
            merged = {**old, **fields, "attrs": {k: v for k, v in {**(old.get("attrs") or {}), **attrs}.items() if v}}
            return f"Would save for {who}: {describe(merged) or 'nothing'}{note}." + tail, \
                {"action": "set", "dry_run": True}
        try:
            p = self.profiles.set(who, **fields) if fields else None
            if attrs:
                p = self.profiles.set_attrs(who, attrs)
            self.profiles.claim(who, radio)
        except ValueError as e:
            raise T.ToolError(str(e))
        log.info("profile of %s saved (%s)", who, ", ".join(sorted(fields) + sorted(f"attr {k}" for k in attrs)))
        return f"Saved for {who}: {describe(p) or 'nothing'}." + tail, \
            {"action": "set", "fields": sorted(fields), "attributes": sorted(attrs)}

    # ---------- a person's own email address ----------
    def public_base(self) -> str:
        return str(self.cfg.value("features.public_url") or "").strip().rstrip("/")

    def email_footer(self, prof: dict) -> tuple[str, dict]:
        """(the lines ending every email, the unsubscribe headers) for mail to this profile's address."""
        stop = f"{self.public_base()}/u/{prof['email']['stop']}"
        return (f"\n-- \nSent by {self.cfg.bot_name}, a bot on a MeshCore radio mesh. Replies to this email are "
                f"not delivered.\nStop these emails: {stop}\n"), \
            {"List-Unsubscribe": f"<{stop}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}

    async def email_start(self, name: str, address: str, radio: str | None, via: str) -> str:
        """Save `address` on `name`'s profile, unconfirmed, and email it a code and a link. Raises ToolError."""
        if not self.mailer.ready():
            raise T.ToolError("email isn't set up here")
        addr = valid_email(address)
        if not addr:
            raise T.ToolError("that doesn't look like an email address; give one plain address")
        pk = profile_key(name)
        if self.links.issued("verify", pk, 86400) >= 3:
            raise T.ToolError("you've had 3 confirmation emails today; try again tomorrow")
        if self.mailer.count() >= int(self.cfg.value("email.max_per_day")):
            raise T.ToolError("I've sent all the email I'm allowed to today; try again tomorrow")
        try:
            self.profiles.set_email(name, addr)
            self.profiles.claim(name, radio)
        except ValueError as e:
            raise T.ToolError(str(e))
        ttl = float(self.cfg.value("email.confirm_hours")) * 3600
        code = f"{secrets.randbelow(1000000):06d}"
        token = self.links.issue("verify", pk, ttl, key=str(radio or "").lower(), name=name, address=addr)
        self.links.issue("code", pk, ttl, token=f"{pk}:{code}", name=name, address=addr)
        prof = self.profiles.get(name)
        foot, headers = self.email_footer(prof)
        body = (f'Someone using the mesh radio node "{name}" asked {self.cfg.bot_name} to deliver mesh messages to '
                f"this address.\n\nIf that was you, confirm it either way:\n\n"
                f"  - send {self.cfg.bot_name} this direct message:  confirm {code}\n"
                f"  - or open:  {self.public_base()}/v/{token}\n\n"
                f"This works for {ttl / 3600:g} hours. If it wasn't you, ignore this email: nothing more is sent "
                f"unless the address is confirmed.\n" + foot)
        try:
            await self.mailer.send(addr, f"Confirm your email for {self.cfg.bot_name}", body, headers)
        except MailError:
            self.mailer.record("confirm", name, radio or via, name, "failed")
            self.links.cancel("verify", pk)
            self.links.cancel("code", pk)
            raise T.ToolError("the address is saved but the confirmation email didn't go out (mail server "
                              "problem); set it again later")
        self.mailer.record("confirm", name, radio or via, name, "sent", len(body))
        log.info("confirmation email sent for %s's profile (%s) via %s", name, mask_email(addr), via)
        return (f"Saved {addr}. I emailed it a 6-digit code: send me 'confirm' and the code, or use the link in "
                "that email. Nothing is delivered there until then.")

    def email_confirm_code(self, name: str, code: str) -> str:
        """Confirm with the emailed code. Raises ToolError on a wrong or missing code (5 wrong tries cancel it)."""
        pk = profile_key(name)
        code = re.sub(r"\D", "", str(code or ""))
        if not self.links.find("code", pk):
            raise T.ToolError("there's no email waiting to be confirmed; set your email first")
        rec = self.links.consume("code", f"{pk}:{code}") if len(code) == 6 else None
        if not rec:
            left = self.links.fail("code", pk, 5)
            raise T.ToolError(f"that code isn't right ({left} tries left)" if left else
                              "that code isn't right, and after 5 tries it's cancelled; set your email again")
        return self.email_confirmed(rec)

    def email_confirmed(self, rec: dict) -> str:
        """Finish a confirmation (by code or by link): mark the address confirmed and drop the other route."""
        name = str(rec.get("name") or rec["profile"])
        self.links.cancel("verify", rec["profile"])
        self.links.cancel("code", rec["profile"])
        if not self.profiles.confirm_email(name, rec.get("address")):
            raise T.ToolError("that address is no longer the one on the profile; set your email again")
        log.info("email confirmed for %s's profile", name)
        return "Confirmed. Other mesh users can now have messages emailed to you; say 'turn my email off' to pause."

    async def email_change(self, who: str, radio: str | None, email: str = "", email_enabled: str = "",
                           email_code: str = "") -> str:
        """The email part of my_profile (the caller has already checked that `radio` owns the profile)."""
        if not self.cfg.tool_flags()["_email"]:
            raise T.ToolError("email isn't set up here")
        if email_code:
            return self.email_confirm_code(who, email_code)
        if email:
            if email.lower() in ("none", "clear", "remove", "-"):
                gone = self.profiles.remove_email(who)
                self.links.cancel("verify", profile_key(who))
                self.links.cancel("code", profile_key(who))
                return "Removed your email address." if gone else "No email address was saved."
            return await self.email_start(who, email, radio, "dm")
        state = email_state(self.profiles.get(who))
        if not state:
            raise T.ToolError("no email address is saved; give one first")
        if state == "waiting":
            raise T.ToolError("that address isn't confirmed yet; send the code from the confirmation email")
        on = email_enabled.lower() == "on"
        self.profiles.email_switch(who, on)
        return "Email to you is on." if on else "Email to you is off. Say 'turn my email on' to resume."

    # ---------- relaying a message to another user's address ----------
    def email_recipient(self, to: str) -> dict:
        """The one profile `to` names among those accepting email: exact name, else a unique part of it."""
        want = profile_key(to)
        ready = [p for p in self.profiles.all() if email_ready(p)]
        hits = [p for p in ready if profile_key(p["name"]) == want] or \
            [p for p in ready if want and want in profile_key(p["name"])]
        if not want or not hits:
            raise T.ToolError(f"{clean_name(to) or 'that person'} hasn't set up email with me. They can DM me "
                              "'set my email to ...' to be reachable")
        if len(hits) > 1:
            raise T.ToolError("more than one person matches: " + ", ".join(p["name"] for p in hits[:5])
                              + ". Use the full name")
        return hits[0]

    async def email_user(self, ch: dict, to: str, text: str) -> str:
        """Email `text` from this DM's sender to the mesh user `to`. Returns what to tell the sender; raises
        ToolError with the reason when it can't be sent. The sender never learns the address."""
        if not ch.get("dm"):
            raise T.ToolError("email goes out by direct message only: DM me 'email <name>: <message>'")
        if not self.mailer.ready():
            raise T.ToolError("email isn't set up here")
        sender = str(ch.get("_sender") or ch.get("sender") or "").strip()
        text = "\n".join(l.rstrip() for l in str(text or "").strip().splitlines())
        limit = int(self.cfg.value("email.max_chars"))
        if not text:
            raise T.ToolError("there's no message to send: 'email <name>: <message>'")
        if len(text) > limit:
            raise T.ToolError(f"that message is too long to email ({len(text)} characters, the limit is {limit})")
        prof = self.email_recipient(to)
        who = prof["name"]
        if ch.get("_dry_run"):
            return f"Would email {who} (playground: nothing sent)."
        radio = str(self.dm_keys.get(ch.get("name") or "") or "").lower()
        if not sender or not radio:
            raise T.ToolError("I don't know which radio this came from")
        c = self.cfg.section("email")
        if self.mailer.count(kind="relay", key=radio[:12]) >= int(c["per_sender_per_day"]):
            raise T.ToolError(f"you've reached today's limit of {c['per_sender_per_day']} emails")
        if self.mailer.count(kind="relay", to=who) >= int(c["per_recipient_per_day"]):
            raise T.ToolError(f"{who} has had as many emails as I'll send them today")
        if self.mailer.count() >= int(c["max_per_day"]):
            raise T.ToolError("I've sent all the email I'm allowed to today; try again tomorrow")
        if ch.get("mode") != "live" or not self.cfg.enabled:
            log.info("[%s] would email %s (%d chars; DMs not live)", ch.get("name"), who, len(text))
            return f"Would email {who} (direct messages aren't live, so nothing was sent)."
        foot, headers = self.email_footer(prof)
        when = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
        body = (f"{sender} sent you this over the radio mesh:\n\n{text}\n\n"
                f'From the mesh node "{sender}" (key {radio[:8]}), {when}.\n' + foot)
        try:
            await self.mailer.send(prof["email"]["address"], f"Mesh message from {sender}", body, headers)
        except MailError:
            self.mailer.record("relay", sender, radio, who, "failed", len(text))
            raise T.ToolError("I couldn't send that (mail server problem); try again later")
        self.mailer.record("relay", sender, radio, who, "sent", len(text))
        log.info("[%s] emailed %s for %s (%d chars)", ch.get("name"), who, sender, len(text))
        return f"Emailed {who}. Replies to the email don't come back to the mesh."

    async def email_tool(self, ch: dict, args: dict) -> tuple[str, dict]:
        """The email_user model tool."""
        return await self.email_user(ch, str(args.get("to") or ""), str(args.get("message") or "")), {"action": True}

    async def email_relay_reply(self, name: str, trigger: Msg, to: str, text: str) -> None:
        """'email <name>: <message>' by DM, without a model call, so the words go out exactly as written."""
        self.cfg.reload()
        ch = self.conversation(name)
        if not ch:
            return
        try:
            said = await self.email_user({**ch, "_sender": trigger.sender}, to, text)
        except T.ToolError as e:
            said = str(e)[:1].upper() + str(e)[1:] + "."
        await self._canned_reply(name, trigger, said, "email")

    async def email_code_reply(self, name: str, trigger: Msg, code: str) -> None:
        """'confirm 482913' by DM, without a model call."""
        self.cfg.reload()
        ch = self.conversation(name)
        if not ch:
            return
        try:
            self.profiles.authorize(trigger.sender, self.dm_keys.get(name))
            text = self.email_confirm_code(trigger.sender, code)
        except (T.ToolError, NotOwner) as e:
            text = str(e)[:1].upper() + str(e)[1:] + "."
        await self._canned_reply(name, trigger, text, "email_code")

    async def send_profile_link(self, ch: dict, sender: str) -> str:
        """DM `sender` a one-time link to the profile edit page. The link is sent as its own message and is kept
        out of the history and the logs. Returns what to tell them; raises ToolError when no link can be sent."""
        base = str(self.cfg.value("features.public_url") or "").strip().rstrip("/")
        if not self.cfg.value("profile_links.enabled") or not base:
            raise T.ToolError("profile links aren't set up here; tell me what to save instead")
        if not ch.get("dm"):
            raise T.ToolError("profile links go out by direct message: DM me 'edit my profile'")
        if ch.get("_dry_run"):
            return "Would send a one-time profile link (playground: nothing sent)."
        radio = self.dm_keys.get(ch.get("name") or "")
        if not sender or not radio:
            raise T.ToolError("I don't know which radio to send the link to")
        try:
            self.profiles.authorize(sender, radio)
        except NotOwner as e:
            raise T.ToolError(str(e))
        pk = profile_key(sender)
        if self.links.issued("edit", pk, 3600) >= int(self.cfg.value("profile_links.per_hour")):
            raise T.ToolError("you've had several profile links this hour; use the last one or try again later")
        if ch.get("mode") != "live" or not self.cfg.enabled:
            log.info("[%s] would send a profile edit link (DMs not live)", ch.get("name"))
            return "Would send a one-time profile link (direct messages aren't live)."
        minutes = float(self.cfg.value("profile_links.minutes"))
        token = self.links.issue("edit", pk, minutes * 60, key=str(radio).lower(), name=sender)
        text = f"Edit your profile here (works {minutes:g} min, for one save): {base}/p/{token}"
        self.sent.append((time.time(), ch["name"], sender))
        if not await self.mesh.send_dm(radio, text):
            self.links.cancel("edit", pk)
            raise T.ToolError("the link didn't get through to your radio; try again in a moment")
        self.history.add(ch["name"], self.cfg.bot_name, "(sent a one-time profile edit link)", own=True)
        log.info("[%s] SENT a profile edit link", ch["name"])
        return "Sent as a separate message: a one-time link to edit the profile on a web page."

    async def profile_link_tool(self, ch: dict) -> tuple[str, dict]:
        """The profile_link model tool."""
        who = str(ch.get("_sender") or ch.get("sender") or "").strip()
        return await self.send_profile_link(ch, who), {"action": True}

    async def profile_link_reply(self, name: str, trigger: Msg) -> None:
        """'edit my profile' by DM, without a model call: the link is the answer; a problem is said plainly."""
        self.cfg.reload()
        ch = self.conversation(name)
        if not ch:
            return
        try:
            note = await self.send_profile_link(ch, trigger.sender)
        except T.ToolError as e:
            await self._canned_reply(name, trigger, str(e)[:1].upper() + str(e)[1:] + ".", "profile_link")
            return
        rec = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), "channel": name,
               "mode": ch.get("mode"), "eagerness": ch.get("eagerness"), "model": "", "fallback": False,
               "attempts": [], "trigger": {"id": trigger.id, "sender": trigger.sender, "text": trigger.text},
               "thread": [msg_dict(trigger)], "respond": True, "reason": "profile link (no model call)",
               "parts_raw": [note], "parts": ["(one-time profile edit link)"], "raw": "", "latency_s": 0,
               "usage": {}, "error": None, "searches": [], "profile_link": True,
               "outcome": "sent" if note.startswith("Sent") else "shadow"}
        self._log_decision(rec, trigger.id)

    def feature_url(self, fid: int | None = None) -> str:
        """The public feature list (Settings > Feature requests > Public page URL), optionally at one request."""
        base = str(self.cfg.value("features.public_url") or "").strip().rstrip("/")
        if not base:
            return ""
        return f"{base}/#f{fid}" if fid else base + "/"

    async def follow_feature(self, ch: dict, args: dict) -> tuple[str, dict]:
        """The follow_feature model tool: a DM when a request's status changes. A dry run in the Playground."""
        if not self.cfg.value("features.notify_followers"):
            raise T.ToolError("status update DMs are switched off by the operator")
        try:
            fid = int(args.get("id"))
        except (TypeError, ValueError):
            raise T.ToolError("id must be a feature request number")
        follow = args.get("follow", True) not in (False, "false", 0)
        name = str(ch.get("_sender") or ch.get("sender") or "").strip()
        if not name:
            raise T.ToolError("I don't know who is asking")
        it = next((i for i in self.features.load() if i["id"] == fid), None)
        if not it:
            raise T.ToolError(f"there is no feature request #{fid}")
        if not follow:
            if ch.get("_dry_run"):
                return f"Would stop DMs to {name} about #{fid} (playground: not saved).", {"dry_run": True}
            was = any(str(f.get("name", "")).lower() == name.lower() for f in it.get("followers") or [])
            self.features.unfollow(fid, name)
            log.info("feature request #%d: %s unfollowed", fid, name)
            return (f"{name} will no longer get DMs about #{fid}." if was else f"{name} wasn't following #{fid}."), \
                {"id": fid, "follow": False, "was_following": was}
        if it.get("status") in CLOSED:
            raise T.ToolError(f"#{fid} is already {status_label(it['status'])}, so there are no updates to follow")
        if ch.get("_dry_run"):
            return f"Would DM {name} when #{fid} changes status (playground: not saved).", {"dry_run": True}
        key = self.dm_keys.get(ch["name"]) if ch.get("dm") else await self.mesh.contact_key(name)
        if not key:
            raise T.ToolError(f"I can't DM {name} yet: DM me or send an advert first so I can reach you")
        try:
            self.features.follow(fid, name, key)
        except (KeyError, ValueError) as e:
            raise T.ToolError(str(e))
        log.info("feature request #%d: %s follows", fid, name)
        return f"{name} will get a DM when #{fid} changes status (say 'unfollow #{fid}' to stop).", \
            {"id": fid, "follow": True}

    def feature_status_changed(self, item: dict, old_status: str) -> None:
        """The admin changed a request's status (web UI): DM its followers in the background."""
        if not item.get("followers"):
            return
        log.info("feature request #%d: %s -> %s, notifying %d follower(s)", item["id"], old_status, item["status"],
                 len(item["followers"]))
        task = asyncio.create_task(self.notify_followers(item))
        self.notify_tasks.add(task)
        task.add_done_callback(self.notify_tasks.discard)

    def follower_text(self, item: dict, limit: int) -> str:
        """One DM packet: the summary is shortened first so the status and link survive."""
        url = self.feature_url(item["id"])
        head, tail = f"Feature request #{item['id']} '", f"' is now {status_label(item['status'])}."
        if url and blen(head + tail) + 1 + blen(url) + 10 <= limit:
            tail += f" {url}"
        summary = str(item.get("summary") or "")
        room = limit - blen(head) - blen(tail)
        if blen(summary) > room:
            summary = cut_bytes(summary, room - 3).rstrip() + "..."
        return head + summary + tail

    async def notify_followers(self, item: dict) -> list[tuple[str, str]]:
        """DM each follower the request's new status. Logged only when DMs aren't live or transmitting is off.
        Returns (name, outcome) per follower."""
        self.cfg.reload()
        followers = item.get("followers") or []
        if not followers or not self.cfg.value("features.notify_followers"):
            return []
        out: list[tuple[str, str]] = []
        sent_any = False
        for f in followers:
            name = str(f.get("name") or "")
            conv, ch = dm_name(name), self.cfg.dm_profile(name)
            text = self.follower_text(item, int(ch["packet_text_bytes"]))
            if ch.get("mode") != "live" or not self.cfg.enabled:
                why = "SHADOW" if ch.get("mode") != "live" else "DISABLED"
                log.info("[%s] %s would DM %s: %s", conv, why, name, text)
                out.append((name, why.lower()))
                continue
            key = f.get("key") or await self.mesh.contact_key(name)
            if not key:
                log.warning("[%s] can't DM %s about #%d: no contact key", conv, name, item["id"])
                out.append((name, "no_key"))
                continue
            if sent_any:
                await asyncio.sleep(float(ch["part_gap_s"]))
            sent_any = True
            self.sent.append((time.time(), conv, ""))  # counts toward the DM hourly cap and stats
            if await self.mesh.send_dm(key, text):
                self.history.add(conv, self.cfg.bot_name, text, own=True)
                log.info("[%s] SENT %s", conv, text)
                out.append((name, "sent"))
            else:
                log.warning("[%s] status DM to %s not delivered: %s", conv, name, text)
                out.append((name, "send_failed"))
        return out

    async def request_advert(self, ch: dict) -> tuple[str, dict]:
        """The send_advert model tool: rate-limited, and a dry run outside live mode."""
        last, _ = self.last_advert()
        gap = float(self.cfg.value("advert.request_min_interval_min")) * 60
        ago = time.time() - last
        if last and ago < gap:
            raise T.ToolError(f"an advert went out {round(ago / 60)} min ago; the next one can be requested in "
                              f"{max(1, round((gap - ago) / 60))} min")
        if ch.get("_dry_run") or ch.get("mode") not in POST_MODES:
            return "Advert would be sent now (shadow/test mode: nothing transmitted).", {"action": True,
                                                                                         "dry_run": True}
        if not self.cfg.enabled:
            raise T.ToolError("transmitting is switched off by the operator right now")
        try:
            await self.advertise("request " + str(ch.get("name") or ""))
        except Exception as e:
            raise T.ToolError(f"advert failed: {e}")
        return "Advert sent.", {"action": True}

    async def advert_loop(self) -> None:
        """Advert every advert.interval_h hours. The last time is kept in state.json, so restarts don't repeat it."""
        await asyncio.sleep(30)  # let the companion connect
        while True:
            try:
                self.cfg.reload()
                every = float(self.cfg.value("advert.interval_h")) * 3600
                last, _ = self.last_advert()
                if every > 0 and self.cfg.enabled and self.mesh.connected and time.time() - last >= every:
                    await self.advertise("scheduled")
            except Exception as e:
                log.debug("scheduled advert skipped: %s", e)
            await asyncio.sleep(300)

    # ---------- new repeater alerts ----------
    def _ra_state(self) -> dict:
        st = self.state.setdefault("repeater_alerts", {})
        for k, v in (("seen", []), ("pending", []), ("last_post", 0), ("posts_today", []), ("seeded", False)):
            st.setdefault(k, v)
        return st

    def repeater_alert_text(self, ch: dict, entries: list[dict], radius: float, label: str, max_listed: int,
                            now: float) -> list[str]:
        """Packets announcing `entries` (nearest first), naming as many as fit in the channel's max_parts."""
        bot, ptb, maxp = self.cfg.bot_name, int(ch["packet_text_bytes"]), int(ch["max_parts"])
        head = f"New repeater{'s' if len(entries) > 1 else ''} within {radius:g} mi of {label}: "

        def item(e: dict) -> str:
            seen = f", first seen {ago_text(e['first_seen'], now)}" if e.get("first_seen") else ""
            return f"{e['name']} ({round(e['dist'])} mi {e['dir']}{seen})"

        def text(k: int) -> str:
            rest = len(entries) - k
            return head + "; ".join(item(e) for e in entries[:k]) + (f" +{rest} more" if rest else "")
        for k in range(min(max_listed, len(entries)), 0, -1):
            f = fit([text(k)], bot, ptb, maxp, allow_truncate=False)
            if not f.overflow:
                return f.parts
        return fit([text(1)], bot, ptb, maxp, allow_truncate=True).parts

    async def check_new_repeaters(self, now: float | None = None) -> dict:
        """Look for repeaters near repeater_alerts.location that weren't there before and announce them on the
        alert channel, within the caps. Shadow mode and the kill switch only log. Returns a summary."""
        async with self._ra_lock:
            return await self._check_new_repeaters(now or time.time())

    async def _check_new_repeaters(self, now: float) -> dict:
        self.cfg.reload()
        c = self.cfg.section("repeater_alerts")
        name, place, radius = str(c["channel"]).strip(), str(c["location"]).strip(), float(c["radius_mi"])
        if not c["enabled"] or not name or not place:
            raise ValueError("repeater alerts need to be enabled, with a channel and a location set")
        lat, lon, label = await geo.locate(self.meshtools.client, place)
        found: dict[str, dict] = {}
        nodes = await self.meshtools.nodes()
        for n in nodes:
            pk = n.get("public_key")
            if n.get("role") != "repeater" or not pk:
                continue
            try:
                p = (float(n["lat"]), float(n["lon"]))
            except (KeyError, TypeError, ValueError):
                continue
            if p == (0.0, 0.0) or not (-90 <= p[0] <= 90 and -180 <= p[1] <= 180):
                continue
            if geo.distance_mi((lat, lon), p) <= radius:
                found[pk] = {"key": pk, "name": str(n.get("name") or pk[:8]), "lat": p[0], "lon": p[1],
                             "first_seen": n.get("first_seen")}
        st = self._ra_state()
        seen = set(st["seen"])
        centre = f"{place.lower()}|{radius:g}"
        out = {"checked": len(nodes), "in_radius": len(found), "new": 0, "pending": len(st["pending"]),
               "posted": False, "text": ""}
        if not st["seeded"] or st.get("centre") != centre:
            # First run, or the area changed: what's there already counts as known and nothing is posted.
            st["seen"] = (st["seen"] + [k for k in found if k not in seen])[-RA_MAX_SEEN:]
            st.update(seeded=True, centre=centre, pending=[e for e in st["pending"] if e["key"] in found])
            log.info("repeater alerts: seeded %d repeaters within %g mi of %s", len(found), radius, label)
            return self._ra_done({**out, "pending": len(st["pending"]), "note": "seeded"})
        new = [e for k, e in found.items() if k not in seen]
        st["seen"] = (st["seen"] + [e["key"] for e in new])[-RA_MAX_SEEN:]
        held = {e["key"]: found.get(e["key"], e) for e in st["pending"]}  # refresh what's still on the map
        held.update({e["key"]: e for e in new})
        st["pending"] = list(held.values())[-RA_MAX_PENDING:]
        st["posts_today"] = [t for t in st["posts_today"] if now - t < 86400]
        out.update(new=len(new), pending=len(st["pending"]))
        if new:
            log.info("repeater alerts: %d new: %s", len(new), ", ".join(e["name"] for e in new))
        ch = self.cfg.channel_by_name(name)
        if not st["pending"]:
            return self._ra_done(out)
        if not ch:
            return self._ra_done({**out, "note": f"channel {name} is not configured"})
        if now - float(st["last_post"] or 0) < float(c["min_gap_h"]) * 3600:
            return self._ra_done({**out, "note": "waiting for the minimum gap"})
        if len(st["posts_today"]) >= int(c["max_per_day"]):
            return self._ra_done({**out, "note": "daily cap reached"})
        here = (lat, lon)
        entries = sorted(({**e, "dist": geo.distance_mi(here, (e["lat"], e["lon"])),
                           "dir": bearing(here, (e["lat"], e["lon"]))} for e in st["pending"]), key=lambda e: e["dist"])
        parts = self.repeater_alert_text(ch, entries, radius, label, int(c["max_listed"]), now)
        out["text"] = " | ".join(parts)
        if ch.get("mode") not in POST_MODES or not self.cfg.enabled:
            why = "SHADOW" if ch.get("mode") not in POST_MODES else "DISABLED"
            log.info("[%s] %s would post: %s", name, why, out["text"])
            return self._ra_done({**out, "note": why.lower()})
        self.sent.append((time.time(), name, ""))  # counts toward the channel's hourly cap and stats
        sent = await self._transmit(name, ch, parts)
        if sent != len(parts):
            log.warning("[%s] repeater alert not fully sent (%d/%d parts)", name, sent, len(parts))
            return self._ra_done({**out, "note": "send failed"})
        st.update(last_post=now, posts_today=st["posts_today"] + [now], pending=[])
        return self._ra_done({**out, "pending": 0, "posted": True})

    def repeater_alert_status(self) -> dict:
        st = self.state.get("repeater_alerts") or {}
        return {"enabled": bool(self.cfg.value("repeater_alerts.enabled")),
                "channel": str(self.cfg.value("repeater_alerts.channel") or ""),
                "last_post": st.get("last_post") or None, "pending": len(st.get("pending") or []),
                "seeded": bool(st.get("seeded")), "last_check": self.ra_last or None, "error": self._ra_err or None}

    def _ra_done(self, out: dict) -> dict:
        self._save_state()
        self.ra_last = {**out, "ts": time.time()}
        return out

    async def repeater_alert_loop(self) -> None:
        """Every repeater_alerts.check_every_min, look for new repeaters near the alert location."""
        await asyncio.sleep(60)  # let the companion connect
        while True:
            try:
                self.cfg.reload()
                c = self.cfg.section("repeater_alerts")
                if c["enabled"] and str(c["channel"]).strip() and str(c["location"]).strip():
                    await self.check_new_repeaters()
                self._ra_err = ""
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                if msg != self._ra_err:
                    log.warning("repeater alert check failed: %s", msg)
                self._ra_err = msg
            try:
                every = float(self.cfg.value("repeater_alerts.check_every_min"))
            except (TypeError, ValueError):
                every = 30
            await asyncio.sleep(max(5.0, every) * 60)

    # ---------- region collector ----------
    def busy_since(self) -> float:
        """When the bot last heard a live message or sent a reply (the collector waits for quiet after it)."""
        return max([self.last_activity] + [s[0] for s in self.sent[-5:]])

    async def region_request(self, ch: dict, args: dict) -> tuple[str, dict]:
        """The scan_repeater model tool: queue a repeater for a region scan; the result goes to the asker by DM."""
        q = str(args.get("repeater") or "").strip()
        if not q:
            raise T.ToolError("which repeater? give its name or key prefix")
        if not self.cfg.value("region_collector.enabled") or not self.cfg.value("region_collector.user_requests"):
            raise T.ToolError("region scans are switched off by the operator")
        try:
            nodes = [n for n in await self.meshtools.nodes() if n.get("role") == "repeater"
                     and len(str(n.get("public_key") or "")) == 64 and not str(n.get("name") or "").startswith("🚫")]
        except Exception as e:
            raise T.ToolError(f"can't read the node list right now: {e}")
        node = pick_repeater(nodes, q)
        name = str(ch.get("_sender") or ch.get("sender") or "").strip()
        if ch.get("_dry_run"):
            return f"Would queue {node['name']} for a region scan (playground: not queued).", {"dry_run": True}
        if not self.cfg.enabled:
            raise T.ToolError("transmitting is switched off by the operator right now")
        key = (self.dm_keys.get(ch["name"]) if ch.get("dm") else await self.mesh.contact_key(name)) if name else None
        try:
            r = self.regions.request(node, name, key)
        except ValueError as e:
            raise T.ToolError(str(e))
        if "recent" in r:
            st = r["recent"]
            return (f"{node['name']} was scanned {round((time.time() - st['answered']) / 60)} min ago: "
                    f"{regions_text(st['regions'])}."), {"recent": True}
        tail = (" I'll DM you the result, usually within 15 minutes." if key else
                " I can't DM you yet (DM me or send an advert first), so ask me again later for the result.")
        lead = "is already queued" if r["already"] else "is queued"
        return f"{node['name']} {lead} for a region scan (#{r['position']} in line).{tail}", \
            {"position": r["position"], "dm": bool(key)}

    async def region_request_done(self, req: dict, res: dict) -> None:
        """DM each requester the result of their scan (logged only when DMs aren't live or transmit is off)."""
        if res.get("regions") is not None:
            text = f"Region scan of {req['name']}: {regions_text(res['regions'])}. Published to the mesh map."
        else:
            out = str(res.get("outcome") or "no answer")
            why = {"no login reply": "it didn't answer the login", "no regions reply":
                   "it answered but not the region request (old firmware?)"}.get(out, out)
            text = f"Region scan of {req['name']}: no result ({why}). I'll keep retrying on the normal schedule."
        for b in req.get("by") or []:
            who, key = str(b.get("name") or ""), b.get("key") or await self.mesh.contact_key(str(b.get("name") or ""))
            conv, ch = dm_name(who), self.cfg.dm_profile(who)
            text_b = cut_bytes(text, int(ch["packet_text_bytes"]))
            if ch.get("mode") != "live" or not self.cfg.enabled or not key:
                log.info("[%s] %s would DM %s: %s", conv, "NO KEY" if not key else "SHADOW", who, text_b)
                continue
            self.sent.append((time.time(), conv, ""))
            if await self.mesh.send_dm(key, text_b):
                self.history.add(conv, self.cfg.bot_name, text_b, own=True)
                log.info("[%s] SENT %s", conv, text_b)
            else:
                log.warning("[%s] scan result DM to %s not delivered", conv, who)

    def run_regions_now(self) -> dict:
        """Dashboard "Run now": one pass in the background, ignoring the time window (not the quiet checks)."""
        if self.regions.running or (self._rc_task and not self._rc_task.done()):
            return {"started": False, "note": "already running"}
        self._rc_task = asyncio.create_task(self.regions.run_pass(ignore_window=True))
        return {"started": True}

    async def region_loop(self) -> None:
        """Every region_collector.pass_interval_min, run a pass (it checks the window and quiet itself)."""
        await asyncio.sleep(90)  # let the companion connect
        while True:
            try:
                self.cfg.reload()
                if self.cfg.value("region_collector.enabled"):
                    await self.regions.run_pass()
                self._rc_err = ""
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                if msg != self._rc_err:
                    log.warning("region collector pass failed: %s", msg)
                self._rc_err = msg
            try:
                every = float(self.cfg.value("region_collector.pass_interval_min"))
            except (TypeError, ValueError):
                every = 10
            if self.regions.requests():
                every = min(every, 2.0)  # someone is waiting: check again soon
            self.regions.wake.clear()
            try:  # a new scan request ends the wait early
                await asyncio.wait_for(self.regions.wake.wait(), timeout=max(1.0, every) * 60)
                await asyncio.sleep(20)  # let the bot finish its reply first
            except asyncio.TimeoutError:
                pass

    def channel_tip(self, ch: dict) -> str:
        """The periodic channel post: how to get help, plus the next tip in rotation, in one packet."""
        bot = self.cfg.bot_name
        room = part_budget(int(ch["packet_text_bytes"]), bot, 1)
        pool = E.channel_pool(set(self.tools_here(ch)), set(self.tools_here(self.cfg.dm_profile("x"))))
        head = f"I'm {bot}: say '{bot} help' to see what I can do." if ch.get("help_command", True) else ""
        if pool:
            tip = pool[int(self.state.get("channel_tip_index") or 0) % len(pool)]["text"].removeprefix("Tip: ")
            full = (head + " Today's tip: " if head else "Tip: ") + tip
            if blen(full) <= room:
                return full
        return head if blen(head) <= room else ""

    async def post_tip(self) -> str:
        """Post the channel tip when due (tips.channel, every tips.channel_interval_h). Returns the text or ""."""
        self.cfg.reload()
        name = str(self.cfg.value("tips.channel") or "").strip()
        ch = self.cfg.channel_by_name(name) if name and self.cfg.value("tips.enabled") else None
        if not ch or ch.get("mode") == "off":
            return ""
        now = time.time()
        every = float(self.cfg.value("tips.channel_interval_h")) * 3600
        if now - float(self.state.get("last_channel_tip") or 0) < every:
            return ""
        live = ch.get("mode") in POST_MODES and self.cfg.enabled
        if live and not self.mesh.connected:
            return ""
        text = self.channel_tip(ch)
        if not text:
            return ""
        self.state.update(last_channel_tip=now, channel_tip_index=int(self.state.get("channel_tip_index") or 0) + 1)
        self._save_state()
        if not live:
            why = "SHADOW" if ch.get("mode") not in POST_MODES else "DISABLED"
            log.info("[%s] %s would post tip: %s", ch["name"], why, text)
            return text
        self.sent.append((now, ch["name"], ""))  # counts toward the channel's hourly cap and stats
        await self._transmit(ch["name"], ch, [text])
        return text

    async def tip_loop(self) -> None:
        """The opt-in periodic channel tip; the last post time and rotation are kept in state.json."""
        await asyncio.sleep(60)  # let the companion connect
        while True:
            try:
                await self.post_tip()
            except Exception as e:
                log.debug("channel tip skipped: %s", e)
            await asyncio.sleep(300)

    def model_health(self) -> list[dict]:
        """Every model in use (the defaults, each channel's and direct messages'), with where it is used and its
        failover state. `uses` says which conversations name it and whether by their own setting or the default,
        so a leftover per-channel override is easy to spot."""
        seen: dict[str, dict] = {}
        llm = self.cfg.section("llm")
        places = [("", None)] + [(str(c["name"]), c) for c in self.cfg.channels()] \
            + [("Direct messages", self.cfg.section("direct"))]
        for where, c in places:
            for i, m in enumerate(self.brain.model_chain(c)):
                role = "primary" if i == 0 else "fallback"
                e = seen.setdefault(m, {"model": m, "roles": set(), "uses": []})
                e["roles"].add(role)
                if where:
                    own = bool(str((c or {}).get("model" if i == 0 else "fallback_model") or "").strip()) and \
                        m != str(llm.get("model" if i == 0 else "fallback_model") or "").strip()
                    e["uses"].append({"where": where, "role": role, "own": own})
        now = time.time()
        out = []
        for m, e in seen.items():
            h = self.brain.health.get(m, {})
            out.append({"model": m, "roles": sorted(e["roles"], reverse=True), "uses": e["uses"], "ok": h.get("ok"),
                        "last_ok": h.get("last_ok"), "last_error": h.get("last_error"),
                        "error_time": h.get("error_time"),
                        "held_for_s": max(0, round(h.get("down_until", 0) - now))})
        return out

    def status(self) -> dict:
        now = time.time()
        self.sent = [s for s in self.sent if now - s[0] < 3600]
        chans = []
        for ch in self.cfg.channels():
            n = ch["name"]
            chain = self.brain.model_chain(ch)
            chans.append({"name": n, "slot": ch["slot"], "mode": ch["mode"], "eagerness": ch["eagerness"],
                          "model": chain[0], "fallback_model": chain[1] if len(chain) > 1 else None,
                          "private": not n.startswith("#"),
                          "link": self.mesh.channel_status.get(n),
                          "replies_last_hour": sum(1 for s in self.sent if s[1] == n),
                          "last_reply": self.last_reply.get(n)})
        return {
            "bot_name": self.cfg.bot_name, "enabled": self.cfg.enabled, "uptime_s": round(now - self.started),
            "companion": {"connected": self.mesh.connected, "name": self.mesh.companion_name,
                          "address": "{host}:{port}".format(**self.cfg.section("companion")),
                          "error": self.mesh.last_error, "sent_packets": self.mesh.sent_count,
                          "path_hash_bytes": getattr(self.mesh, "path_hash_bytes", None)},
            "models": self.model_health(),
            "llm": {**self.llm_status, "model": self.cfg.value("llm.model"),
                    "key_set": bool(self.cfg.llm_api_key)},
            "config_error": self.cfg.last_error,
            "mesh_data": {"openhop_key_set": bool(self.cfg.openhop_api_key), "error": self.meshtools.last_error,
                          "radio_last_hour": self.meshtools.radio_used_last_hour(),
                          "radio_max_per_hour": int(self.cfg.value("mesh.radio_max_per_hour")),
                          "radio_recent": [{"ts": r[0], "kind": r[1], "node": r[2], "outcome": r[3]}
                                           for r in list(self.meshtools.radio_log)[-5:]]},
            "channels": chans,
            "direct": {"mode": self.cfg.value("direct.mode"),
                       "replies_last_hour": sum(1 for s in self.sent if is_dm(s[1])),
                       "conversations": self.history.dm_conversations()},
            "advert": {"last": self.last_advert()[0] or None, "last_source": self.last_advert()[1],
                       "interval_h": float(self.cfg.value("advert.interval_h")),
                       "flood": bool(self.cfg.value("advert.flood")),
                       "recent": [{"ts": a[0], "source": a[1], "flood": a[2], "error": a[3]}
                                  for a in list(self.adverts)[-5:]]},
            "repeater_alerts": self.repeater_alert_status(),
            "region_collector": {**self.regions.status(), "loop_error": self._rc_err or None},
            "features": {"new": self.features.open_count()},
            "profiles": self.profiles.count(),
            "email": self.mailer.status(),
            "resources": self.resources.count(),
            "tips": {"channel": str(self.cfg.value("tips.channel") or ""), "people": self.engagement.count(),
                     "last_channel_tip": self.state.get("last_channel_tip")},
            "last_24h": self.history.counts(now - 86400),
        }

    # ---------- housekeeping ----------
    async def heartbeat(self) -> None:
        async with httpx.AsyncClient() as client:
            while True:
                url = self.cfg.value("heartbeat_url")
                if url and self.mesh.connected:
                    try:
                        await client.get(url, params={"status": "up", "msg": "OK"}, timeout=10)
                    except Exception as e:
                        log.debug("heartbeat failed: %s", e)
                await asyncio.sleep(60)

    async def prune(self) -> None:
        while True:
            self.history.prune(keep_days=30)
            await asyncio.sleep(86400)

    async def run(self) -> None:
        from .public import start_public
        from .web import start_web
        log.info("meshbot starting as '%s'", self.cfg.bot_name)
        await start_web(self)
        await start_public(self)
        await asyncio.gather(self.mesh.run(), self.heartbeat(), self.prune(), self.advert_loop(),
                             self.repeater_alert_loop(), self.region_loop(),
                             self.tip_loop())


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("meshcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    buf = LogBuffer()
    logging.getLogger().addHandler(buf)
    for rel in bootstrap():
        log.warning("created starter conf/%s; edit it or use the web UI", rel)
    bot = Bot(Config())
    bot.logbuf = buf
    asyncio.run(bot.run())


if __name__ == "__main__":
    main()
