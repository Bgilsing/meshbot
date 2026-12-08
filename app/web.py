"""Web control panel: aiohttp, in the bot's own event loop. LAN-bound, login page (user "admin") with a signed
session cookie; HTTP Basic auth is still accepted for scripts.

Login password, in order: the one set from the UI (hashed in data/secrets.json), then WEB_PASSWORD from .env,
else one is generated on first start and written to data/initial_password.txt (mode 600).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import secrets as pysecrets
import time
from html import escape
from pathlib import Path
from urllib.parse import quote

import httpx
import segno
from aiohttp import web

from . import geo, schema
from . import tools as T
from .config import DATA, atomic_write, prompt_slug
from .features import issue_url
from .mailer import MailError
from .profiles import clean, email_state, mask_email, valid_email
from .resources import LIMITS as RES_LIMITS

log = logging.getLogger("meshbot.web")

STATIC = Path(__file__).parent / "web"
USER = "admin"
BOT = web.AppKey("bot", object)
INITIAL_PW = DATA / "initial_password.txt"
COOKIE = "meshbot_session"
SESSION_S = 30 * 86400
routes = web.RouteTableDef()
PUBLIC = ("/login", "/static/")  # reachable without logging in (static files hold no secrets)


# ---------- passwords ----------
def hash_pw(pw: str, salt: bytes | None = None, it: int = 200_000) -> str:
    salt = salt or os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, it)
    return f"pbkdf2${it}${salt.hex()}${h.hex()}"


def check_hash(pw: str, stored: str) -> bool:
    try:
        _, it, salt, h = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(calc.hex(), h)
    except Exception:
        return False


def ensure_password(cfg) -> None:
    if cfg.secrets.get("web_password_hash") or os.environ.get("WEB_PASSWORD"):
        return
    pw = pysecrets.token_urlsafe(12)
    cfg.secrets.set("web_password_hash", hash_pw(pw))
    atomic_write(INITIAL_PW, pw + "\n")
    os.chmod(INITIAL_PW, 0o600)
    log.warning("no web password was set: generated one in %s (log in as admin, then change it in Settings)",
                INITIAL_PW)


def password_ok(cfg, pw: str) -> bool:
    stored = cfg.secrets.get("web_password_hash")
    if stored:
        return check_hash(pw, stored)
    env = os.environ.get("WEB_PASSWORD", "")
    return bool(env) and hmac.compare_digest(pw.encode(), env.encode())


# ---------- sessions ----------
def _session_key(cfg) -> bytes:
    key = cfg.secrets.get("web_session_key")
    if not key:
        key = pysecrets.token_hex(32)
        cfg.secrets.set("web_session_key", key)
    return bytes.fromhex(key)


def _pw_mark(cfg) -> str:
    """Changes whenever the password does, so a password change signs every other session out."""
    src = cfg.secrets.get("web_password_hash") or os.environ.get("WEB_PASSWORD", "")
    return hashlib.sha256(src.encode()).hexdigest()[:16]


def make_session(cfg, now: float | None = None) -> str:
    exp = int((time.time() if now is None else now) + SESSION_S)
    sig = hmac.new(_session_key(cfg), f"{exp}|{_pw_mark(cfg)}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def session_ok(cfg, token: str) -> bool:
    exp, _, sig = str(token or "").partition(".")
    if not exp.isdigit() or int(exp) < time.time():
        return False
    good = hmac.new(_session_key(cfg), f"{exp}|{_pw_mark(cfg)}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(good, sig)


def set_session(request: web.Request, resp: web.StreamResponse) -> None:
    resp.set_cookie(COOKIE, make_session(request.app[BOT].cfg), max_age=SESSION_S, path="/", httponly=True,
                    samesite="Lax", secure=request.scheme == "https")


@web.middleware
async def auth_mw(request: web.Request, handler):
    cfg = request.app[BOT].cfg
    if request.path.startswith(PUBLIC) or session_ok(cfg, request.cookies.get(COOKIE, "")):
        return await handler(request)
    hdr = request.headers.get("Authorization", "")
    if hdr.startswith("Basic "):  # scripts and curl
        try:
            user, _, pw = base64.b64decode(hdr[6:]).decode().partition(":")
        except Exception:
            user, pw = "", ""
        if user == USER and await asyncio.to_thread(password_ok, cfg, pw):
            return await handler(request)
        await asyncio.sleep(1)  # slow down guessing
    if request.path.startswith("/api/"):
        return web.json_response({"error": "login required"}, status=401)
    nxt = request.path_qs if request.path != "/" else ""
    raise web.HTTPFound("/login" + (f"?next={quote(nxt)}" if nxt else ""))


def _safe_next(nxt: str) -> str:
    return nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else "/"


LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>meshbot login</title>
<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
<link rel="stylesheet" href="/static/style.css">
</head><body class="login-page">
<form class="login-box" method="post" action="/login">
  <img class="login-logo" src="/static/logo.svg" alt="meshbot">
  <h2>Sign in</h2>
  {error}
  <input type="hidden" name="next" value="{next}">
  <label>Username<input name="username" id="username" autocomplete="username" value="admin" required></label>
  <label>Password<input name="password" id="password" type="password" autocomplete="current-password"
    required autofocus></label>
  <button class="primary" type="submit">Sign in</button>
</form>
</body></html>"""


@routes.get("/login")
async def get_login(request):
    if session_ok(request.app[BOT].cfg, request.cookies.get(COOKIE, "")):
        raise web.HTTPFound(_safe_next(request.query.get("next", "/")))
    err = '<div class="login-error">Wrong username or password.</div>' if request.query.get("bad") else ""
    return web.Response(text=LOGIN_HTML.replace("{error}", err).replace(
        "{next}", escape(_safe_next(request.query.get("next", "/")))), content_type="text/html",
        headers={"Cache-Control": "no-store"})


@routes.post("/login")
async def post_login(request):
    cfg = request.app[BOT].cfg
    form = await request.post()
    nxt = _safe_next(str(form.get("next") or "/"))
    user, pw = str(form.get("username") or "").strip(), str(form.get("password") or "")
    if user != USER or not await asyncio.to_thread(password_ok, cfg, pw):
        await asyncio.sleep(1)  # slow down guessing
        log.warning("web login failed from %s", request.remote)
        raise web.HTTPSeeOther("/login?bad=1" + (f"&next={quote(nxt)}" if nxt != "/" else ""))
    resp = web.HTTPSeeOther(nxt)
    set_session(request, resp)
    log.info("web login from %s", request.remote)
    raise resp


@routes.post("/logout")
async def post_logout(request):
    resp = web.HTTPSeeOther("/login")
    resp.del_cookie(COOKIE, path="/")
    raise resp


@web.middleware
async def static_mw(request: web.Request, handler):
    """Static files: browsers must revalidate (ETag) every load, so an update shows without a hard refresh."""
    resp = await handler(request)
    if request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@web.middleware
async def error_mw(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except (ValueError, KeyError) as e:
        return web.json_response({"error": str(e).strip("'\"")}, status=400)
    except Exception as e:
        log.exception("web error on %s", request.path)
        return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=500)


def J(data, status=200):
    return web.json_response(data, status=status, dumps=lambda o: __import__("json").dumps(o, default=str))


# ---------- handlers ----------
DM_NOTES = "@direct messages"  # Prompts tab entry; any "@..." name maps to prompts/channels/direct-messages.md


@routes.get("/")
async def index(request):
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@routes.get("/api/status")
async def status(request):
    return J(request.app[BOT].status())


@routes.get("/api/schema")
async def get_schema(request):
    return J(schema.as_json())


def settings_payload(cfg) -> dict:
    values = {path: cfg.value(path) for path in schema.field_index()}
    chans = []
    for raw in cfg.get("channels") or []:
        c = dict(raw)
        c["private"] = not str(c["name"]).startswith("#")
        c["secret_set"] = bool(c.get("secret_env") and os.environ.get(c["secret_env"])) or bool(
            cfg.secrets.channel(c["name"]))
        chans.append(c)
    return {"values": values, "channels": chans,
            "secrets": {"llm_api_key": bool(cfg.secrets.get("llm_api_key")),
                        "llm_api_key_env": bool(os.environ.get("LITELLM_API_KEY")),
                        "openhop_api_key": bool(cfg.secrets.get("openhop_api_key")),
                        "openhop_api_key_env": bool(os.environ.get("OPENHOP_API_KEY")),
                        "qrz": bool(cfg.secrets.get("qrz_username") and cfg.secrets.get("qrz_password")),
                        "repeaterbook_token": bool(cfg.secrets.get("repeaterbook_token")),
                        "guest_passwords": [l.partition("=")[0].strip() for l in
                                            (cfg.secrets.get("guest_passwords") or "").splitlines() if l.strip()],
                        "web_password": bool(cfg.secrets.get("web_password_hash")),
                        "region_mqtt_password": bool(cfg.secrets.get("region_mqtt_password")),
                        "smtp_password": bool(cfg.secrets.get("smtp_password"))},
            "config_error": cfg.last_error}


@routes.get("/api/settings")
async def get_settings(request):
    return J(settings_payload(request.app[BOT].cfg))


@routes.post("/api/settings")
async def post_settings(request):
    cfg = request.app[BOT].cfg
    body = await request.json()
    cfg.set_values(body.get("values") or {})
    log.info("settings changed from web: %s", ", ".join(body.get("values") or {}))
    return J(settings_payload(cfg))


@routes.put("/api/channels")
async def put_channels(request):
    cfg = request.app[BOT].cfg
    body = await request.json()
    old = {c["name"] for c in cfg.get("channels") or []}
    cfg.set_channels(body.get("channels") or [])
    new = {c["name"] for c in cfg.get("channels") or []}
    for gone in old - new:  # drop secrets of removed channels
        cfg.secrets.set_channel(gone, None)
    log.info("channels changed from web: %s", ", ".join(sorted(new)) or "(none)")
    return J(settings_payload(cfg))


def channel_link(cfg, name: str) -> tuple[str, str]:
    """meshcore://channel/add link (the format the MeshCore app and CoreScope use) and its QR code as inline SVG.
    Contains the channel key: only served to the logged-in admin, on request."""
    ch = cfg.channel_by_name(name)
    if not ch:
        raise KeyError("unknown channel")
    if name.startswith("#"):
        key = hashlib.sha256(name.encode()).hexdigest()[:32]  # hashtag channels: key derived from the name
    else:
        key = cfg.channel_secret(ch).hex()  # raises if no secret is set yet
    url = f"meshcore://channel/add?name={quote(name, safe='')}&secret={key}"
    svg = segno.make(url, error="m").svg_inline(scale=6, border=3, dark="#282727", light="#ffffff")
    return url, svg


@routes.post("/api/channels/qr")
async def channel_qr(request):
    cfg = request.app[BOT].cfg
    name = str((await request.json()).get("name", ""))
    url, svg = channel_link(cfg, name)
    log.info("channel join QR shown for %s", name)
    return J({"name": name, "url": url, "svg": svg})


@routes.post("/api/channels/secret")
async def channel_secret(request):
    cfg = request.app[BOT].cfg
    body = await request.json()
    name = str(body.get("name", ""))
    if not cfg.channel_by_name(name):
        raise KeyError("unknown channel")
    if name.startswith("#"):
        raise ValueError("hashtag channels don't use a secret")
    secret = body.get("secret")
    if secret == "generate":
        secret = pysecrets.token_hex(16)
        cfg.secrets.set_channel(name, secret)
        url, svg = channel_link(cfg, name)
        return J({**settings_payload(cfg), "generated": secret, "url": url, "svg": svg})  # to share
    cfg.secrets.set_channel(name, (secret or "").strip() or None)
    return J(settings_payload(cfg))


@routes.post("/api/secrets")
async def post_secrets(request):
    cfg = request.app[BOT].cfg
    body = await request.json()
    if "llm_api_key" in body:
        cfg.secrets.set("llm_api_key", (body["llm_api_key"] or "").strip() or None)
        log.info("LiteLLM API key %s from web", "updated" if body["llm_api_key"] else "cleared")
    if "openhop_api_key" in body:
        cfg.secrets.set("openhop_api_key", (body["openhop_api_key"] or "").strip() or None)
        log.info("openHop API key %s from web", "updated" if body["openhop_api_key"] else "cleared")
    for k in ("qrz_username", "qrz_password"):
        if k in body:
            cfg.secrets.set(k, (body[k] or "").strip() or None)
            request.app[BOT].brain.callsigns._key = None  # new login: drop the old QRZ session
            log.info("%s %s from web", k, "updated" if body[k] else "cleared")
    if "repeaterbook_token" in body:
        cfg.secrets.set("repeaterbook_token", (body["repeaterbook_token"] or "").strip() or None)
        log.info("RepeaterBook token %s from web", "updated" if body["repeaterbook_token"] else "cleared")
    if "region_mqtt_password" in body:
        cfg.secrets.set("region_mqtt_password", (body["region_mqtt_password"] or "").strip() or None)
        log.info("region collector MQTT password %s from web", "updated" if body["region_mqtt_password"] else "cleared")
    if "smtp_password" in body:
        cfg.secrets.set("smtp_password", (body["smtp_password"] or "").strip() or None)
        log.info("SMTP password %s from web", "updated" if body["smtp_password"] else "cleared")
    if "guest_passwords" in body:
        text = "\n".join(l.strip() for l in str(body["guest_passwords"] or "").splitlines() if l.strip())
        bad = [l for l in text.splitlines() if "=" not in l]
        if bad:
            raise ValueError(f"each line must be Name=password (bad: {bad[0][:40]})")
        cfg.secrets.set("guest_passwords", text or None)
        log.info("repeater guest passwords %s from web (%d)", "updated" if text else "cleared",
                 len(text.splitlines()) if text else 0)
    return J(settings_payload(cfg))


@routes.post("/api/password")
async def post_password(request):
    cfg = request.app[BOT].cfg
    body = await request.json()
    new = str(body.get("new") or "")
    if len(new) < 8:
        raise ValueError("password must be at least 8 characters")
    if not await asyncio.to_thread(password_ok, cfg, str(body.get("current") or "")):
        raise ValueError("current password is wrong")
    cfg.secrets.set("web_password_hash", await asyncio.to_thread(hash_pw, new))
    INITIAL_PW.unlink(missing_ok=True)
    log.info("web password changed (other sessions signed out)")
    resp = J({"ok": True})
    set_session(request, resp)  # keep this browser signed in under the new password
    return resp


@routes.get("/api/prompts")
async def get_prompts(request):
    cfg = request.app[BOT].cfg
    sys_p = cfg.prompt_path("system")
    chans = {}
    for c in cfg.channels():
        p = cfg.prompt_path(c["name"])
        chans[c["name"]] = p.read_text() if p.exists() else ""
    p = cfg.prompt_path(DM_NOTES)
    chans[DM_NOTES] = p.read_text() if p.exists() else ""
    return J({"system": sys_p.read_text() if sys_p.exists() else "", "channels": chans})


@routes.put("/api/prompts")
async def put_prompt(request):
    cfg = request.app[BOT].cfg
    body = await request.json()
    which, text = str(body.get("which", "")), str(body.get("text", ""))
    if which not in ("system", DM_NOTES) and not cfg.channel_by_name(which):
        raise KeyError("unknown channel")
    path = cfg.prompt_path(which)
    if which != "system" and not text.strip():
        path.unlink(missing_ok=True)
    else:
        if not text.strip():
            raise ValueError("system prompt can't be empty")
        atomic_write(path, text.rstrip() + "\n")
    log.info("prompt '%s' saved from web", which)
    return J({"ok": True})


@routes.get("/api/raw_config")
async def get_raw(request):
    return J({"text": request.app[BOT].cfg.raw_text()})


@routes.put("/api/raw_config")
async def put_raw(request):
    cfg = request.app[BOT].cfg
    cfg.write_raw((await request.json()).get("text", ""))
    log.info("config.yaml replaced from web (raw editor)")
    return J({"ok": True})


def _int(q, k):
    v = q.get(k)
    return int(v) if v not in (None, "") else None


@routes.get("/api/messages")
async def messages(request):
    q = request.query
    return J(request.app[BOT].history.messages(q.get("channel") or None, min(_int(q, "limit") or 100, 500),
                                                 _int(q, "before"), _int(q, "after")))


@routes.get("/api/decisions")
async def decisions(request):
    q = request.query
    return J(request.app[BOT].history.decisions(q.get("channel") or None, q.get("outcome") or None,
                                                  min(_int(q, "limit") or 50, 500), _int(q, "before"),
                                                  q.get("q") or None))


@routes.get("/api/decisions/{id}")
async def decision(request):
    d = request.app[BOT].history.decision(int(request.match_info["id"]))
    if not d:
        raise KeyError("no such decision")
    return J(d)


def compose_prompt(cfg, channel: str, system_draft: str | None, channel_draft: str | None) -> str | None:
    """Prompt built from unsaved drafts (falling back to the saved files), or None to use the files."""
    if system_draft is None and channel_draft is None:
        return None
    sp, cp = cfg.prompt_path("system"), cfg.prompt_path(channel)
    s = system_draft if system_draft is not None else (sp.read_text() if sp.exists() else "")
    c = channel_draft if channel_draft is not None else (cp.read_text() if cp.exists() else "")
    return s.strip() + ("\n\n## Notes for this channel\n" + c.strip() if c.strip() else "")


@routes.post("/api/playground")
async def playground(request):
    bot = request.app[BOT]
    b = await request.json()
    thread = [t for t in b.get("thread") or [] if str(t.get("text", "")).strip()]
    if not thread:
        raise ValueError("add at least one message")
    prompt = compose_prompt(bot.cfg, b["channel"], b.get("system_draft"), b.get("channel_draft"))
    overrides = {}
    for k, v in (b.get("overrides") or {}).items():
        f = schema.channel_field(k)
        if f and v not in (None, ""):
            overrides[k] = schema.coerce(f, v)
    return J(await bot.playground(b["channel"], thread, prompt, overrides))


@routes.post("/api/replay")
async def replay(request):
    bot = request.app[BOT]
    b = await request.json()
    ids = [int(i) for i in b.get("ids") or []][:20]
    out = []
    for i in ids:
        rec = bot.history.decision(i)
        if not rec:
            continue
        prompt = compose_prompt(bot.cfg, rec["channel"], b.get("system_draft"), b.get("channel_draft"))
        out.append(await bot.replay(i, prompt))
    return J(out)


@routes.post("/api/send")
async def send(request):
    b = await request.json()
    return J(await request.app[BOT].manual_send(str(b.get("channel", "")), str(b.get("text", ""))))


@routes.post("/api/test_llm")
async def test_llm(request):
    """Ping every model in use (primary and fallback). A success also clears that model's failover hold."""
    bot = request.app[BOT]
    out = []
    for m in [x["model"] for x in bot.model_health()]:
        try:
            out.append({"ok": True, **await bot.brain.ping(m)})
        except Exception as e:
            out.append({"ok": False, "model": m, "error": f"{type(e).__name__}: {e}"[:300]})
    return J({"results": out})


@routes.post("/api/test_mesh")
async def test_mesh(request):
    """Check CoreScope and openHop are reachable. Never transmits."""
    return J({"results": await request.app[BOT].meshtools.test()})


@routes.get("/api/hass")
async def hass_tools(request):
    """The Home Assistant MCP server LiteLLM exposes and how each tool is classified. Calls no tools."""
    return J(await request.app[BOT].brain.hass.overview())


@routes.post("/api/test_callsign")
async def test_callsign(request):
    call = str((await request.json()).get("callsign") or "W1AW")
    try:
        text, meta = await request.app[BOT].brain.callsigns.lookup(call)
        return J({"ok": True, "text": text, **meta})
    except Exception as e:
        return J({"ok": False, "error": str(e)[:300]})


@routes.post("/api/test_repeaterbook")
async def test_repeaterbook(request):
    """A live RepeaterBook lookup (skipping the cache) with the saved token and contact."""
    from . import hamtools as H
    bot = request.app[BOT]
    place = str((await request.json()).get("place") or "").strip() or str(bot.cfg.value("tools.weather_location") or "")
    try:
        text, meta = await H.repeaters(getattr(bot.brain, "client", None), place, {"cfg": bot.cfg, "fresh": True})
    except Exception as e:
        log.info("RepeaterBook test for %r failed: %s", place, e)
        return J({"ok": False, "error": str(e)[:300]})
    log.info("RepeaterBook test for %r: %d repeaters", place, meta.get("count", 0))
    lines = text.splitlines()
    return J({"ok": True, "text": lines[0], "sample": lines[1:4], **meta})


@routes.get("/api/models")
async def models(request):
    try:
        return J({"models": await request.app[BOT].brain.models()})
    except Exception as e:
        return J({"models": [], "error": f"{type(e).__name__}: {e}"[:300]})


@routes.post("/api/advert")
async def advert(request):
    """Dashboard button: send an advert now (admin action, ignores the request rate limit)."""
    return J(await request.app[BOT].advertise("dashboard"))


@routes.post("/api/repeater_alerts/check")
async def repeater_alerts_check(request):
    """Dashboard "Check now": run the new-repeater check. Same caps and modes as the schedule, so it can't spam."""
    try:
        return J(await request.app[BOT].check_new_repeaters())
    except T.ToolError as e:
        raise ValueError(str(e))


@routes.get("/api/regions")
async def regions_list(request):
    """Region collector: per-repeater state (regions, last outcome, next try)."""
    bot = request.app[BOT]
    return J({"status": bot.regions.status(), "nodes": bot.regions.table()})


@routes.post("/api/regions/run")
async def regions_run(request):
    """Dashboard "Run now": one pass in the background, ignoring the time window but not the quiet checks."""
    return J(request.app[BOT].run_regions_now())


@routes.get("/api/features")
async def features(request):
    bot = request.app[BOT]
    base = str(bot.cfg.value("features.issue_url") or "")
    items = sorted(bot.features.load(), key=lambda i: (i.get("status") not in ("new", "approved"), -i["updated"]))
    return J([{**i, "issue_url": issue_url(base, i) if base else ""} for i in items])


@routes.patch("/api/features/{fid}")
async def feature_update(request):
    body = await request.json()
    bot = request.app[BOT]
    try:
        fid = int(request.match_info["fid"])
        old = next((i.get("status") for i in bot.features.load() if i["id"] == fid), None)
        item = bot.features.update(fid, body)
        if old is not None and item.get("status") != old:
            bot.feature_status_changed(item, old)  # DMs followers in the background
        return J(item)
    except KeyError as e:
        return J({"error": str(e)}, 404)
    except ValueError as e:
        return J({"error": str(e)}, 400)


@routes.delete("/api/features/{fid}")
async def feature_delete(request):
    try:
        request.app[BOT].features.delete(int(request.match_info["fid"]))
    except KeyError as e:
        return J({"error": str(e)}, 404)
    return J({"ok": True})


@routes.get("/api/profiles")
async def profiles(request):
    out = []
    for p in request.app[BOT].profiles.all():   # the address is masked and the stop token left out
        e = p.get("email") or {}
        out.append({**{k: v for k, v in p.items() if k != "email"},
                    **({"email": {"address": mask_email(e.get("address")), "state": email_state(p)}} if e else {})})
    return J(out)


@routes.post("/api/email/test")
async def email_test(request):
    """Send one test email to an address the admin gives, to check the mail server before switching email on."""
    bot = request.app[BOT]
    body = await request.json()
    to = valid_email(body.get("to"))
    if not to:
        return J({"error": "enter one email address"}, 400)
    text = (f"This is a test email from {bot.cfg.bot_name}, a bot on a MeshCore radio mesh.\n\nIf you can read "
            "this, the mail server settings work. Check that it arrived in the inbox, not in spam.\n")
    try:
        await bot.mailer.send(to, f"Test email from {bot.cfg.bot_name}", text)
    except MailError as e:
        bot.mailer.record("test", "admin", "", "", "failed")
        return J({"error": str(e)}, 502)
    bot.mailer.record("test", "admin", "", "", "sent", len(text))
    return J({"ok": True})


@routes.post("/api/profiles/{name}/release")
async def profile_release(request):
    """Untie a profile from its radio key (for a replaced radio); the next DM from that name claims it."""
    if not request.app[BOT].profiles.release(request.match_info["name"]):
        return J({"error": "that profile isn't tied to a radio"}, 404)
    return J({"ok": True})


@routes.delete("/api/profiles/{name}")
async def profile_delete(request):
    if not request.app[BOT].profiles.clear(request.match_info["name"]):
        return J({"error": "no such profile"}, 404)
    return J({"ok": True})


async def _geocode_place(body: dict) -> dict:
    """body with lat/lon filled from its 'place' (geo.locate); ValueError when the place can't be found."""
    place = clean(body.get("place"), RES_LIMITS["place"])
    if not place:
        raise ValueError("a resource needs a place (ZIP or 'City, ST')")
    try:
        async with httpx.AsyncClient() as client:
            lat, lon, _ = await geo.locate(client, place)
    except T.ToolError as e:
        raise ValueError(f"couldn't geocode {place!r}: {e}")
    except httpx.HTTPError as e:
        raise ValueError(f"geocoding failed: {e}")
    return {**body, "place": place, "lat": lat, "lon": lon}


@routes.get("/api/resources")
async def resources(request):
    return J(request.app[BOT].resources.all())


@routes.post("/api/resources")
async def resource_add(request):
    body = await _geocode_place(await request.json())
    keys = ("kind", "name", "place", "lat", "lon", "radius_mi", "text")
    return J(request.app[BOT].resources.add(**{k: body.get(k) for k in keys}))


@routes.patch("/api/resources/{rid}")
async def resource_update(request):
    body = await request.json()
    if "place" in body:
        body = await _geocode_place(body)
    try:
        return J(request.app[BOT].resources.update(int(request.match_info["rid"]), body))
    except KeyError as e:
        return J({"error": str(e).strip("'\"")}, 404)


@routes.delete("/api/resources/{rid}")
async def resource_delete(request):
    try:
        request.app[BOT].resources.delete(int(request.match_info["rid"]))
    except KeyError as e:
        return J({"error": str(e).strip("'\"")}, 404)
    return J({"ok": True})


@routes.post("/api/rename_companion")
async def rename(request):
    bot = request.app[BOT]
    return J({"name": await bot.mesh.rename(bot.cfg.bot_name)})


@routes.get("/api/logs")
async def logs(request):
    buf = request.app[BOT].logbuf
    after = _int(request.query, "after") or 0
    lines = [] if not buf else [{"seq": s, "level": lv, "text": t} for s, lv, t in buf.lines if s > after]
    return J(lines)


def make_app(bot) -> web.Application:
    app = web.Application(middlewares=[auth_mw, static_mw, error_mw], client_max_size=1024 * 1024)
    app[BOT] = bot
    app.add_routes(routes)
    app.router.add_static("/static/", STATIC)
    return app


async def start_web(bot) -> None:
    host = os.environ.get("WEB_BIND", "127.0.0.1")
    port = int(os.environ.get("WEB_PORT", "8093"))
    ensure_password(bot.cfg)
    runner = web.AppRunner(make_app(bot), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("web UI on http://%s:%s (user %s)", host, port, USER)


__all__ = ["start_web", "make_app", "hash_pw", "check_hash", "prompt_slug"]
