"""User profiles: what a sender asked the bot to remember about them (location, units, a line about themselves,
and named attributes of their own choosing such as "home repeater" or "bands").

Saved and viewed only by direct message (the my_profile tool), because channel sender names can be spoofed and a
profile shown on a channel would be broadcast. Where profiles are switched on, the bot reads the sender's profile
to personalize answers (e.g. weather for their location) without reciting it.
"""
from __future__ import annotations

import json
import re
import secrets
import threading
import time
from pathlib import Path

from .config import atomic_write

UNITS = ("imperial", "metric")
LIMITS = {"name": 40, "location": 60, "units": 10, "about": 120}
FIELDS = ("location", "units", "about")
ATTR_KEY, ATTR_VALUE, MAX_ATTRS = 24, 80, 12   # attribute name / value length, attributes per profile


def attr_key(s) -> str:
    """An attribute name as stored: lowercase letters, digits, spaces, '-' and '_', at most ATTR_KEY long."""
    s = re.sub(r"[^a-z0-9 _-]", "", clean(s).lower())
    return re.sub(r"\s+", " ", s).strip()[:ATTR_KEY].strip()


class NotOwner(ValueError):
    """A profile action from a radio key other than the one the profile belongs to."""


PRIVATE = ("email", "key")   # never shown to anyone but the owner (and the admin, masked)


def same_key(a: str, b: str) -> bool:
    """Two public keys (or prefixes of one) that agree as far as the shorter goes."""
    a, b = str(a or "").lower(), str(b or "").lower()
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def public_view(p: dict | None) -> dict:
    """A profile without what only its owner may see."""
    return {k: v for k, v in (p or {}).items() if k not in PRIVATE}


EMAIL_RE = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                      r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")


def valid_email(s) -> str | None:
    """The address, trimmed, when it is one plain address; else None."""
    s = str(s or "").strip().strip("<>")
    return s if len(s) <= 254 and EMAIL_RE.fullmatch(s) and ".." not in s else None


def mask_email(addr) -> str:
    """'b***@example.org': enough for an admin to recognise, not enough to use."""
    local, _, domain = str(addr or "").partition("@")
    return f"{local[:1]}***@{domain}" if domain else ""


def email_state(p: dict | None) -> str:
    """'' (none), 'waiting' (not confirmed yet), 'off' (confirmed, switched off) or 'on'."""
    e = (p or {}).get("email") or {}
    if not e.get("address"):
        return ""
    return "waiting" if not e.get("confirmed_at") else ("on" if e.get("enabled", True) else "off")


def email_ready(p: dict | None) -> str | None:
    """The address mail may go to: confirmed by its owner and switched on. Otherwise None."""
    return p["email"]["address"] if email_state(p) == "on" else None


def key(name: str) -> str:
    return clean(name).lower()


def clean(s, limit: int = 200) -> str:
    """No control characters, single spaces, trimmed and cut to `limit`."""
    s = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(s or ""))
    return re.sub(r"\s+", " ", s).strip()[:limit].strip()


class ProfileStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save(self, items: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(items, indent=1, ensure_ascii=False))

    def get(self, name: str) -> dict | None:
        return self.load().get(key(name)) if key(name) else None

    def set(self, name: str, **fields) -> dict:
        """Change only the given fields; an empty string clears one. Raises ValueError on bad units or no name."""
        k = key(name)
        if not k:
            raise ValueError("a profile needs a sender name")
        unknown = set(fields) - set(FIELDS)
        if unknown:
            raise ValueError(f"unknown profile field(s): {', '.join(sorted(unknown))}")
        vals = {f: clean(v, LIMITS[f]) for f, v in fields.items() if v is not None}
        if vals.get("units"):
            vals["units"] = vals["units"].lower()
            if vals["units"] not in UNITS:
                raise ValueError("units must be imperial or metric")
        with self._lock:
            items = self.load()
            p = items.get(k) or {}
            p["name"] = clean(name, LIMITS["name"])
            for f, v in vals.items():
                if v:
                    p[f] = v
                else:
                    p.pop(f, None)
            p["updated"] = time.time()
            items[k] = p
            self._save(items)
            return p

    def authorize(self, name: str, radio_key: str | None) -> None:
        """Raise NotOwner when `name`'s profile belongs to a different radio key. A profile without a key yet,
        or a caller without one (admin, playground), passes."""
        p = self.get(name)
        if p and p.get("key") and radio_key and not same_key(p["key"], radio_key):
            raise NotOwner(f"the profile saved for {clean(name, 40)} belongs to another node with that name; "
                           "ask the bot's operator if that node was yours")

    def claim(self, name: str, radio_key: str | None) -> None:
        """Tie `name`'s profile to `radio_key` if it isn't tied to one yet (trust on first use)."""
        if not radio_key:
            return
        with self._lock:
            items = self.load()
            p = items.get(key(name))
            if p is not None and not p.get("key"):
                p["key"] = str(radio_key).lower()
                self._save(items)

    def release(self, name: str) -> bool:
        """Admin: untie the profile from its radio key (the next DM from that name claims it)."""
        with self._lock:
            items = self.load()
            p = items.get(key(name))
            if not p or not p.get("key"):
                return False
            p.pop("key")
            self._save(items)
            return True

    def _email(self, name: str, change) -> dict | None:
        with self._lock:
            items = self.load()
            p = items.get(key(name))
            if p is None:
                if not key(name):
                    raise ValueError("a profile needs a sender name")
                p = items[key(name)] = {"name": clean(name, LIMITS["name"])}
            out = change(p)
            p["updated"] = time.time()
            self._save(items)
            return out

    def set_email(self, name: str, address: str) -> dict:
        """Save a new address, unconfirmed: nothing is sent to it until its owner confirms."""
        addr = valid_email(address)
        if not addr:
            raise ValueError("that doesn't look like an email address")

        def change(p):
            p["email"] = {"address": addr, "confirmed_at": None, "enabled": True, "stop": secrets.token_urlsafe(16)}
            return p["email"]
        return self._email(name, change)

    def confirm_email(self, name: str, address: str) -> bool:
        """Mark the address confirmed, if it is still the one saved."""
        def change(p):
            e = p.get("email") or {}
            if e.get("address") != address:
                return False
            e["confirmed_at"], e["enabled"] = time.time(), True
            return True
        return bool(self._email(name, change)) if self.get(name) else False

    def email_switch(self, name: str, on: bool) -> bool:
        def change(p):
            if not (p.get("email") or {}).get("address"):
                return False
            p["email"]["enabled"] = bool(on)
            return True
        return bool(self._email(name, change)) if self.get(name) else False

    def remove_email(self, name: str) -> bool:
        return bool(self._email(name, lambda p: p.pop("email", None))) if self.get(name) else False

    def by_stop(self, token: str) -> dict | None:
        """The profile whose emails carry this stop token."""
        token = str(token or "")
        for p in self.load().values():
            stop = (p.get("email") or {}).get("stop")
            if stop and token and secrets.compare_digest(stop, token):
                return p
        return None

    def set_attrs(self, name: str, attrs: dict) -> dict:
        """Add or change named attributes; an empty value removes one. Raises ValueError on a bad name or when
        the profile would hold more than MAX_ATTRS."""
        k = key(name)
        if not k:
            raise ValueError("a profile needs a sender name")
        changes = {}
        for raw, v in (attrs or {}).items():
            ak = attr_key(raw)
            if not ak:
                raise ValueError(f"attribute name {str(raw)[:30]!r} needs letters or digits")
            if ak in ("name", "location", "units", "about", "updated", "attrs"):
                raise ValueError(f"'{ak}' is a profile field, not an attribute")
            changes[ak] = clean(v, ATTR_VALUE)
        with self._lock:
            items = self.load()
            p = items.get(k) or {}
            cur = dict(p.get("attrs") or {})
            for ak, v in changes.items():
                if v:
                    cur[ak] = v
                else:
                    cur.pop(ak, None)
            if len(cur) > MAX_ATTRS:
                raise ValueError(f"a profile holds at most {MAX_ATTRS} attributes; forget one first")
            p["name"] = clean(name, LIMITS["name"])
            if cur:
                p["attrs"] = cur
            else:
                p.pop("attrs", None)
            p["updated"] = time.time()
            items[k] = p
            self._save(items)
            return p

    def clear(self, name: str) -> bool:
        with self._lock:
            items = self.load()
            if items.pop(key(name), None) is None:
                return False
            self._save(items)
            return True

    def all(self) -> list[dict]:
        return sorted(self.load().values(), key=lambda p: -float(p.get("updated") or 0))

    def count(self) -> int:
        return len(self.load())


def describe(p: dict | None) -> str:
    """'location Springfield, IL; prefers metric units; ham since 2010; home repeater: W9XYZ' (empty fields left
    out; named attributes last, as 'name: value')."""
    p = p or {}
    bits = [f"location {p['location']}" if p.get("location") else "",
            f"prefers {p['units']} units" if p.get("units") else "", p.get("about") or ""]
    bits += [f"{k}: {v}" for k, v in (p.get("attrs") or {}).items()]
    state = email_state(p)   # only present in the owner's own view (public_view drops it)
    if state:
        bits.append(f"email {p['email']['address']} ("
                    + {"waiting": "not confirmed yet", "off": "confirmed, switched off",
                       "on": "confirmed, on"}[state] + ")")
    return "; ".join(b for b in bits if b)
