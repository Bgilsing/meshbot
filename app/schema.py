"""Every tunable setting, described once. The web UI renders its forms from this, and config validation and
defaults come from it too. Adding a control later is one F(...) line here (plus reading the value in code)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class F:
    key: str                 # key within its section (or within a channel)
    type: str                # int | float | bool | str | text | choice | list | secret
    label: str
    default: Any = None
    help: str = ""
    min: float | None = None
    max: float | None = None
    choices: list | None = None
    placeholder: str = ""
    inherit_from: str | None = None  # per-channel-only field: blank inherits this setting (e.g. llm.model)


# Settings that live under `defaults:` and can be overridden per channel.
CHANNEL_FIELDS = [
    F("model", "model", "Primary model", None,
      "Blank = the primary model in Settings > Model.", inherit_from="llm.model"),
    F("fallback_model", "model", "Fallback model", None,
      "Used when the primary fails or times out. Blank = Settings > Model; 'none' = no fallback.",
      inherit_from="llm.fallback_model"),
    F("mode", "choice", "Mode", "shadow", "live = transmit. shadow = decide and log, never transmit. announce = post the "
      "bot's own announcements (new-repeater alerts, channel tips) and answer only messages that call it directly "
      "(@mention or a reply to it); ignore everything else. off = ignore.",
      choices=["live", "shadow", "announce", "off"]),
    F("eagerness", "choice", "Eagerness", "normal", "How readily the model jumps into the conversation.",
      choices=["low", "normal", "high"]),
    F("max_parts", "int", "Max parts per reply", 3, "Most packets one answer may use.", 1, 6),
    F("packet_text_bytes", "int", "Packet size (bytes)", 140,
      "Bytes for \"Name: text\" in total. The bot name and the 1/3 marker come out of this.", 60, 160),
    F("debounce_s", "float", "Debounce (s)", 4, "Wait this long after the last message before thinking.", 0, 120),
    F("part_gap_s", "float", "Gap between parts (s)", 8, "Lets repeaters finish relaying one part before the next.",
      0, 120),
    F("cooldown_s", "float", "Cooldown (s)", 2, "Minimum time between replies on one channel.", 0, 3600),
    F("max_replies_per_hour", "int", "Max replies / hour", 300,
      "Per channel. A safety net against runaway loops, set high so normal use never hits it; lower it if the bot "
      "gets too busy.", 0, 5000),
    F("per_sender_per_hour", "int", "Max replies / sender / hour", 100,
      "Replies one person can trigger per hour. Lower it if someone floods the bot.",
      0, 1000),
    F("history", "int", "Context messages", 30, "Recent messages sent to the model.", 1, 200),
    F("history_max_age_h", "float", "Context max age (h)", 12, "Older messages are left out of the context.",
      0.1, 720),
    F("web_search", "bool", "Web search + read pages", False,
      "Let the model search the web (LiteLLM's Brave MCP tool) and read the pages it finds. Slower replies."),
    F("weather", "bool", "Weather tool", True, "Let the model look up current weather, forecast and NWS alerts."),
    F("callsign_lookup", "bool", "Callsign lookup", True,
      "Look up amateur callsigns: first name, last initial and city/state only. Uses QRZ when its login is set in "
      "Secrets, otherwise free US FCC data (callook.info)."),
    F("hamtools", "bool", "Ham radio tools", True,
      "Ham radio questions: HF band and propagation conditions (HamQSL + NOAA SWPC), more topics later. Licensed "
      "hams (a callsign in their node name) are told about it when radio comes up."),
    F("mesh_data", "bool", "Mesh data tools", False,
      "Let the model look up nodes, hops, network activity (CoreScope) and our repeater's stats (openHop). "
      "Read-only, nothing is transmitted."),
    F("home_assistant", "choice", "Home Assistant", "off",
      "off = no access. read = look up states and sensors only. control = may switch any device. "
      "Private channels only: hashtag channels never get access, whatever this says.",
      choices=["off", "read", "control"]),
    F("radio_queries", "bool", "Radio queries", False,
      "Also let it transmit: log in to a named repeater as guest for its neighbors/status, and run live path "
      "discovery. Uses airtime; capped in Settings > Mesh data. Needs Mesh data tools on."),
    F("more_pages", "int", "Batches for 'more'", 10,
      "A long list (say, every repeater heard today) is numbered over the whole answer (1/8, 2/8...): the first "
      "Max parts go out at once and anyone replies 'more' for the next batch. This is the most batches one "
      "answer may hold (10 x 3 parts = 30 packets); 0 = off (long answers are shortened instead). Unsent parts "
      "expire after 30 minutes.", 0, 30),
    F("feature_requests", "bool", "Log feature requests", True,
      "When someone asks for something the bot can't do yet but could be built, it adds it to the Features "
      "list for you to review."),
    F("advert_requests", "bool", "Advert on request", True,
      "Let people ask the bot to send an advert (so their node learns it and can DM it). Rate-limited in "
      "Settings > Adverts. Not sent in shadow mode."),
]
CHANNEL_FIELDS.append(F("profiles", "bool", "User profiles", False,
                        "Let senders' saved profiles personalize answers here; saving or viewing a profile is "
                        "DM-only."))
SIGNOFF = F("ham_signoff", "bool", "Sign off to hams", True,
            "When the asker's node name holds an amateur callsign, end the reply with the sign-off (Settings > "
            "General).")
HELP_CMD = F("help_command", "bool", "'help' command", True,
             "'help' (or 'commands', 'menu', '?') lists what the bot can do here, without a model call.")
PING_CMD = F("ping_command", "bool", "'ping' command", False,
             "'ping' (or '/ping', '!ping') gets 'pong' with how the message arrived: hops, the relays it "
             "came through and how many observers heard it. No model call. On an announce channel it answers "
             "without the bot being called.")
CHANNEL_FIELDS += [SIGNOFF, HELP_CMD, PING_CMD]

# Direct messages: one profile for every sender. Same meaning as the channel fields; blank model = Settings > Model.
DIRECT_FIELDS = [
    F("mode", "choice", "Mode", "shadow",
      "live = answer DMs. shadow = decide and log, never transmit. off = ignore DMs. DMs are always answered "
      "(no eagerness), subject to the caps below.", choices=["live", "shadow", "off"]),
    F("model", "model", "Primary model", "", "Blank = Settings > Model."),
    F("fallback_model", "model", "Fallback model", "", "Blank = Settings > Model; 'none' = no fallback."),
    F("max_parts", "int", "Max parts per reply", 3, "Most messages one answer may use.", 1, 6),
    F("packet_text_bytes", "int", "Message size (bytes)", 150,
      "Bytes of text per DM (MeshCore's limit is 160). No name prefix in DMs.", 60, 160),
    F("debounce_s", "float", "Debounce (s)", 2, "Wait this long after the last message before thinking.", 0, 120),
    F("part_gap_s", "float", "Gap between parts (s)", 4, "Pause between parts of one answer.", 0, 120),
    F("cooldown_s", "float", "Cooldown (s)", 0, "Minimum time between replies to one sender.", 0, 3600),
    F("max_replies_per_hour", "int", "Max DM replies / hour", 500, "All senders together.", 0, 5000),
    F("per_sender_per_hour", "int", "Max replies / sender / hour", 100, "", 0, 5000),
    F("history", "int", "Context messages", 20, "Recent messages of that conversation sent to the model.", 1, 200),
    F("history_max_age_h", "float", "Context max age (h)", 12, "", 0.1, 720),
    F("web_search", "bool", "Web search + read pages", False, ""),
    F("weather", "bool", "Weather tool", True, ""),
    F("callsign_lookup", "bool", "Callsign lookup", True, ""),
    F("hamtools", "bool", "Ham radio tools", True, ""),
    F("mesh_data", "bool", "Mesh data tools", False, ""),
    F("radio_queries", "bool", "Radio queries", False, "Needs Mesh data tools on."),
    F("more_pages", "int", "Batches for 'more'", 10, "Long lists go out Max parts at a time; 'more' sends the "
      "next batch. 0 = off.", 0, 30),
    F("feature_requests", "bool", "Log feature requests", True, ""),
    F("advert_requests", "bool", "Advert on request", True, ""),
]
DIRECT_FIELDS.append(F("profiles", "bool", "User profiles", True,
                       "People can ask the bot to remember their location, units and a line about themselves "
                       "(\"clear my profile\" forgets it). Used to personalize answers."))
DIRECT_FIELDS += [SIGNOFF, HELP_CMD, PING_CMD]

SECTIONS = [
    {"id": "general", "title": "General", "prefix": "", "fields": [
        F("enabled", "bool", "Transmit enabled", True,
          "Kill switch. Off = the bot keeps deciding and logging but never transmits."),
        F("bot_name", "str", "Bot name", "MeshBot",
          "Must match the openHop companion's node name. Use 'Rename companion' on the dashboard after changing it."),
        F("ignore_senders", "list", "Ignore senders", [],
          "Never reply to these (other bots). One per line, case-insensitive."),
        F("signoff_text", "str", "Ham sign-off", ",73",
          "Added to the end of a reply to someone whose node name holds a callsign (where 'Sign off to hams' is "
          "on). Not added when the reply already ends in 73."),
        F("ping_cooldown_s", "float", "Ping cooldown per sender (s)", 30,
          "Shortest time between 'pong' replies to one sender (where the 'ping' command is on). Stops two bots "
          "ping-ponging each other.", 0, 3600),
        F("ping_wait_s", "float", "Ping: wait for route data (s)", 3,
          "How long a 'pong' may wait for CoreScope to show the route and observers of the ping. 0 = answer at "
          "once with the hop count only.", 0, 15),
        F("heartbeat_url", "str", "Uptime Kuma push URL", "", "Optional. Pinged every 60 s while connected.",
          placeholder="http://uptime-kuma:3001/api/push/..."),
    ]},
    {"id": "llm", "title": "Model (LiteLLM)", "prefix": "llm", "fields": [
        F("base_url", "str", "Base URL", "http://localhost:4000/v1",
          "OpenAI-compatible endpoint (LiteLLM recommended: web search and Home Assistant use its MCP servers), "
          "ending in /v1."),
        F("model", "model", "Primary model", "",
          "Default for every channel (channels can override). Model name as LiteLLM knows it."),
        F("fallback_model", "model", "Fallback model", "",
          "Used when the primary errors or times out, e.g. a local model for when the internet is down. "
          "Blank = no fallback."),
        F("primary_timeout_s", "float", "Primary timeout (s)", 20,
          "How long to wait for the primary before switching to the fallback. Short = fast failover. "
          "Only applies when a fallback is set.", 3, 600),
        F("failover_hold_s", "float", "Failover hold (s)", 300,
          "After the primary fails, go straight to the fallback for this long, then try the primary again.", 0, 86400),
        F("temperature", "float", "Temperature", 0.4, "Lower = more consistent, higher = more creative.", 0, 2),
        F("max_tokens", "int", "Max tokens", 2000, "Upper bound on the model's output when thinking is off. A paged "
          "long answer ('more') needs room: about 1500.", 50, 8000),
        F("thinking_max_tokens", "int", "Max tokens (thinking on)", 10000,
          "Used instead of Max tokens when thinking is on: the reasoning counts against the limit too. "
          "Raise Timeout as well if replies start timing out.", 200, 32000),
        F("timeout_s", "float", "Timeout (s)", 60, "Give up on a model call after this long.", 5, 600),
        F("thinking", "bool", "Thinking (reasoning)", False, "Qwen3-style reasoning: slower, sometimes smarter."),
        F("response_format", "choice", "Response format", "json_schema",
          "How JSON output is requested. Falls back automatically if the backend rejects it.",
          choices=["json_schema", "json_object", "none"]),
    ]},
    {"id": "tools", "title": "Tools (search, pages, weather)", "prefix": "tools", "fields": [
        F("search_tool", "str", "MCP tool", "brave_web_search",
          "Tool name as LiteLLM lists it (/mcp-rest/tools/list). Turn search on per channel or in Channel defaults."),
        F("max_searches", "int", "Max tool calls per reply", 4,
          "Searches + page reads + weather lookups for one reply. Each call adds a few seconds.", 1, 8),
        F("search_results", "int", "Results per search", 5, "How many results the model gets back.", 1, 10),
        F("search_country", "str", "Country", "US", "Two-letter country code for results (ALL for none)."),
        F("page_max_chars", "int", "Page text limit (chars)", 5000,
          "How much of a page the model gets. Long pages are trimmed to the parts matching what it's looking for.",
          1000, 20000),
        F("weather_location", "str", "Default weather location", "",
          "Used when someone asks about the weather without saying where. City, 'City, ST' or ZIP."),
        F("weather_units", "choice", "Weather units", "imperial", "", choices=["imperial", "metric"]),
    ]},
    {"id": "hamtools", "title": "Ham radio tools (repeaters)", "prefix": "hamtools", "fields": [
        F("repeaterbook_contact", "str", "RepeaterBook contact", "",
          "Your contact email (or URL), sent in the User-Agent as RepeaterBook requires. Needs the RepeaterBook "
          "token in Secrets; without both, repeater questions fall back to web search."),
        F("repeater_radius_mi", "float", "Repeater radius (mi)", 25, "How far from the place to list repeaters.",
          5, 150),
        F("repeater_max", "int", "Max repeaters listed", 30, "Nearest ones first; the rest are counted only.", 5, 60),
    ]},
    {"id": "mesh", "title": "Mesh data (CoreScope, openHop, radio queries)", "prefix": "mesh", "fields": [
        F("corescope_url", "str", "CoreScope URL", "http://127.0.0.1:8090", "CoreScope (MeshCore network analyzer) API; no auth."),
        F("openhop_url", "str", "openHop URL", "http://127.0.0.1:8000",
          "openHop's web API. Needs the openHop API key in Secrets; only read-only endpoints are called."),
        F("cache_s", "float", "Cache (s)", 60, "Reuse fetched map data this long.", 0, 3600),
        F("channels_days", "float", "Active channels: window (days)", 90,
          "'channels' lists hashtag channels with a post in this many days, from CoreScope's channel activity. "
          "CoreScope can't look back further than it keeps packets.", 1, 365),
        F("channels_region", "str", "Active channels: regions", "",
          "Comma-separated region (IATA) codes to count posts from. Blank = everything this CoreScope sees."),
        F("channels_min_posts", "int", "Active channels: fewest posts", 1,
          "Leave out channels CoreScope has counted fewer posts on than this. Raise it to drop channels from "
          "far away that were only heard a few times.", 1, 100000),
        F("channels_exclude", "list", "Active channels: leave out", [], "Channel names never listed, one per line."),
        F("channels_max", "int", "Active channels: most listed", 40, "", 1, 200),
        F("online_minutes", "float", "Observer online window (min)", 15,
          "An observer counts as online if it was seen this recently.", 1, 1440),
        F("radio_max_per_hour", "int", "Radio queries / hour", 45,
          "Most transmitting queries (guest logins, path discoveries) per hour, all channels.", 0, 60),
        F("radio_timeout_s", "float", "Radio query timeout (s)", 45,
          "How long to wait for a reply over the air, per step (login, then the request), covering all its attempts.",
          5, 180),
        F("radio_attempts", "int", "Attempts per radio request", 3,
          "Logins, neighbour/status requests and path discoveries are resent this many times before giving up: "
          "the mesh drops packets. Logins always flood with a fresh path; other requests flood on their last try.",
          1, 6),
        F("radio_cache_s", "float", "Radio result cache (s)", 600,
          "Repeat questions about the same repeater reuse the last answer instead of transmitting again.", 0, 86400),
        F("default_guest_password", "str", "Default guest password", "",
          "Tried when a repeater has no password of its own in Secrets > Repeater guest passwords. Usually blank."),
    ]},
    {"id": "direct", "title": "Direct messages", "prefix": "direct", "fields": DIRECT_FIELDS},
    {"id": "advert", "title": "Adverts", "prefix": "advert", "fields": [
        F("interval_h", "float", "Advert every (h)", 48,
          "Send an advert this often so nodes can find the bot and DM it. 0 = never on a schedule.", 0, 720),
        F("flood", "bool", "Flood adverts", True,
          "On = relayed across the mesh. Off = zero-hop, only nodes that hear the repeater directly."),
        F("request_min_interval_min", "float", "Min time between requested adverts (min)", 10,
          "When someone asks for an advert over the mesh. The Dashboard button ignores this.", 1, 1440),
    ]},
    {"id": "repeater_alerts", "title": "New repeater alerts", "prefix": "repeater_alerts",
     "help": "Posts on a channel when CoreScope shows repeaters near a place that weren't there before. The first "
             "check only learns what's already there. It posts only when that channel is in live or announce mode "
             "(announce = post alerts, answer only direct @mentions; shadow mode just logs what it would say), and the caps below keep it from spamming the channel.",
     "fields": [
        F("enabled", "bool", "Enabled", False, "Check CoreScope for new repeaters and announce them."),
        F("channel", "str", "Channel", "", "Name of a configured channel to post on, exactly as on the Channels tab."),
        F("location", "str", "Centre location", "", "ZIP code, 'City, ST' or place name the radius is measured from."),
        F("radius_mi", "float", "Radius (mi)", 150, "Only repeaters with a position within this distance count.",
          5, 1000),
        F("check_every_min", "float", "Check every (min)", 30, "How often CoreScope is checked. Nothing is transmitted "
          "unless there's something to announce.", 5, 1440),
        F("min_gap_h", "float", "Min time between posts (h)", 6,
          "Repeaters found sooner are held and announced together in the next post.", 0, 168),
        F("max_per_day", "int", "Max posts per day", 3, "Most alert posts in any 24 hours.", 1, 24),
        F("max_listed", "int", "Repeaters named per post", 5,
          "The rest are counted as '+N more'. Fewer are named if the post would not fit in the channel's max parts.",
          1, 20),
    ]},
    {"id": "region_collector", "title": "Region collector", "prefix": "region_collector",
     "help": "Asks repeaters over the radio which regions (scopes) they serve and publishes the answers to CoreScope "
             "on its client-regions MQTT topic (CoreScope needs clientRegions enabled). One repeater at a time, inside "
             "the time window, only while the mesh is quiet. A route is learned by flooding a guest login; it is "
             "trusted only once a request over it was answered and only if it starts at an allowed first hop. "
             "Repeaters that don't answer back off exponentially.",
     "fields": [
        F("enabled", "bool", "Enabled", False, "Run the collector on its schedule. Needs the bot's transmit switch on."),
        F("ignore_window", "bool", "Run any time (ignore schedule)", False,
          "Override the window and days below: run whenever the mesh is quiet. Turn off to go back to the schedule."),
        F("window_start", "time", "Window start", "01:00",
          "24-hour local time (America/Indiana/Indianapolis) the collector may start. Start = end means all day; "
          "a window may cross midnight (22:00 to 06:00)."),
        F("window_end", "time", "Window end", "06:00", "Local time it stops starting new repeaters."),
        F("days", "list", "Days", [], "Days it may run (mon, tue, ...), one per line. Empty = every day."),
        F("pass_interval_min", "float", "Pass every (min)", 2,
          "How often a pass starts inside the window. Each pass asks up to 'Repeaters per pass'.", 1, 1440),
        F("max_targets_per_run", "int", "Repeaters per pass", 30, "Most repeaters asked in one pass.", 1, 200),
        F("target_gap_s", "float", "Gap between repeaters (s)", 20,
          "Pause after each repeater; the quiet check runs again before the next, counting packets only over the "
          "end of the pause (after the first 5 s, at most 30 s) so echoes of its own requests don't count. Under "
          "15 s skips the packet-rate check.", 0, 3600),
        F("region_attempts", "int", "Region request tries", 3,
          "Tries per repeater per visit. Repeaters answer at most 4 anonymous requests per 3 minutes from everyone, "
          "so keep this low.", 1, 3),
        F("retry_gap_s", "float", "Gap between tries (s)", 5, "Pause between tries to the same repeater.", 1, 120),
        F("request_timeout_s", "float", "Request timeout (s)", 8, "Wait for each answer this long.", 2, 60),
        F("login_attempts", "int", "Route-learning logins", 5,
          "Flooded guest logins (each re-floods) to learn a direct route.", 1, 6),
        F("login_timeout_s", "float", "Login timeout (s)", 10, "Wait for each login reply this long.", 3, 60),
        F("max_hops", "int", "Max relays", 3, "Skip repeaters whose learned route has more relays than this.", 0, 8),
        F("allowed_first_hops", "list", "Allowed first hops", [],
          "Hex key prefixes of the repeaters a route may start at (one per line), e.g. your rooftop repeater. "
          "A route through anything else is re-flooded once, then rejected. Empty = any."),
        F("distrust_after", "int", "Distrust route after", 1,
          "Failed visits (no region answer and no status answer) before a stored route is dropped and re-learned "
          "by flooding.", 1, 10),
        F("refresh_days", "float", "Re-ask answered repeaters after (days)", 7, "", 0.5, 90),
        F("retry_backoff_h", "float", "First retry after a failure (h)", 1,
          "Doubles with every further failure. Reachable repeaters that never answer regions wait 4x longer.",
          0.5, 168),
        F("max_backoff_days", "float", "Longest backoff (days)", 2, "", 0.5, 90),
        F("heard_within_days", "float", "Only repeaters heard within (days)", 3,
          "CoreScope must have heard the repeater this recently.", 0.5, 30),
        F("exclude", "list", "Exclude", [], "Repeater names or hex key prefixes never to ask, one per line."),
        F("user_requests", "bool", "Scan on request", True,
          "People can ask the bot to scan a repeater now ('scan my repeater X for regions'), by DM or on a channel "
          "with Mesh data tools on. A requested repeater skips its backoff and goes first; the requester gets the "
          "result by DM. Still waits for the quiet checks."),
        F("requests_anytime", "bool", "Requests ignore the window", True,
          "Serve scan requests outside the time window too (only the requested repeaters)."),
        F("requests_per_sender_per_day", "int", "Requests / sender / day", 3, "", 0, 50),
        F("max_pending_requests", "int", "Most queued requests", 10, "", 1, 100),
        F("request_expire_h", "float", "Give up on a request after (h)", 24,
          "A request not served by then (mesh never quiet) is dropped and the requester told.", 1, 168),
        F("max_airtime_pct", "float", "Quiet: max airtime (%)", 10,
          "Don't transmit while the home repeater's airtime use is above this (needs the openHop key).", 1, 100),
        F("max_rx_per_min", "float", "Quiet: max packets/min", 6,
          "Don't transmit while the home repeater hears more than this many packets per minute.", 0.5, 120),
        F("quiet_after_bot_s", "float", "Quiet: after bot activity (s)", 60,
          "Wait this long after the bot last sent or received a message.", 0, 3600),
        F("reserve_for_bot", "int", "Radio budget kept for the bot", 10,
          "Pause while the bot's own radio queries leave fewer than this many of 'Radio queries / hour' (Mesh "
          "data). The collector's own requests don't count against that budget.", 0, 60),
        F("max_floods_per_hour", "int", "Max flood logins / hour", 40,
          "Flooded logins cost airtime across the whole mesh; this caps them.", 1, 60),
        F("mqtt_host", "str", "MQTT host", "127.0.0.1", "CoreScope's MQTT broker."),
        F("mqtt_port", "int", "MQTT port", 1883, "", 1, 65535),
        F("mqtt_username", "str", "MQTT username", "",
          "Broker login allowed to write meshcore/client/<companion key>/#; password in Secrets."),
    ]},
    {"id": "features", "title": "Feature requests", "prefix": "features", "fields": [
        F("issue_url", "str", "New issue URL", "https://github.com/Bgilsing/meshbot/issues/new",
          "Where \"Submit\" on the Features tab opens a pre-filled issue. It carries only the request, never "
          "who asked or where."),
        F("public_url", "str", "Public page URL", "",
          "Where people can see the feature list online (your reverse proxy's address for PUBLIC_PORT, e.g. "
          "https://bot.example.net). The bot shares it when it logs a request or when someone asks for the "
          "list. Blank = never mentioned."),
        F("public_title", "str", "Public page title", "",
          "Title of the public feature list (served on PUBLIC_PORT, see README). Blank = '<bot name> feature "
          "requests'."),
        F("public_intro", "str", "Public page intro", "", "One line under the title. Blank = a default."),
        F("public_capabilities_intro", "str", "Public page: how to reach the bot", "",
          "One line under 'What <bot> can do' on the public page. Blank = a default (DM it, or say its name "
          "on a channel)."),
        F("public_details", "bool", "Show details publicly", False,
          "Off = the public page shows only titles, status and ask counts. The model writes the details from "
          "what people said, so check them before turning this on. Who asked, where, and your notes are never "
          "shown."),
        F("notify_followers", "bool", "DM followers on status change", True,
          "People can say 'follow #N' to get a direct message when you change that request's status. DMs only go "
          "out while Direct messages are live; otherwise they're logged."),
    ]},
    {"id": "profile_links", "title": "Profile edit links", "prefix": "profile_links",
     "help": "People can DM 'edit my profile' to get a private one-time link to a web page where they change their "
             "saved profile. Needs the public page (PUBLIC_PORT) published at Settings > Feature requests > Public "
             "page URL, and User profiles on for direct messages. A profile belongs to the radio that first saved "
             "it; another node using the same name can't read or change it (Profiles tab > Release key undoes that "
             "for a replaced radio).",
     "fields": [
        F("enabled", "bool", "Enabled", True, "Off = no links are sent; profiles are still managed by DM."),
        F("minutes", "float", "Link works for (min)", 30, "The link stops working after this long, or once saved.",
          5, 1440),
        F("per_hour", "int", "Links per person per hour", 3, "", 1, 60),
    ]},
    {"id": "email", "title": "Email", "prefix": "email",
     "help": "Lets people add an email address to their profile and have mesh messages delivered to it: someone "
             "DMs 'email <name>: <message>' and it goes to that person's address, which the sender never sees. An "
             "address is only used after its owner confirms it (a code and a link are emailed to it), and every "
             "email has a stop link. Needs an SMTP server, the SMTP password under Secrets, and the public page URL "
             "(Settings > Feature requests) for the confirm and stop links. Use 'Send a test email' on the "
             "dashboard before switching it on.",
     "fields": [
        F("enabled", "bool", "Enabled", False, "Off = no email is sent and nobody can add an address."),
        F("smtp_host", "str", "SMTP server", "", "Host name of the mail server."),
        F("smtp_port", "int", "SMTP port", 587, "587 (STARTTLS) or 465 (TLS). Mail is never sent unencrypted.",
          1, 65535),
        F("smtp_user", "str", "SMTP username", "", "Usually the full mailbox address. Blank = no login."),
        F("from_address", "str", "From address", "", "The address mail is sent from. Most servers only allow the "
          "mailbox's own address."),
        F("from_name", "str", "From name", "", "Shown beside the address. Blank = the bot's name."),
        F("per_sender_per_day", "int", "Emails per sender per day", 5, "", 1, 1000),
        F("per_recipient_per_day", "int", "Emails per recipient per day", 10, "", 1, 1000),
        F("max_per_day", "int", "Emails per day in total", 50, "Everything the bot sends, confirmations included.",
          1, 10000),
        F("max_chars", "int", "Longest message (characters)", 500, "", 50, 2000),
        F("confirm_hours", "float", "Confirmation works for (h)", 24, "", 1, 168),
    ]},
    {"id": "node_personas", "title": "Node personas", "prefix": "node_personas",
     "help": "Greet chosen nodes in character: when a node whose name contains a rule's text sends a message, the bot "
             "first sends one short line written the way the rule says, then its normal answer as the next message. "
             "Follows the conversation's mode (nothing is sent in shadow or off, or on an announce channel unless "
             "the bot is called) and its rate limits.",
     "fields": [
        F("enabled", "bool", "Enabled", False, ""),
        F("rules", "list", "Rules", [],
          "One per line: part of a node name | how to open. Example: Dave | Address them as Dave, in the dry, "
          "ominous style of a ship's computer. The name part matches anywhere in the node name, ignoring case; "
          "the first matching rule wins."),
        F("when", "choice", "Send the line", "every message",
          "every message = for each message from a matching node, whether or not the bot then answers. "
          "when answering = only ahead of an answer the bot was going to send anyway.",
          choices=["every message", "when answering"]),
        F("cooldown_s", "float", "Cooldown per node (s)", 0,
          "Shortest time between persona lines to the same node. 0 = every time.", 0, 86400),
        F("gap_s", "float", "Pause before the answer (s)", 4,
          "Wait between the persona line and the normal answer.", 0, 60),
    ]},
    {"id": "tips", "title": "Tips & discoverability", "prefix": "tips", "fields": [
        F("enabled", "bool", "Tips", True,
          "Add one short tip to the end of a reply now and then (only in spare bytes of the last packet, never "
          "an extra packet). Also switches the first-contact hint and the channel tip."),
        F("interval_days", "int", "Same tip again after (days)", 7, "How often the same person may see the same tip",
          1, 90),
        F("first_contact_hint", "bool", "First-contact hint", True,
          "The first DM reply to someone new ends with \"Say 'help' to see what I can do.\" when it fits."),
        F("channel", "str", "Channel for a periodic tip", "",
          "The only unsolicited traffic: post a short 'say help' line with a rotating tip on this channel. "
          "Blank = off. Only posts while that channel is live or announce."),
        F("channel_interval_h", "int", "Channel tip every (h)", 168, "", 24, 720),
    ]},
    {"id": "home_assistant", "title": "Home Assistant (LiteLLM MCP)", "prefix": "home_assistant", "fields": [
        F("mcp_server", "str", "MCP server name", "",
          "The Home Assistant server's name in LiteLLM. Blank = find one named like home assistant / hass. The "
          "LiteLLM API key must be allowed to use it. Turn it on per channel (read or control)."),
        F("read_tools", "list", "Read tools",
          ["ha_get_state", "ha_search", "ha_get_overview", "ha_get_history", "ha_list_floors_areas", "ha_get_todo",
           "ha_get_zone", "ha_config_get_calendar_events", "GetLiveContext", "GetDateTime", "todo_get_items"],
          "Lookups offered in read and control mode. One tool name per line (patterns like ha_get_* allowed). "
          "Tools on no list (admin: restart, backups, config editing, deletes...) are never offered."),
        F("control_tools", "list", "Control tools",
          ["ha_bulk_control", "ha_call_service", "ha_set_todo_item", "Hass*"],
          "Extra tools offered in control mode only. Hass* = Home Assistant's built-in Assist tools."),
        F("blocked_tools", "list", "Blocked tools", [],
          "Never offered, even if on a list above. A word matched anywhere in the name, or a pattern."),
        F("blocked_services", "list", "Blocked services", [],
          "Optional: service calls to refuse even in control mode, as domain.service (patterns allowed, e.g. "
          "lock.unlock or alarm_control_panel.*). Also matched against target entity IDs. Empty = any device."),
        F("max_result_chars", "int", "Result size limit (chars)", 4000,
          "Longer tool results (e.g. a full house state dump) are cut to this.", 500, 20000),
        F("cache_s", "float", "Tool list cache (s)", 300, "How long to reuse the server's tool list.", 0, 86400),
    ]},
    {"id": "companion", "title": "openHop companion", "prefix": "companion", "fields": [
        F("host", "str", "Host", "127.0.0.1", "Changing this reconnects."),
        F("port", "int", "Port", 5070, "Changing this reconnects.", 1, 65535),
        F("path_hash_bytes", "choice", "Path hash size (bytes)", "1",
          "Bytes per repeater hash in the paths of packets the bot sends; match your network (1, 2 or 3). "
          "Applied to the companion on every connect; changing it reconnects.", choices=["1", "2", "3"]),
    ]},
    {"id": "defaults", "title": "Channel defaults", "prefix": "defaults",
     "fields": [f for f in CHANNEL_FIELDS if not f.inherit_from]},
]

CHANNEL_KEYS = tuple(f.key for f in CHANNEL_FIELDS)


def field_index() -> dict[str, F]:
    """'llm.model' -> F, 'enabled' -> F, 'defaults.mode' -> F."""
    out = {}
    for s in SECTIONS:
        for f in s["fields"]:
            out[(s["prefix"] + "." if s["prefix"] else "") + f.key] = f
    return out


def channel_field(key: str) -> F | None:
    return next((f for f in CHANNEL_FIELDS if f.key == key), None)


def persona_rules(lines) -> list[tuple[str, str]]:
    """Node persona rules, 'name part | how to open' per line -> [(name part lowercased, instruction)].
    Raises ValueError for a line without both halves."""
    out = []
    for line in lines or []:
        line = str(line).strip()
        if not line:
            continue
        match, sep, how = line.partition("|")
        if not sep or not match.strip() or not how.strip():
            raise ValueError(f"Node personas: each rule is 'name part | how to open' (got {line!r})")
        out.append((match.strip().lower(), how.strip()))
    return out


def hhmm(value: Any, label: str = "time") -> str:
    """'7:5', '07:05' or minutes after midnight (YAML 1.1 reads an unquoted 22:00 as 1320) -> 'HH:MM'."""
    if isinstance(value, bool):
        raise ValueError(f"{label}: use HH:MM (24-hour)")
    if isinstance(value, (int, float)):
        m = int(value)
    else:
        h, sep, mm = str(value).strip().partition(":")
        try:
            m = int(h) * 60 + int(mm or 0) if sep else -1
            ok = sep and 0 <= int(h) <= 23 and 0 <= int(mm) <= 59
        except ValueError:
            ok = False
        if not ok:
            raise ValueError(f"{label}: use HH:MM (24-hour), got {value!r}")
    if not 0 <= m < 1440:
        raise ValueError(f"{label}: use HH:MM (24-hour), got {value!r}")
    return f"{m // 60:02d}:{m % 60:02d}"


def coerce(f: F, value: Any) -> Any:
    """Convert a value from the UI (or YAML) to the field's type, checking bounds. Raises ValueError."""
    t = f.type
    if t == "bool":
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if t in ("int", "float"):
        if isinstance(value, str) and not value.strip():
            raise ValueError(f"{f.label}: a number is required")
        try:
            v = int(value) if t == "int" else float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{f.label}: not a number")
        if t == "int" and isinstance(value, float) and value != int(value):
            raise ValueError(f"{f.label}: must be a whole number")
        if f.min is not None and v < f.min:
            raise ValueError(f"{f.label}: must be at least {f.min:g}")
        if f.max is not None and v > f.max:
            raise ValueError(f"{f.label}: must be at most {f.max:g}")
        return v
    if t == "choice":
        if value not in f.choices:
            raise ValueError(f"{f.label}: must be one of {', '.join(f.choices)}")
        return value
    if t == "time":
        return hhmm(value, f.label)
    if t == "list":
        if isinstance(value, str):
            value = value.splitlines()
        return [str(x).strip() for x in value or [] if str(x).strip()]
    return "" if value is None else str(value).strip() if t in ("str", "model") else str(value)


def as_json() -> dict:
    return {"sections": [{**s, "fields": [asdict(f) for f in s["fields"]]} for s in SECTIONS],
            "channel_fields": [asdict(f) for f in CHANNEL_FIELDS]}
