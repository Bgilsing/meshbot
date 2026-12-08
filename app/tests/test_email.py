"""A person's own email address: set by DM or on the web form, confirmed by code or link, stopped by link."""
import asyncio
import json
import re
import smtplib

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import public as PUB
from app import tools as T
from app.mailer import MailError, one_line
from app.main import email_code_request
from app.profiles import ProfileStore, describe, email_ready, email_state, mask_email, public_view, valid_email

from .test_direct import DM_LIVE, dm, make_bot, run
from .test_links import KEY, OTHER, URL, go, link_of
from .test_pipeline import FakeBrain, decisions

ADDR = "alice@example.org"
MAIL = {**DM_LIVE, "features": {"public_url": URL},
        "email": {"enabled": True, "smtp_host": "smtp.example", "smtp_user": "bot@example.org",
                  "from_address": "bot@example.org"}}
BLANK = {"action": "set", "location": "", "units": "", "about": "", "attributes": [], "email": "",
         "email_enabled": "", "email_code": ""}


def mail_bot(tmp_path, monkeypatch, extra=None):
    """A bot whose mail goes into bot.outbox instead of a server."""
    bot = make_bot(tmp_path, monkeypatch, FakeBrain(), {**MAIL, **(extra or {})})
    bot.outbox = []
    monkeypatch.setattr(bot.mailer, "_send_sync", bot.outbox.append)
    bot.dm_keys["@Alice"] = KEY
    return bot


def alice(bot, **args):
    ch = {**bot.cfg.dm_profile("Alice"), **bot.cfg.tool_flags(), "_sender": "Alice"}
    return run(bot.profile_tool(ch, {**BLANK, **args}))[0]


def code_in(m):
    return re.search(r"confirm (\d{6})", m.get_content()).group(1)


def link_in(m, kind):
    return re.search(re.escape(URL) + rf"/{kind}/([\w-]+)", m.get_content()).group(1)


def web(bot, fn):
    PUB._hits.clear()

    async def inner():
        async with TestClient(TestServer(PUB.make_public_app(bot))) as c:
            await fn(c)
    run(inner())


def confirmed(bot, name="Alice", addr=ADDR):
    bot.profiles.set_email(name, addr)
    bot.profiles.confirm_email(name, addr)


# ---------- addresses ----------
def test_address_checks_and_masking():
    for good in (ADDR, " <bob.smith+mesh@mail.example.co.uk> ", "a@b.io"):
        assert valid_email(good)
    for bad in ("", "alice", "alice@", "@example.org", "a b@example.org", "a@b", "a@example.org, c@example.org",
                "a@example.org\nBcc: x@example.org", "a..b@example.org", "x" * 250 + "@example.org"):
        assert not valid_email(bad), bad
    assert mask_email(ADDR) == "a***@example.org" and mask_email("") == ""
    assert one_line("Hi\r\nBcc: evil@example.org") == "Hi Bcc: evil@example.org"


def test_store_states(tmp_path):
    ps = ProfileStore(tmp_path / "p.json")
    with pytest.raises(ValueError):
        ps.set_email("Alice", "nope")
    ps.set_email("Alice", ADDR)
    p = ps.get("Alice")
    assert email_state(p) == "waiting" and email_ready(p) is None and "not confirmed yet" in describe(p)
    assert "email" not in public_view(p) and ADDR not in describe(public_view(p))
    assert not ps.confirm_email("Alice", "other@example.org") and ps.confirm_email("Alice", ADDR)
    assert email_ready(ps.get("Alice")) == ADDR
    assert ps.email_switch("Alice", False) and email_state(ps.get("Alice")) == "off" and not email_ready(ps.get("Alice"))
    assert ps.by_stop(p["email"]["stop"])["name"] == "Alice" and ps.by_stop("x") is None and ps.by_stop("") is None
    ps.set_email("Alice", "new@example.org")                       # a new address starts over, unconfirmed
    assert email_state(ps.get("Alice")) == "waiting"
    assert ps.remove_email("Alice") and email_state(ps.get("Alice")) == "" and not ps.email_switch("Alice", True)


# ---------- by direct message ----------
def test_dm_set_then_confirm_with_the_code(tmp_path, monkeypatch, caplog):
    bot = mail_bot(tmp_path, monkeypatch)
    with caplog.at_level("DEBUG"):
        said = alice(bot, email=ADDR)
    assert ADDR in said and "6-digit code" in said
    m = bot.outbox[0]
    assert m["To"] == ADDR and m["From"] == "TestBot <bot@example.org>" and "Reply-To" not in m
    assert m["List-Unsubscribe"].startswith(f"<{URL}/u/") and m["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    code, token = code_in(m), link_in(m, "v")
    assert email_state(bot.profiles.get("Alice")) == "waiting" and bot.profiles.get("Alice")["key"] == KEY
    stored = (tmp_path / "data" / "links.json").read_text()
    assert code not in stored and token not in stored                       # hashed at rest
    assert ADDR not in caplog.text and code not in caplog.text and "a***@example.org" in caplog.text
    go(bot, dm(f"confirm {code}"))
    assert bot.mesh.dms[-1][1].startswith("Confirmed.") and bot.brain.calls == []
    assert email_ready(bot.profiles.get("Alice")) == ADDR
    assert bot.links.peek("verify", token) is None                          # the link route is closed too
    log = [json.loads(l) for l in (tmp_path / "data" / "email_log.jsonl").read_text().splitlines()]
    assert log[0]["kind"] == "confirm" and log[0]["result"] == "sent" and ADDR not in json.dumps(log)


def test_code_command_matching():
    for t, want in (("confirm 482913", "482913"), ("Confirm code: 482 913.", "482913"), ("code 000001", "000001"),
                    ("@TestBot verify email 482-913", "482913")):
        assert email_code_request(t, "TestBot") == want, t
    for t in ("confirm", "confirm 12345", "confirm 1234567", "please confirm 482913 for me", "482913"):
        assert email_code_request(t, "TestBot") is None, t


def test_wrong_codes_lock_out_and_other_radios_cannot_confirm(tmp_path, monkeypatch):
    bot = mail_bot(tmp_path, monkeypatch)
    alice(bot, email=ADDR)
    code = code_in(bot.outbox[0])
    wrong = "000000" if code != "000000" else "111111"
    go(bot, dm(f"confirm {code}", key=OTHER))                               # right code, someone else's radio
    assert "belongs to another node" in bot.mesh.dms[-1][1] and email_state(bot.profiles.get("Alice")) == "waiting"
    bot.dm_keys["@Alice"] = KEY                                             # back on her own radio
    for left in (4, 3, 2, 1):
        with pytest.raises(T.ToolError, match=f"{left} tries left"):
            alice(bot, email_code=wrong)
    with pytest.raises(T.ToolError, match="cancelled"):
        alice(bot, email_code=wrong)
    with pytest.raises(T.ToolError, match="no email waiting"):
        alice(bot, email_code=code)                                         # the right code is dead now
    assert email_state(bot.profiles.get("Alice")) == "waiting"


def test_dm_switch_remove_and_limits(tmp_path, monkeypatch):
    bot = mail_bot(tmp_path, monkeypatch)
    with pytest.raises(T.ToolError, match="no email address is saved"):
        alice(bot, email_enabled="off")
    with pytest.raises(T.ToolError, match="doesn't look like an email"):
        alice(bot, email="not an address")
    alice(bot, email=ADDR)
    with pytest.raises(T.ToolError, match="isn't confirmed yet"):
        alice(bot, email_enabled="on")
    alice(bot, email_code=code_in(bot.outbox[-1]))
    assert alice(bot, email_enabled="off").startswith("Email to you is off")
    assert email_state(bot.profiles.get("Alice")) == "off"
    assert alice(bot, email_enabled="on") == "Email to you is on." and email_ready(bot.profiles.get("Alice"))
    assert "confirmed, on" in alice(bot, action="show") and ADDR in alice(bot, action="show")
    assert alice(bot, email="none") == "Removed your email address." and "email" not in bot.profiles.get("Alice")
    alice(bot, email=ADDR)
    alice(bot, email="second@example.org")
    with pytest.raises(T.ToolError, match="3 confirmation emails today"):
        alice(bot, email="third@example.org")
    assert len(bot.outbox) == 3
    with pytest.raises(T.ToolError, match="on its own"):
        alice(bot, email=ADDR, location="62701")


def test_owner_only_and_channels_never_see_the_address(tmp_path, monkeypatch):
    bot = mail_bot(tmp_path, monkeypatch)
    confirmed(bot)
    bot.profiles.claim("Alice", KEY)
    ch = {**bot.cfg.dm_profile("Alice"), "_sender": "Alice"}
    assert ADDR in describe(bot.profile_ctx(ch, "Alice")["_profile"])       # her own DM: shown
    chan = {**bot.cfg.channel_by_name("#testbot"), "profiles": True}
    assert "email" not in bot.profile_ctx(chan, "Alice")["_profile"]        # a channel: never
    bot.dm_keys["@Alice"] = OTHER
    assert bot.profile_ctx(ch, "Alice") == {}                               # same name, another radio: nothing
    for args in ({"action": "show"}, {"email": "evil@example.org"}, {"email_enabled": "off"}):
        with pytest.raises(T.ToolError, match="belongs to another node"):
            alice(bot, **args)
    assert email_ready(bot.profiles.get("Alice")) == ADDR and bot.outbox == []


def test_off_or_unconfigured_means_no_email_features(tmp_path, monkeypatch):
    bot = mail_bot(tmp_path, monkeypatch, {"email": {"enabled": False, "smtp_host": "smtp.example",
                                                     "from_address": "bot@example.org"}})
    assert not bot.cfg.tool_flags()["_email"] and not bot.mailer.ready()
    with pytest.raises(T.ToolError, match="email isn't set up"):
        alice(bot, email=ADDR)
    go(bot, dm("confirm 482913"))
    assert bot.brain.calls == [["confirm 482913"]]                          # not a command here: the model gets it
    bot2 = mail_bot(tmp_path / "b", monkeypatch, {"email": {"enabled": True}}) if (tmp_path / "b").mkdir() is None else 0
    assert bot2.mailer.missing() == ["SMTP server", "From address"] and not bot2.cfg.tool_flags()["_email"]


def test_mail_server_failure_is_reported_and_logged(tmp_path, monkeypatch):
    bot = mail_bot(tmp_path, monkeypatch)

    def boom(m):
        raise smtplib.SMTPAuthenticationError(535, b"bad login for bot@example.org")
    monkeypatch.setattr(bot.mailer, "_send_sync", boom)
    with pytest.raises(T.ToolError, match="confirmation email didn't go out"):
        alice(bot, email=ADDR)
    assert bot.mailer.status()["failed_today"] == 1 and "SMTPAuthenticationError" in bot.mailer.last_error
    assert bot.links.find("code", "alice") is None
    with pytest.raises(MailError):
        run(bot.mailer.send(ADDR, "s", "b"))


# ---------- the web pages ----------
def test_web_form_sets_email_and_link_confirms_only_on_post(tmp_path, monkeypatch):
    bot = mail_bot(tmp_path, monkeypatch)
    go(bot, dm("edit my profile"))
    token = link_of(bot)
    seen = {}

    async def fn(c):
        page = await (await c.get(f"/p/{token}")).text()
        assert 'name="email"' in page and "Not set." in page
        r = await c.post(f"/p/{token}", data={"location": "62701", "units": "", "about": "", "email": ADDR, "email_on": "1"})
        assert r.status == 200 and "confirmation email is on its way" in await r.text()
        seen["v"] = link_in(bot.outbox[0], "v")
        assert email_state(bot.profiles.get("Alice")) == "waiting"
        for _ in range(3):                                                  # a scanner opening the link: nothing
            r = await c.get(f"/v/{seen['v']}")
            assert r.status == 200 and "Yes, confirm" in await r.text()
        assert email_state(bot.profiles.get("Alice")) == "waiting"
        r = await c.post(f"/v/{seen['v']}")
        assert r.status == 200 and "Email confirmed" in await r.text()
        assert (await c.post(f"/v/{seen['v']}")).status == 404              # one use
        assert (await c.get("/v/" + "x" * 22)).status == 404
    web(bot, fn)
    assert email_ready(bot.profiles.get("Alice")) == ADDR
    with pytest.raises(T.ToolError, match="no email waiting"):              # the code died with the link
        alice(bot, email_code=code_in(bot.outbox[0]))


def test_web_form_switches_removes_and_rejects(tmp_path, monkeypatch):
    bot = mail_bot(tmp_path, monkeypatch)
    confirmed(bot)
    base = {"location": "", "units": "", "about": ""}

    def link():
        return bot.links.issue("edit", "alice", 300, key=KEY, name="Alice")

    async def fn(c):
        t = link()
        r = await c.post(f"/p/{t}", data={**base, "email": "nope"})
        assert r.status == 400 and "look like an email" in await r.text() and bot.links.peek("edit", t)
        await c.post(f"/p/{t}", data={**base, "email": ADDR})               # box unticked: off, no new email
        assert email_state(bot.profiles.get("Alice")) == "off" and bot.outbox == []
        await c.post(f"/p/{link()}", data={**base, "email": ADDR, "email_on": "1"})
        assert email_state(bot.profiles.get("Alice")) == "on"
        await c.post(f"/p/{link()}", data={**base, "email": ""})
        assert email_state(bot.profiles.get("Alice")) == ""
    web(bot, fn)


def test_stop_link_needs_the_button_and_switches_email_off(tmp_path, monkeypatch):
    bot = mail_bot(tmp_path, monkeypatch)
    confirmed(bot)
    stop = bot.profiles.get("Alice")["email"]["stop"]
    confirmed(bot, "Bob", "bob@example.org")
    bot.profiles.set_email("Carol", "carol@example.org")                    # never confirmed
    carol = bot.profiles.get("Carol")["email"]["stop"]

    async def fn(c):
        r = await c.get(f"/u/{stop}")
        assert r.status == 200 and "Stop emails" in await r.text() and email_state(bot.profiles.get("Alice")) == "on"
        r = await c.post(f"/u/{stop}", data={"List-Unsubscribe": "One-Click"})
        assert r.status == 200 and "Emails stopped" in await r.text()
        assert (await c.post(f"/u/{stop}")).status == 200                   # pressing twice is harmless
        assert (await c.get("/u/nope")).status == 404
        await c.post(f"/u/{carol}")
    web(bot, fn)
    assert email_state(bot.profiles.get("Alice")) == "off" and email_state(bot.profiles.get("Bob")) == "on"
    assert "email" not in bot.profiles.get("Carol")                         # unconfirmed: forgotten outright


def test_admin_sees_masked_addresses_and_can_send_a_test(tmp_path, monkeypatch):
    from .test_web import auth, with_client

    async def fn(c, bot):
        sent = []
        monkeypatch.setattr(bot.mailer, "_send_sync", sent.append)
        bot.cfg.set_values({"email.smtp_host": "smtp.example", "email.from_address": "bot@example.org",
                            "features.public_url": URL})
        confirmed(bot)
        body = await (await c.get("/api/profiles", headers=auth())).text()
        assert "a***@example.org" in body and ADDR not in body and "stop" not in json.loads(body)[0]["email"]
        assert json.loads(body)[0]["email"]["state"] == "on"
        assert (await c.post("/api/email/test", json={"to": "x"}, headers=auth())).status == 400
        assert (await c.post("/api/email/test", json={"to": ADDR})).status == 401
        assert (await c.post("/api/email/test", json={"to": ADDR}, headers=auth())).status == 200
        assert sent[0]["To"] == ADDR and "smtp_password" in (await (await c.get("/api/settings", headers=auth())).json())["secrets"]
        st = (await (await c.get("/api/status", headers=auth())).json())["email"]
        assert st["sent_today"] == 1 and st["enabled"] is False
    with_client(tmp_path, monkeypatch, fn)


# ---------- relaying a message to another user ----------
from app.main import email_request  # noqa: E402

BOBKEY = "b0b0b0b0b0b0"


def relay_bot(tmp_path, monkeypatch, extra=None):
    bot = mail_bot(tmp_path, monkeypatch, extra)
    confirmed(bot)                                           # Alice accepts email
    confirmed(bot, "Carol Base", "carol@example.org")
    confirmed(bot, "Carol Mobile", "carol2@example.org")
    bot.profiles.set_email("Dave", "dave@example.org")       # never confirmed
    confirmed(bot, "Erin", "erin@example.org")
    bot.profiles.email_switch("Erin", False)                 # switched off
    return bot


def bob(text):
    return dm(text, sender="Bob", key=BOBKEY)


def test_email_command_matching():
    assert email_request("email Alice: running late", "TestBot") == ("Alice", "running late")
    assert email_request("Email to Carol Base :  At 5: bring keys\nthanks", "TestBot") == \
        ("Carol Base", "At 5: bring keys\nthanks")
    assert email_request("@TestBot mail alice: hi", "TestBot") == ("alice", "hi")
    for t in ("email Alice", "email: hi", "email Alice:", "what's my email: status", "set my email to a@example.org",
              "can you email Alice: hi"):
        assert email_request(t, "TestBot") is None, t


def test_relay_sends_exact_words_and_hides_the_address(tmp_path, monkeypatch, caplog):
    bot = relay_bot(tmp_path, monkeypatch)
    with caplog.at_level("DEBUG"):
        go(bot, bob("email alice: Running LATE, back by 5:30 :)"))
    assert bot.mesh.dms[-1] == (BOBKEY, "Emailed Alice. Replies to the email don't come back to the mesh.")
    assert bot.brain.calls == []
    m = bot.outbox[0]
    body = m.get_content()
    assert m["To"] == ADDR and m["Subject"] == "Mesh message from Bob" and "Reply-To" not in m
    assert "\n\nRunning LATE, back by 5:30 :)\n\n" in body and 'node "Bob" (key b0b0b0b0)' in body
    assert "Replies to this email are not delivered" in body
    stop = bot.profiles.get("Alice")["email"]["stop"]
    assert f"{URL}/u/{stop}" in body and m["List-Unsubscribe"] == f"<{URL}/u/{stop}>"
    everything = caplog.text + json.dumps(decisions(tmp_path)) + " ".join(t for _, t in bot.mesh.dms)
    assert ADDR not in everything and stop not in everything
    line = json.loads((tmp_path / "data" / "email_log.jsonl").read_text().splitlines()[-1])
    assert line == {**line, "kind": "relay", "sender": "Bob", "key": BOBKEY, "to": "Alice", "result": "sent"}
    assert "Running" not in json.dumps(line) and ADDR not in json.dumps(line)
    assert bot.mailer.status()["relayed_today"] == 1


def test_relay_recipient_rules(tmp_path, monkeypatch):
    bot = relay_bot(tmp_path, monkeypatch)
    for to, want in (("Dave", "Dave hasn't set up email with me"),          # unconfirmed
                     ("Erin", "Erin hasn't set up email with me"),          # switched off
                     ("Nobody", "Nobody hasn't set up email with me"),
                     ("carol", "More than one person matches: ")):
        go(bot, bob(f"email {to}: hi"), wait=0.15)
        assert bot.mesh.dms[-1][1].startswith(want), bot.mesh.dms[-1][1]
    assert bot.outbox == []
    go(bot, bob("email mobile: hi"))                                        # a unique part of a name
    assert bot.outbox[0]["To"] == "carol2@example.org" and bot.mesh.dms[-1][1].startswith("Emailed Carol Mobile.")
    go(bot, bob("email alice: " + "x" * 600))
    assert "too long" in bot.mesh.dms[-1][1] and len(bot.outbox) == 1


def test_stop_link_ends_relays(tmp_path, monkeypatch):
    bot = relay_bot(tmp_path, monkeypatch)
    go(bot, bob("email alice: one"))
    stop = link_in(bot.outbox[0], "u")
    web(bot, lambda c: c.post(f"/u/{stop}"))
    go(bot, bob("email alice: two"))
    assert len(bot.outbox) == 1 and "hasn't set up email" in bot.mesh.dms[-1][1]


def test_relay_daily_limits(tmp_path, monkeypatch):
    bot = relay_bot(tmp_path, monkeypatch, {"email": {**MAIL["email"], "per_sender_per_day": 2,
                                                      "per_recipient_per_day": 3, "max_per_day": 4}})
    ch = lambda who, key: (bot.dm_keys.__setitem__("@" + who, key),
                           {**bot.cfg.dm_profile(who), **bot.cfg.tool_flags(), "_sender": who})[1]
    send = lambda who, key, to="Alice": run(bot.email_user(ch(who, key), to, "hi"))
    send("Bob", BOBKEY), send("Bob", BOBKEY)
    with pytest.raises(T.ToolError, match="today's limit of 2"):
        send("Bob", BOBKEY)
    send("Zed", "2222aaaa0000")
    with pytest.raises(T.ToolError, match="Alice has had as many"):
        send("Yan", "3333aaaa0000")
    send("Yan", "3333aaaa0000", "Carol Base")
    with pytest.raises(T.ToolError, match="all the email I'm allowed"):
        send("Xia", "4444aaaa0000", "Carol Base")
    assert len(bot.outbox) == 4


def test_relay_is_dm_only_and_shadow_sends_nothing(tmp_path, monkeypatch):
    bot = relay_bot(tmp_path, monkeypatch)
    chan = {**bot.cfg.channel_by_name("#testbot"), "profiles": True, **bot.cfg.tool_flags(), "_sender": "Bob"}
    assert "email_user" not in T.enabled_tools(chan)
    with pytest.raises(T.ToolError, match="direct message only"):
        run(bot.email_user(chan, "Alice", "hi"))
    d = {**bot.cfg.dm_profile("Bob"), **bot.cfg.tool_flags(), "_sender": "Bob"}
    assert "email_user" in T.enabled_tools(d)
    bot.dm_keys["@Bob"] = BOBKEY
    assert run(bot.email_user({**d, "mode": "shadow"}, "Alice", "hi")).startswith("Would email Alice")
    assert run(bot.email_user({**d, "_dry_run": True}, "Alice", "hi")).startswith("Would email Alice")
    assert run(bot.email_tool(d, {"to": "Alice", "message": "hi"}))[0].startswith("Emailed Alice.")
    assert len(bot.outbox) == 1


def test_relay_cannot_inject_headers_or_extra_recipients(tmp_path, monkeypatch):
    bot = relay_bot(tmp_path, monkeypatch)
    d = {**bot.cfg.dm_profile("Bob"), **bot.cfg.tool_flags(), "_sender": "Bob\r\nBcc: evil@example.org"}
    bot.dm_keys["@Bob"] = BOBKEY
    run(bot.email_user(d, "Alice", "hi\r\nBcc: evil2@example.org\r\n\r\nnew body"))
    m = bot.outbox[0]
    assert m["Bcc"] is None and m["Cc"] is None and m["To"] == ADDR
    assert "\n" not in m["Subject"] and "\r" not in m["Subject"]
    raw = m.as_string()
    head = raw.split("\n\n", 1)[0]
    assert "evil2" not in head and not any(l.lower().startswith(("bcc:", "cc:")) for l in head.splitlines())
    with pytest.raises(T.ToolError, match="hasn't set up email"):
        run(bot.email_user(d, "evil@example.org", "hi"))                    # a typed address is not a recipient


def test_relay_failure_tells_the_sender(tmp_path, monkeypatch):
    bot = relay_bot(tmp_path, monkeypatch)

    def boom(m):
        raise OSError("connection refused")
    monkeypatch.setattr(bot.mailer, "_send_sync", boom)
    go(bot, bob("email alice: hi"))
    assert bot.mesh.dms[-1][1] == "I couldn't send that (mail server problem); try again later."
    assert bot.mailer.count(kind="relay") == 0 and bot.mailer.status()["failed_today"] == 1
