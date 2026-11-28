"""Feature requests: things people asked the bot for that it can't do yet, kept for the admin to review.

The model logs one with the request_feature tool. A request that matches an open one adds to it (another
"vote") instead of making a duplicate. The admin reviews them in the web UI and can open a pre-filled GitHub
issue; the issue text never carries who asked or where (the repo may be public).
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

from .config import atomic_write

STATUSES = ("new", "approved", "submitted", "declined", "done")
OPEN = ("new", "approved")
CLOSED = ("declined", "done")  # nothing left to follow
_STOP = set("a an and the to for of on in at by with from or be is are it its this that me my i you your can "
            "could would should please bot meshbot add support feature able let allow show get".split())


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if w not in _STOP and len(w) > 1}


def similar(a: str, b: str) -> bool:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / len(wa | wb) >= 0.5


class FeatureList:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, list) else []
        except (FileNotFoundError, json.JSONDecodeError):
            return []

    def _save(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(items, indent=1, ensure_ascii=False))

    def add(self, summary: str, details: str, sender: str, channel: str, asked: str) -> tuple[dict, bool]:
        """Log a request. Returns (item, created); created is False when it joined an open matching one."""
        summary = re.sub(r"\s+", " ", summary or "").strip()[:200]
        details = (details or "").strip()[:2000]
        if not summary:
            raise ValueError("a feature request needs a summary")
        now = time.time()
        req = {"time": now, "sender": sender, "channel": channel, "text": (asked or "")[:500]}
        with self._lock:
            items = self.load()
            for it in items:
                if it.get("status") in OPEN and similar(it["summary"], summary):
                    if not any(r.get("sender") == sender and r.get("text") == req["text"] for r in it["requests"]):
                        it["requests"].append(req)
                    if details and details not in it.get("details", ""):
                        it["details"] = (it.get("details", "") + "\n" + details).strip()[:4000]
                    it["updated"] = now
                    self._save(items)
                    return it, False
            it = {"id": max((i["id"] for i in items), default=0) + 1, "summary": summary, "details": details,
                  "status": "new", "created": now, "updated": now, "notes": "", "requests": [req]}
            items.append(it)
            self._save(items)
            return it, True

    def update(self, fid: int, changes: dict) -> dict:
        with self._lock:
            items = self.load()
            it = next((i for i in items if i["id"] == fid), None)
            if not it:
                raise KeyError("no such feature request")
            for k in ("summary", "details", "notes"):
                if k in changes:
                    it[k] = str(changes[k] or "")[:4000]
            if "public" in changes:
                it["public"] = bool(changes["public"])
            if "status" in changes:
                if changes["status"] not in STATUSES:
                    raise ValueError(f"status must be one of {', '.join(STATUSES)}")
                it["status"] = changes["status"]
            it["updated"] = time.time()
            self._save(items)
            return it

    def delete(self, fid: int) -> None:
        with self._lock:
            items = self.load()
            keep = [i for i in items if i["id"] != fid]
            if len(keep) == len(items):
                raise KeyError("no such feature request")
            self._save(keep)

    def follow(self, fid: int, name: str, key: str) -> dict:
        """Add someone who wants a DM when this request's status changes (one entry per name; a repeat updates
        the key). KeyError for an unknown id, ValueError for a closed (declined/done) request."""
        name = (name or "").strip()
        if not name:
            raise ValueError("a follower needs a name")
        with self._lock:
            items = self.load()
            it = next((i for i in items if i["id"] == fid), None)
            if not it:
                raise KeyError("no such feature request")
            if it.get("status") in CLOSED:
                raise ValueError(f"#{fid} is already {it['status']}")
            fols = it.setdefault("followers", [])
            f = next((f for f in fols if str(f.get("name", "")).lower() == name.lower()), None)
            if f:
                f["key"] = key or f.get("key", "")
            else:
                fols.append({"name": name, "key": key or "", "since": time.time()})
            self._save(items)
            return it

    def unfollow(self, fid: int, name: str) -> dict:
        """Stop someone's status DMs. Not following is fine: the item comes back unchanged."""
        with self._lock:
            items = self.load()
            it = next((i for i in items if i["id"] == fid), None)
            if not it:
                raise KeyError("no such feature request")
            fols = it.get("followers") or []
            keep = [f for f in fols if str(f.get("name", "")).lower() != (name or "").strip().lower()]
            if len(keep) != len(fols):
                it["followers"] = keep
                self._save(items)
            return it

    def open_count(self) -> int:
        return sum(1 for i in self.load() if i.get("status") == "new")


def issue_url(base: str, item: dict) -> str:
    """A pre-filled 'new issue' link. Only the request itself: no names, channels or message text."""
    n = len(item.get("requests") or [])
    body = (f"{item.get('details') or item['summary']}\n\n"
            f"_Asked for by mesh users {n} time{'s' * (n != 1)}; logged by meshbot's feature request list._")
    if item.get("notes"):
        body += f"\n\nAdmin notes: {item['notes']}"
    return base.rstrip("?") + "?" + urlencode({"title": item["summary"], "body": body, "labels": "enhancement"})
