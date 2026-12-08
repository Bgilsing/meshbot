"""Outgoing email through an SMTP server (Settings > Email), plain text only, plus the audit log and daily counts.

The audit log (data/email_log.jsonl) records who asked, which profile it went to, the kind and the result. It never
holds an email address or the text of a message.
"""
from __future__ import annotations

import asyncio
import json
import logging
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

log = logging.getLogger("meshbot.mail")
TIMEOUT_S = 20


class MailError(Exception):
    """The mail could not be handed to the mail server."""


def one_line(s, limit: int = 200) -> str:
    """A header-safe value: no line breaks or control characters (they would let text add headers)."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(s or "")).split())[:limit]


class Mailer:
    def __init__(self, cfg, data_dir: Path):
        self.cfg = cfg
        self.path = data_dir / "email_log.jsonl"
        self.last_error: str | None = None
        self.last_ok: float | None = None

    # ---------- settings ----------
    def settings(self) -> dict:
        c = self.cfg.section("email")
        return {**c, "password": self.cfg.secrets.get("smtp_password") or ""}

    def missing(self) -> list[str]:
        """What still has to be filled in before mail can go out."""
        c = self.settings()
        return [label for label, ok in (("SMTP server", c["smtp_host"]), ("From address", c["from_address"]),
                                        ("public page URL", str(self.cfg.value("features.public_url") or "").strip()))
                if not str(ok or "").strip()]

    def ready(self) -> bool:
        return bool(self.cfg.value("email.enabled")) and not self.missing()

    # ---------- sending ----------
    def build(self, to: str, subject: str, body: str, headers: dict | None = None) -> EmailMessage:
        c = self.settings()
        sender = one_line(c["from_address"])
        m = EmailMessage()
        m["From"] = formataddr((one_line(c["from_name"] or self.cfg.bot_name, 60), sender))
        m["To"] = one_line(to)
        m["Subject"] = one_line(subject, 150)
        m["Date"] = formatdate(localtime=True)
        m["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
        m["Auto-Submitted"] = "auto-generated"
        for k, v in (headers or {}).items():
            m[k] = one_line(v, 400)
        m.set_content(body)
        return m

    def _send_sync(self, m: EmailMessage) -> None:
        c = self.settings()
        host, port = str(c["smtp_host"]).strip(), int(c["smtp_port"])
        ctx = ssl.create_default_context()
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_S, context=ctx)
        else:
            s = smtplib.SMTP(host, port, timeout=TIMEOUT_S)
        with s:
            if port != 465:
                s.starttls(context=ctx)   # never send a password or a message in the clear
            if c["smtp_user"] and c["password"]:
                s.login(str(c["smtp_user"]).strip(), c["password"])
            s.send_message(m)

    async def send(self, to: str, subject: str, body: str, headers: dict | None = None) -> None:
        """Hand one message to the mail server. Raises MailError (with a reason safe to show the admin)."""
        if self.missing():
            raise MailError("email isn't set up: missing " + ", ".join(self.missing()))
        try:
            await asyncio.to_thread(self._send_sync, self.build(to, subject, body, headers))
        except (smtplib.SMTPException, OSError, ValueError) as e:
            self.last_error = f"{type(e).__name__}: {one_line(e, 160)}"
            log.warning("mail not sent: %s", self.last_error)
            raise MailError(self.last_error) from None
        self.last_ok, self.last_error = time.time(), None

    # ---------- audit log and limits ----------
    def record(self, kind: str, sender: str, key: str, to: str, result: str, size: int = 0) -> None:
        """One line per attempt. `to` is a profile name, never an address."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as f:
            f.write(json.dumps({"t": round(time.time()), "kind": kind, "sender": sender, "key": str(key or "")[:12],
                                "to": to, "result": result, "size": size}) + "\n")

    def entries(self, within_s: float = 86400) -> list[dict]:
        now, out = time.time(), []
        try:
            lines = self.path.read_text().splitlines()[-2000:]
        except FileNotFoundError:
            return out
        for line in lines:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if now - e.get("t", 0) < within_s:
                out.append(e)
        return out

    def count(self, within_s: float = 86400, **match) -> int:
        """Mail accepted by the server in the window, filtered by e.g. kind=, key=, to=."""
        return sum(1 for e in self.entries(within_s)
                   if e.get("result") == "sent" and all(e.get(k) == v for k, v in match.items()))

    def status(self) -> dict:
        day = self.entries()
        return {"enabled": bool(self.cfg.value("email.enabled")), "ready": self.ready(), "missing": self.missing(),
                "sent_today": sum(1 for e in day if e.get("result") == "sent"),
                "relayed_today": sum(1 for e in day if e.get("result") == "sent" and e.get("kind") == "relay"),
                "failed_today": sum(1 for e in day if e.get("result") == "failed"),
                "last_error": self.last_error, "last_ok": self.last_ok}
