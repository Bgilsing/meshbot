"""Public, read-only page of feature requests, on its own port (PUBLIC_PORT) so a reverse proxy can expose it
without exposing the admin UI. It serves exactly three paths and never shows who asked, where, their words, or
the admin's notes. Off unless PUBLIC_PORT is set.
"""
from __future__ import annotations

import html
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from aiohttp import web

from .features import asks as ask_count, scrub
from .tools import capabilities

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
    ch = {**bot.cfg.dm_profile("x"), "_follow_features": bool(bot.cfg.value("features.notify_followers"))}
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


def make_public_app(bot) -> web.Application:
    app = web.Application(client_max_size=1024)
    app[BOT] = bot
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
