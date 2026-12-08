"""One-time links and codes (profile edit links, email confirmations, stop links).

Only a SHA-256 of each token is stored (data/links.json, mode 600), so the file can't be used to open a link.
A token is 128 random bits as 22 URL-safe characters. Looking a link up never uses it; `consume` does.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path

from .config import atomic_write


def _hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode()).hexdigest()


class LinkStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            d = {}
        d.setdefault("links", {})   # token hash -> {kind, profile, key, exp, created, tries?}
        d.setdefault("issued", [])  # [time, kind, profile]: for request limits, kept a day
        return d

    def _save(self, d: dict) -> None:
        now = time.time()
        d["links"] = {h: r for h, r in d["links"].items() if r.get("exp", 0) > now}
        d["issued"] = [i for i in d["issued"] if now - i[0] < 86400]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(d, indent=1))
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def issued(self, kind: str, profile: str, within_s: float) -> int:
        """How many links of this kind were issued for the profile in the last `within_s` seconds."""
        now = time.time()
        return sum(1 for t, k, p in self._load()["issued"] if k == kind and p == profile and now - t < within_s)

    def issue(self, kind: str, profile: str, ttl_s: float, key: str = "", token: str | None = None, **extra) -> str:
        """A new link of `kind` for `profile`; any earlier one of the same kind for that profile is cancelled.
        `token` lets a caller supply its own secret (e.g. "<profile>:<6-digit code>") instead of a random one."""
        token = token or secrets.token_urlsafe(16)
        now = time.time()
        with self._lock:
            d = self._load()
            d["links"] = {h: r for h, r in d["links"].items() if not (r["kind"] == kind and r["profile"] == profile)}
            d["links"][_hash(token)] = {"kind": kind, "profile": profile, "key": key, "exp": now + ttl_s,
                                        "created": now, **extra}
            d["issued"].append([now, kind, profile])
            self._save(d)
        return token

    def peek(self, kind: str, token: str) -> dict | None:
        """The live link behind `token`, without using it up. None when unknown, used, expired or another kind."""
        r = self._load()["links"].get(_hash(token))
        return r if r and r["kind"] == kind and r.get("exp", 0) > time.time() else None

    def consume(self, kind: str, token: str) -> dict | None:
        """Use the link up: returns it once, then it is gone."""
        with self._lock:
            d = self._load()
            r = d["links"].get(_hash(token))
            if not r or r["kind"] != kind or r.get("exp", 0) <= time.time():
                return None
            del d["links"][_hash(token)]
            self._save(d)
            return r

    def find(self, kind: str, profile: str) -> dict | None:
        """The live link of `kind` for `profile`, whatever its token."""
        now = time.time()
        for r in self._load()["links"].values():
            if r["kind"] == kind and r["profile"] == profile and r.get("exp", 0) > now:
                return r
        return None

    def fail(self, kind: str, profile: str, max_tries: int) -> int:
        """Count a wrong guess against the profile's link of `kind`; at `max_tries` it is cancelled. Returns the
        guesses left (0 = cancelled or there was none)."""
        with self._lock:
            d = self._load()
            now = time.time()
            for h, r in list(d["links"].items()):
                if r["kind"] == kind and r["profile"] == profile and r.get("exp", 0) > now:
                    r["tries"] = int(r.get("tries", 0)) + 1
                    left = max_tries - r["tries"]
                    if left <= 0:
                        del d["links"][h]
                    self._save(d)
                    return max(0, left)
            return 0

    def cancel(self, kind: str, profile: str) -> None:
        with self._lock:
            d = self._load()
            d["links"] = {h: r for h, r in d["links"].items() if not (r["kind"] == kind and r["profile"] == profile)}
            self._save(d)
