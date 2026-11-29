"""Discoverability without clogging the mesh: who the bot has met, which tips they've seen, and the tip catalog.

A tip is one short line added to the end of a reply, only when it fits in the last packet's spare bytes (never an
extra packet), at most one per reply, and the same person sees the same tip at most once per tips.interval_days.
The store (data/engagement.json) is keyed by lowercased sender name:
  {"first_seen": <first DM reply to them>, "tips": {"<tip id>": <last shown>}}
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from .config import atomic_write

FIRST_CONTACT = "Say 'help' to see what I can do."

# Tried in order; the first one that matches, is due and fits is shown. `when` (all must hold):
#   after: any of these tools was used for this reply   dm: True/False = only in DMs / only on channels
#   callsign: the sender's name holds a callsign         no_profile: the sender has no saved profile
# needs_tool: a tool name (or the "help" command) that must be on in this conversation; with dm_tool, it must be on
# for direct messages instead (the tip sends people to a DM). Unknown tools simply never match.
# said: skip the tip when the question or the reply already mentions any of these (lower case), and a tip is
# always skipped when its needs_tool was used for this reply: no point advertising what they just got.
TIPS = [
    {"id": "profile", "when": {"after": ["weather"], "no_profile": True}, "needs_tool": "my_profile",
     "dm_tool": True, "said": ["remember", "profile"], "text": "Tip: DM me your ZIP and I'll remember it."},
    {"id": "follow", "when": {"after": ["request_feature"]}, "needs_tool": "follow_feature", "said": ["follow"],
     "text": "Tip: say 'follow #N' for DM updates on a request."},
    {"id": "hamtools", "when": {"callsign": True}, "needs_tool": "hamtools", "said": ["hamtools"],
     "text": "Tip: hams can ask me for hamtools (HF conditions)."},
    {"id": "help", "when": {}, "needs_tool": "help", "said": ["help"], "text": "Tip: say 'help' to see everything I can do."},
]


def tip_matches(tip: dict, ctx: dict) -> bool:
    """ctx: used (set of tool names), dm, callsign, has_profile, tools and dm_tools (sets of enabled names), and
    text (the question and the reply, lower case)."""
    w = tip.get("when") or {}
    if tip.get("needs_tool") and tip["needs_tool"] in (ctx.get("used") or ()):
        return False
    if any(word in (ctx.get("text") or "") for word in tip.get("said") or ()):
        return False
    if w.get("after") and not set(w["after"]) & set(ctx.get("used") or ()):
        return False
    if "dm" in w and bool(ctx.get("dm")) != bool(w["dm"]):
        return False
    if "callsign" in w and bool(ctx.get("callsign")) != bool(w["callsign"]):
        return False
    if "no_profile" in w and bool(ctx.get("has_profile")) == bool(w["no_profile"]):
        return False
    need = tip.get("needs_tool")
    return not need or need in (ctx.get("dm_tools" if tip.get("dm_tool") else "tools") or ())


def candidates(ctx: dict) -> list[dict]:
    return [t for t in TIPS if tip_matches(t, ctx)]


def channel_pool(tools: set, dm_tools: set) -> list[dict]:
    """Tips for the weekly channel post: any whose tool is on (the help line is part of the post itself)."""
    return [t for t in TIPS if t["id"] != "help"
            and (not t.get("needs_tool") or t["needs_tool"] in (dm_tools if t.get("dm_tool") else tools))]


def key(name: str) -> str:
    return " ".join(str(name or "").split()).lower()


class Engagement:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.clock = time.time  # tests replace this

    def load(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(data, indent=1, ensure_ascii=False))

    def met(self, name: str) -> bool:
        """True once the bot has replied to this sender by DM."""
        return bool((self.load().get(key(name)) or {}).get("first_seen"))

    def meet(self, name: str) -> None:
        k = key(name)
        if not k:
            return
        with self._lock:
            data = self.load()
            e = data.setdefault(k, {})
            if not e.get("first_seen"):
                e["first_seen"] = self.clock()
                self._save(data)

    def due(self, name: str, tip_id: str, interval_s: float) -> bool:
        """The sender hasn't seen this tip within interval_s."""
        last = ((self.load().get(key(name)) or {}).get("tips") or {}).get(tip_id)
        return not last or self.clock() - float(last) >= interval_s

    def shown(self, name: str, tip_id: str) -> None:
        k = key(name)
        if not k:
            return
        with self._lock:
            data = self.load()
            data.setdefault(k, {}).setdefault("tips", {})[tip_id] = self.clock()
            self._save(data)

    def count(self) -> int:
        return len(self.load())
