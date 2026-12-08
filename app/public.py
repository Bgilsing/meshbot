"""Public pages, on their own port (PUBLIC_PORT) so a reverse proxy can expose them without exposing the admin UI.
Off unless PUBLIC_PORT is set.

- The read-only feature request list (`/`, `/features.json`, `/favicon.svg`): never shows who asked, where, their
  words, or the admin's notes.
- The profile edit page (`/p/<token>`): reached only through a one-time link the bot sent by direct message.
  Opening it doesn't use the link up (previewers fetch links); saving does. Unknown, used and expired links all
  get the same answer. No JavaScript, nothing cached, a request limit per client address.
- Email confirmation (`/v/<token>`) and stop (`/u/<token>`) pages, linked from the emails the bot sends. Each
  shows one button; only pressing it (a POST) does anything, so a mail scanner opening the link changes nothing.
"""
from __future__ import annotations

import html
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from aiohttp import web

from . import profiles as P
from .features import asks as ask_count, scrub
from .tools import ToolError, capabilities

log = logging.getLogger("meshbot.public")
BOT = web.AppKey("bot", object)
LOGO = Path(__file__).parent / "web" / "favicon.svg"

# Shown in this order; "declined" items and ones the admin hid are never public.
GROUPS = [("approved", "Planned"), ("submitted", "Submitted for development"), ("new", "Under review"),
          ("done", "Done")]
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "public, max-age=60",
}


def public_items(bot) -> list[dict]:
    """The only data that leaves the building: no names, channels, message text or notes."""
    details = bool(bot.cfg.value("features.public_details"))
    out = []
    for i in bot.features.load():
        if i.get("status") not in dict(GROUPS) or i.get("public") is False:
            continue
        item = {"id": i["id"], "summary": scrub(i["summary"], i), "status": i["status"],
                "asks": ask_count(i), "created": i.get("created"), "updated": i.get("updated")}
        if details:
            item["details"] = scrub(i.get("details") or "", i)
        out.append(item)
    out.sort(key=lambda x: (-x["asks"], -(x["updated"] or 0)))
    return out


def _date(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%b %-d, %Y") if ts else ""


def public_capabilities(bot) -> list[str]:
    """What the bot can do, from the direct-message settings (the tools anyone can reach by DM)."""
    ch = {**bot.cfg.dm_profile("x"), **bot.cfg.tool_flags()}
    return capabilities(ch)


def can_section(bot) -> str:
    name = str(bot.cfg.bot_name)
    intro = str(bot.cfg.value("features.public_capabilities_intro") or "").strip() or (
        f"Send {name} a direct message, or say its name on a channel it listens on. "
        "Say 'help' on the mesh for this list.")
    rows = "".join(f"<li>{html.escape(c)}</li>" for c in public_capabilities(bot)) or \
        "<li>Answer questions from what it knows.</li>"
    return (f'<section id="can"><h2>What {html.escape(name)} can do</h2><p class="sub">{html.escape(intro)}</p>'
            f"<ul>{rows}</ul></section>")


def render(bot) -> str:
    items = public_items(bot)
    bot_name = html.escape(str(bot.cfg.bot_name))
    title = html.escape(str(bot.cfg.value("features.public_title") or f"{bot.cfg.bot_name} feature requests"))
    intro = html.escape(str(bot.cfg.value("features.public_intro") or ""))
    sections = []
    for status, label in GROUPS:
        group = [i for i in items if i["status"] == status]
        if not group:
            continue
        rows = []
        for i in group:
            asks = f'{i["asks"]} ask{"s" * (i["asks"] != 1)}'
            det = (f'<p class="det">{html.escape(i["details"])}</p>' if i.get("details") else "")
            rows.append(f'<li id="f{i["id"]}"><div class="top"><span class="sum">{html.escape(i["summary"])}</span>'
                        f'<span class="meta">#{i["id"]} · {asks} · since {_date(i["created"])}</span></div>{det}</li>')
        sections.append(f'<section><h2>{label} <span class="n">{len(group)}</span></h2><ul>{"".join(rows)}</ul>'
                        f'</section>')
    body = "".join(sections) or '<p class="empty">No feature requests yet.</p>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><link rel="icon" href="favicon.svg" type="image/svg+xml">
<style>
:root {{ --bg:#f6f7f9; --panel:#fff; --text:#1d2330; --muted:#6b7385; --line:#e2e5ec; --accent:#2463eb; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#12151b; --panel:#1b1f27; --text:#e4e7ee; --muted:#8d95a8;
  --line:#2b313d; --accent:#6d9bff; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text); font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif; }}
main {{ max-width:760px; margin:0 auto; padding:24px 16px 48px; }}
header {{ display:flex; align-items:center; gap:12px; margin-bottom:8px; }}
header img {{ width:36px; height:36px; }}
h1 {{ font-size:22px; margin:0; }}
.intro {{ color:var(--muted); margin:0 0 24px; }}
.sub {{ color:var(--muted); margin:0 0 8px; font-size:14px; }}
h2 {{ font-size:15px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); margin:28px 0 8px; }}
h2 .n {{ font-weight:400; }}
ul {{ list-style:none; margin:0; padding:0; background:var(--panel); border:1px solid var(--line); border-radius:10px; }}
li {{ padding:12px 14px; border-top:1px solid var(--line); }}
li:first-child {{ border-top:0; }}
li:target {{ outline:2px solid var(--accent); outline-offset:-2px; border-radius:8px; }}
.top {{ display:flex; flex-wrap:wrap; justify-content:space-between; gap:4px 12px; }}
.sum {{ font-weight:600; overflow-wrap:anywhere; }}
.meta {{ color:var(--muted); font-size:13px; white-space:nowrap; }}
.det {{ margin:6px 0 0; color:var(--muted); font-size:14px; white-space:pre-line; overflow-wrap:anywhere; }}
.empty {{ color:var(--muted); }}
footer {{ margin-top:32px; color:var(--muted); font-size:13px; }}
</style></head>
<body><main>
<header><img src="favicon.svg" alt=""><h1>{title}</h1></header>
<p class="intro">{intro or f"Things people have asked {bot_name} for on the mesh that it can't do yet. "
                           "Ask it on the mesh; if it can't help, your idea lands here."}</p>
{can_section(bot)}
{body}
<footer>Updated {datetime.now().strftime("%b %-d, %Y %H:%M")}</footer>
</main></body></html>"""


async def page(request):
    return web.Response(text=render(request.app[BOT]), content_type="text/html", headers=HEADERS)


async def data(request):
    return web.json_response({"features": public_items(request.app[BOT]), "generated": int(time.time())},
                             headers=HEADERS)


async def icon(request):
    return web.FileResponse(LOGO, headers={**HEADERS, "Cache-Control": "public, max-age=86400"})


# ---------- profile edit page ----------
PRIVATE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
                               "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow",
}
NEW_ATTR_ROWS = 3
RATE = (30, 60.0)  # requests per client address per this many seconds, on the token pages
_hits: dict[str, list[float]] = {}

FORM_CSS = """
:root { --bg:#f6f7f9; --panel:#fff; --text:#1d2330; --muted:#6b7385; --line:#e2e5ec; --accent:#2463eb; --bad:#c53030; }
@media (prefers-color-scheme: dark) { :root { --bg:#12151b; --panel:#1b1f27; --text:#e4e7ee; --muted:#8d95a8;
  --line:#2b313d; --accent:#6d9bff; --bad:#ff6b6b; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--text); font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif; }
main { max-width:620px; margin:0 auto; padding:24px 16px 48px; }
header { display:flex; align-items:center; gap:12px; margin-bottom:8px; }
header img { width:36px; height:36px; }
h1 { font-size:22px; margin:0; }
h2 { font-size:15px; margin:24px 0 4px; }
p { margin:0 0 12px; } .muted { color:var(--muted); font-size:14px; }
.card { background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:16px; }
label { display:block; font-weight:600; margin:14px 0 4px; }
label small { font-weight:400; color:var(--muted); }
input[type=text], input[type=email], select { width:100%; padding:8px 10px; font:inherit; color:inherit; background:var(--bg);
  border:1px solid var(--line); border-radius:8px; }
.attr { display:grid; grid-template-columns:minmax(0,2fr) minmax(0,3fr); gap:8px; margin-top:6px; }
.attr span { align-self:center; overflow-wrap:anywhere; }
button { margin-top:20px; padding:10px 18px; font:inherit; font-weight:600; color:#fff; background:var(--accent);
  border:0; border-radius:8px; cursor:pointer; }
.err { color:var(--bad); font-weight:600; }
label.check { font-weight:400; display:flex; gap:8px; align-items:center; }
"""


def _page(bot, title: str, body: str, status: int = 200) -> web.Response:
    name = html.escape(str(bot.cfg.bot_name))
    text = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">'
            f'<title>{html.escape(title)}</title><link rel="icon" href="/favicon.svg" type="image/svg+xml">'
            f'<style>{FORM_CSS}</style></head><body><main>'
            f'<header><img src="/favicon.svg" alt=""><h1>{html.escape(title)}</h1></header>{body}'
            f'<p class="muted" style="margin-top:24px">{name} on the mesh</p></main></body></html>')
    return web.Response(text=text, status=status, content_type="text/html", headers=PRIVATE_HEADERS)


def _gone(bot) -> web.Response:
    """One answer for unknown, used and expired links, so a guess learns nothing."""
    return _page(bot, "This link has expired",
                 '<div class="card"><p>This link has been used or has run out.</p>'
                 f'<p>Send <b>edit my profile</b> to {html.escape(str(bot.cfg.bot_name))} by direct message '
                 'for a new one.</p></div>', status=404)


def _limited(request) -> bool:
    """True when this client address has made too many requests to the token pages."""
    fwd = request.headers.get("X-Forwarded-For", "")
    who = (fwd.split(",")[0].strip() if fwd else "") or str(request.remote or "?")
    now = time.time()
    hits = _hits[who] = [t for t in _hits.get(who, []) if now - t < RATE[1]]
    if len(_hits) > 5000:  # forget idle clients
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > RATE[1]]:
            del _hits[k]
    if len(hits) >= RATE[0]:
        return True
    hits.append(now)
    return False


def _edit_form(bot, rec: dict, prof: dict, error: str = "", vals: dict | None = None) -> web.Response:
    e = html.escape
    v = vals or {"location": prof.get("location", ""), "units": prof.get("units", ""), "about": prof.get("about", "")}
    units = "".join(f'<option value="{u}"{" selected" if v.get("units") == u else ""}>{label}</option>'
                    for u, label in (("", "no preference"), ("imperial", "imperial (F, miles)"),
                                     ("metric", "metric (C, km)")))
    attrs = prof.get("attrs") or {}
    rows = "".join(f'<div class="attr"><span>{e(k)}</span>'
                   f'<input type="text" name="attr:{e(k)}" value="{e(str(val))}" maxlength="{P.ATTR_VALUE}"></div>'
                   for k, val in attrs.items())
    new = "".join(f'<div class="attr"><input type="text" name="newk{i}" placeholder="name, e.g. bands" '
                  f'maxlength="{P.ATTR_KEY}"><input type="text" name="newv{i}" placeholder="what to remember" '
                  f'maxlength="{P.ATTR_VALUE}"></div>' for i in range(NEW_ATTR_ROWS))
    mail = ""
    if bot.mailer.ready():
        state = P.email_state(prof)
        addr = v["email"] if "email" in v else ((prof.get("email") or {}).get("address") or "")
        on = v["email_on"] if "email_on" in v else state != "off"
        note = {"": "Not set.", "waiting": "Waiting for you to confirm it: check that inbox.",
                "on": "Confirmed.", "off": "Confirmed, switched off."}[state]
        mail = f"""<h2>Email</h2>
<p class="muted">Other mesh users can ask the bot to email you a message. They never see your address. A new
address gets a confirmation email first and isn't used until you confirm it. Empty the box to remove it. {note}</p>
<input type="email" name="email" value="{e(str(addr))}" maxlength="254" placeholder="you@example.org">
<label class="check"><input type="checkbox" name="email_on" value="1"{" checked" if on else ""}> Deliver emails
to me</label>"""
    mins = max(1, round((rec["exp"] - time.time()) / 60))
    body = f"""<p class="muted">Profile of <b>{e(str(rec.get("name") or rec["profile"]))}</b>. This page works for
about {mins} more minute{"" if mins == 1 else "s"} and for one save.</p>
{f'<p class="err">{e(error)}</p>' if error else ""}
<form method="post" class="card" autocomplete="off">
<label>Location <small>city, "City, ST" or ZIP code: your default for weather and local questions</small></label>
<input type="text" name="location" value="{e(str(v.get("location") or ""))}" maxlength="{P.LIMITS["location"]}">
<label>Units</label><select name="units">{units}</select>
<label>About you <small>one short line</small></label>
<input type="text" name="about" value="{e(str(v.get("about") or ""))}" maxlength="{P.LIMITS["about"]}">
<h2>Other things to remember</h2>
<p class="muted">Named notes of your own, like a home repeater or how you like answers. Empty a value to forget
it. Up to {P.MAX_ATTRS}.</p>
{rows}{new}
{mail}
<button type="submit">Save profile</button>
</form>"""
    return _page(bot, "Edit your profile", body, status=400 if error else 200)


async def edit_get(request):
    bot = request.app[BOT]
    if _limited(request):
        return _page(bot, "Too many requests", '<div class="card"><p>Wait a minute and try again.</p></div>', 429)
    rec = bot.links.peek("edit", request.match_info["token"])
    if not rec:
        return _gone(bot)
    return _edit_form(bot, rec, bot.profiles.get(rec.get("name") or rec["profile"]) or {})


async def edit_post(request):
    bot = request.app[BOT]
    if _limited(request):
        return _page(bot, "Too many requests", '<div class="card"><p>Wait a minute and try again.</p></div>', 429)
    token = request.match_info["token"]
    rec = bot.links.peek("edit", token)
    if not rec:
        return _gone(bot)
    name = str(rec.get("name") or rec["profile"])
    form = await request.post()
    vals = {k: str(form.get(k) or "") for k in ("location", "units", "about")}
    attrs = {k[5:]: str(val) for k, val in form.items() if k.startswith("attr:")}
    for i in range(NEW_ATTR_ROWS):
        k = str(form.get(f"newk{i}") or "").strip()
        if k:
            attrs[k] = str(form.get(f"newv{i}") or "")
    prof = bot.profiles.get(name) or {}
    mail_on = bot.mailer.ready() and "email" in form
    addr = str(form.get("email") or "").strip()
    old_addr = (prof.get("email") or {}).get("address") or ""
    if mail_on:
        vals.update(email=addr, email_on=bool(form.get("email_on")))
    try:
        bot.profiles.authorize(name, rec.get("key"))
        if mail_on and addr and not P.valid_email(addr):
            raise ValueError("that doesn't look like an email address")
        if P.clean(vals["units"]).lower() not in ("",) + P.UNITS:
            raise ValueError("units must be imperial or metric")
        for raw in attrs:
            if not P.attr_key(raw):
                raise ValueError(f"attribute name {raw[:30]!r} needs letters or digits")
        kept = {**(prof.get("attrs") or {}), **{P.attr_key(k): P.clean(val, P.ATTR_VALUE) for k, val in attrs.items()}}
        if sum(1 for val in kept.values() if val) > P.MAX_ATTRS:
            raise ValueError(f"a profile holds at most {P.MAX_ATTRS} of these; empty one to make room")
        if not bot.links.consume("edit", token):   # everything checked: use the link up, then save
            return _gone(bot)
        bot.profiles.set(name, **{k: vals[k] for k in ("location", "units", "about")})
        if attrs:
            bot.profiles.set_attrs(name, attrs)
        bot.profiles.claim(name, rec.get("key"))
    except ValueError as err:
        return _edit_form(bot, rec, prof, error=str(err)[:1].upper() + str(err)[1:] + ".", vals=vals)
    note = ""
    if mail_on:
        try:
            if not addr and old_addr:
                bot.profiles.remove_email(name)
                bot.links.cancel("verify", rec["profile"])
                bot.links.cancel("code", rec["profile"])
            elif addr and addr != old_addr:
                await bot.email_start(name, addr, rec.get("key"), "web")
                note = (f"A confirmation email is on its way to {addr}. Use the link in it, or send the bot the "
                        "code, to finish.")
            elif addr and P.email_state(prof) in ("on", "off"):
                bot.profiles.email_switch(name, vals["email_on"])
        except ToolError as err:
            note = "Email: " + str(err) + "."
    log.info("profile of %s saved from the web page", name)
    saved = P.describe(bot.profiles.get(name)) or "nothing saved"
    return _page(bot, "Profile saved",
                 f'<div class="card"><p><b>Saved.</b> {html.escape(saved)}.</p>'
                 + (f'<p>{html.escape(note)}</p>' if note else "") +
                 '<p class="muted">This link is now used up. Send <b>edit my profile</b> by direct message for '
                 'another, or just tell the bot what to change.</p></div>')


def _button_page(bot, title: str, text: str, button: str) -> web.Response:
    return _page(bot, title, f'<form method="post" class="card"><p>{html.escape(text)}</p>'
                             f'<button type="submit" style="margin-top:4px">{html.escape(button)}</button></form>')


def _done(bot, title: str, text: str) -> web.Response:
    return _page(bot, title, f'<div class="card"><p>{html.escape(text)}</p></div>')


async def verify_page(request):
    """Email confirmation. GET shows the button; POST confirms and uses the link up."""
    bot = request.app[BOT]
    if _limited(request):
        return _page(bot, "Too many requests", '<div class="card"><p>Wait a minute and try again.</p></div>', 429)
    token = request.match_info["token"]
    rec = bot.links.peek("verify", token)
    if not rec:
        return _gone(bot)
    who = str(rec.get("name") or rec["profile"])
    if request.method != "POST":
        return _button_page(bot, "Confirm your email",
                            f'Deliver mesh messages for the node "{who}" to this email address?', "Yes, confirm")
    if not bot.links.consume("verify", token):
        return _gone(bot)
    try:
        bot.email_confirmed(rec)
    except ToolError as err:
        return _done(bot, "Not confirmed", str(err)[:1].upper() + str(err)[1:] + ".")
    return _done(bot, "Email confirmed", "Done. Other mesh users can now have messages emailed to you. Every email "
                                         "has a link to stop them.")


async def stop_page(request):
    """Stop link in every email. GET shows the button; POST (also a mail client's one-click unsubscribe) switches
    email off for that profile. The link keeps working, so pressing it twice is harmless."""
    bot = request.app[BOT]
    if _limited(request):
        return _page(bot, "Too many requests", '<div class="card"><p>Wait a minute and try again.</p></div>', 429)
    prof = bot.profiles.by_stop(request.match_info["token"])
    if not prof:
        return _gone(bot)
    if request.method != "POST":
        return _button_page(bot, "Stop these emails",
                            f'Stop {bot.cfg.bot_name} sending email to this address for the node "{prof["name"]}"?',
                            "Stop emails")
    if P.email_state(prof) == "waiting":
        bot.profiles.remove_email(prof["name"])      # never confirmed: forget the address altogether
        bot.links.cancel("verify", P.key(prof["name"]))
        bot.links.cancel("code", P.key(prof["name"]))
    else:
        bot.profiles.email_switch(prof["name"], False)
    log.info("email stopped for %s's profile from the stop link", prof["name"])
    return _done(bot, "Emails stopped", "Done. No more email will be sent to this address. The node's owner can "
                                        "switch it back on by messaging the bot.")


def make_public_app(bot) -> web.Application:
    app = web.Application(client_max_size=16 * 1024)
    app[BOT] = bot
    app.router.add_get("/p/{token}", edit_get)
    app.router.add_post("/p/{token}", edit_post)
    for path, handler in (("/v/{token}", verify_page), ("/u/{token}", stop_page)):
        app.router.add_get(path, handler)
        app.router.add_post(path, handler)
    app.router.add_get("/", page)
    app.router.add_get("/features.json", data)
    app.router.add_get("/favicon.svg", icon)
    return app


async def start_public(bot) -> None:
    port = os.environ.get("PUBLIC_PORT", "").strip()
    if not port:
        return
    host = os.environ.get("PUBLIC_BIND", "").strip() or os.environ.get("WEB_BIND", "127.0.0.1")
    runner = web.AppRunner(make_public_app(bot), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, int(port)).start()
    log.info("public feature list on http://%s:%s", host, port)
