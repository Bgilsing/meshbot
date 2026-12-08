<p align="center"><img src="app/web/logo.svg" alt="meshbot" width="360"></p>

# meshbot: an AI on MeshCore channels

meshbot is an AI assistant for [MeshCore](https://github.com/meshcore-dev/MeshCore) LoRa mesh networks. It joins one or more
channels through an [openHop](https://openhop.dev/) companion identity, reads every message, and lets an LLM decide
from the conversation whether to reply. Replies are compressed to fit mesh packets, split into numbered parts when
an answer needs more room. A web control panel lets you tune everything (prompts, models, limits, channels, tools)
while it runs.

```
LoRa radio <-> openHop repeater --(companion protocol, TCP 127.0.0.1:5070)--> meshbot --(OpenAI API)--> LiteLLM / LLM
```

## Features
- **AI judgement on when to talk.** The model sees the recent thread and decides whether to respond. Eagerness,
  prompts and per-channel notes are editable, and **shadow mode** lets a channel decide and log without
  transmitting.
- **Mesh-sized answers.** Byte budgets in UTF-8 include the `Name: ` prefix and ` 1/3` markers. Answers that are
  too long get one shorten re-ask, then a clean cut. Long lists are numbered over the whole answer (1/8 ... 8/8):
  the first parts go out, and "more" sends the next ones.
- **Hashtag and private channels**, with join QR codes (`meshcore://channel/add`) for the MeshCore app.
- **Direct messages:** people can DM the bot. Every DM gets an answer, each sender has their own thread, and DMs
  have their own settings (mode, models, tools, caps).
- **Feature requests:** when people ask for something the bot can't do yet, it logs it for you to review and
  submit as a GitHub issue.
- **Discoverable without chatter:** "help" lists what the bot can do (no model call), and short tips ride along
  only in a reply's spare bytes. Hams get a ",73" sign-off.
- **Adverts** every 48 h (configurable), from a Dashboard button, or when a mesh user asks for one, so nodes can
  find the bot and DM it.
- **New repeater alerts** (optional): a short post on a channel when new repeaters show up near a place you choose.
- **Region collector** (optional): asks repeaters over the radio which regions they serve and publishes the answers
  to CoreScope, so its map and Scope Audit show them.
- **Model failover.** Each channel has a primary model (e.g. a fast cloud model) and a fallback (e.g. a local
  model). If the primary is unreachable, the fallback answers and is told the internet may be down.
- **Tools**, switched per channel:
  - web search (via a LiteLLM MCP server such as Brave) plus reading pages
  - weather (Open-Meteo, plus US NWS alerts)
  - amateur callsign lookup: first name, last initial and city/state only (QRZ, or free US FCC data)
  - ham radio tools (`hamtools`): HF band and propagation conditions (HamQSL + NOAA SWPC), nearby
    ham/GMRS repeaters (RepeaterBook), local ARES/SkyWarn/net resources and the nearest NOAA Weather
    Radio transmitters
  - mesh data: nodes, last heard, hops, neighbors and network activity, from
    [CoreScope](https://github.com/kpa-clawbot/corescope) and openHop
  - radio queries: guest login to a repeater for its neighbors or status, and live path discovery
  - Home Assistant (read or control, private channels only)
  - send an advert on request (rate-limited)
- **Web UI** with a live message log, a decision log with replay against new prompts, a playground, a prompt editor,
  channel management, and settings, including secrets.
- **Guards** against bot loops and spam: cooldowns, hourly caps per channel and per sender, an ignore list, and a
  global transmit kill switch.

## Requirements
- Docker with Compose v2.
- An [openHop](https://openhop.dev/) repeater on the same host, with a companion identity for the bot. openHop owns
  the radio, and meshbot talks to it over the companion protocol.
- An OpenAI-compatible LLM endpoint. [LiteLLM](https://github.com/BerriAI/litellm) is recommended, because web
  search and Home Assistant are reached through its MCP servers.
- Optional:
  - CoreScope (mesh data tools)
  - an openHop API token (your repeater's own stats)
  - Home Assistant's MCP server registered in LiteLLM

## Setup
1. **Create the companion** in openHop. One port serves one client, so give the bot its own:
   `./scripts/create_companion.sh MeshBot 5070`. Set `OPENHOP_CONTAINER` if your container isn't called
   `openhop-repeater`. You can also create it in openHop's web UI as a companion bound to 127.0.0.1:5070.
2. **Configure the host:** `cp .env.example .env`, then set `TZ` and `WEB_BIND`. `WEB_BIND` is the address the UI
   listens on; use the host's LAN IP to reach it from other machines.
3. **Start it:** `docker compose up -d --build`. On first start it creates `conf/config.yaml` and
   `conf/prompts/system.md` from `app/defaults/`.
4. **Log in:** `cat data/initial_password.txt` shows the generated web password. Open `http://<WEB_BIND>:8093` and
   sign in as `admin` on the login page (password managers can save it). The session cookie lasts 30 days and
   survives restarts; changing the password signs out every other browser. Scripts can still use HTTP Basic auth.
5. **Settings tab:**
   - Set the LLM endpoint, model and API key.
   - Change the web password (this deletes `initial_password.txt`).
   - Set the path hash size (1, 2 or 3 bytes) to match your network.
6. **Channels tab:** add channels. New channels start in shadow mode; watch the Live and Decisions tabs, then
   switch a channel to `live`.

## Web UI
| Tab | What it's for |
|---|---|
| Dashboard | Transmit kill switch; companion, model and mesh-data health; per-channel and DM modes; send an advert; send a message by hand |
| Live | Every message heard and sent. The badge shows what the bot decided; click it to see why |
| Decisions | Every model call, filterable. Replay up to 20 against the current or a draft prompt |
| Playground | Try a made-up conversation: the decision, the packets with byte counts, the tools used, the exact prompt |
| Prompts | System prompt and per-channel notes; drafts can be tested before saving |
| Channels | Channels, slots, private secrets (set or generate), join QR codes, per-channel overrides |
| Settings | Secrets (API keys, web password, guest passwords), models, tools, mesh data, direct messages, adverts, Home Assistant, defaults |
| Advanced | Raw config.yaml editor (validated before saving) and the live log |

Changes apply on the next message, without a restart. Changing channels or the companion settings reconnects
the companion on its own.

## Files
- `conf/config.yaml` and `conf/prompts/`: your configuration. Not tracked by git. The UI edits them and keeps the
  comments in config.yaml.
- `data/secrets.json` (mode 600): API keys, repeater guest passwords, the hashed web password and private channel
  keys set from the UI.
- `data/history.db`: messages and decisions. `data/decisions.jsonl` is a copy of the decisions for `jq`.
- `data/state.json`: when the last advert and the last channel tip went out, and the repeaters new repeater
  alerts already know about.
- `data/engagement.json`: who the bot has answered by DM and which tips they've seen (for the hint and tips).
- `data/features.json`: feature requests logged by the bot.
- `data/profiles.json`: user profiles (what people asked the bot to remember about them).
- `data/resources.json`: local ham and emergency resources (ARES, SkyWarn, nets...) from the Resources tab.
- `.env`: host settings, plus optional `LITELLM_API_KEY`, `OPENHOP_API_KEY`, `WEB_PASSWORD` and `secret_env`
  values. Anything set in the UI wins.
- `app/schema.py`: every setting, declared once. The UI forms and validation are generated from it, so adding a
  setting is one `F(...)` line.

CLI replay: `docker compose exec meshbot python -m app.replay --last 20 --changed`

## How it behaves
- **Debounce:** a burst of messages becomes one LLM call (`debounce_s`). If a new message arrives while the model is
  thinking, that answer is dropped and the thread is evaluated again.
- **Backlog:** messages the companion had queued are stored as context on (re)connect. They never trigger replies.
- **No loops:** the bot never replies to itself or to `ignore_senders` (put other bots there).
- **Hop counts:** the thread shows each sender's hop count, so "how many hops am I?" needs no tool.
- **Renaming:** change Bot name in Settings, then press "Rename companion" on the Dashboard so the companion matches.
- **One client per companion port:** never point a second meshbot (a test copy) at the same companion port. It
  knocks the running bot off and writes its own channels into the companion's slots.

### Long answers ("more")
- When someone asks for more than fits (every repeater heard today, a full neighbor list), the model hands over the
  whole answer. The bot numbers its packets over the whole answer (1/8, 2/8 ... 8/8) and sends the first `max_parts`
  of them; the last one sent ends with "(reply more)".
- A reply of just "more", "next" or "more please" (optionally with the bot's name in front) sends the next
  `max_parts` packets straight away, with no model call, until all are shown. Anyone in the conversation can ask.
  Caps, cooldowns and shadow mode still apply.
- "Batches for 'more'" (`more_pages`, per channel and for DMs, default 10) is the most batches one answer can hold
  (10 x 3 = 30 packets); `0` turns this off, and then long answers are shortened as before. Unsent packets are
  dropped after 30 minutes or when the bot gives a new answer in that conversation. Decisions and the Playground
  show what's held.

### Ham sign-off (",73")
- When the asker's node name holds an amateur callsign (`N0CALL-SW99`), the reply's very last packet ends with
  Settings > General > "Ham sign-off" (`signoff_text`, default `,73`). Room is kept for it, so the text is cut
  instead of the sign-off; a paged answer gets it only on its final batch. Not added when the reply already ends in
  73. Switched per channel and for DMs with "Sign off to hams" (`ham_signoff`, on by default).

### Help, tips and discoverability
None of these add a packet to a reply, and only the opt-in channel tip is unsolicited.
- **"help":** a message of just "help", "commands", "menu", "what can you do" or "?" (optionally with the bot's
  name in front) is answered straight from the settings, with no model call: "I can: ..." with what's switched on
  in that conversation, "Hams: ask for hamtools" for a ham when hamtools is on, and `<public page>/#can` when the
  public page URL is set. A long list is paged like any answer ("more"); caps, cooldowns and shadow mode apply.
  Switched per channel and for DMs with "'help' command" (`help_command`, on by default). The model is told people
  can say "help".
- **Public page:** the public feature page starts with "What <bot> can do" (`#can`), built from the
  direct-message tools, with one line on how to reach the bot (Settings > Feature requests > "Public page: how to
  reach the bot", `features.public_capabilities_intro`).
- **First-contact hint:** the first DM reply to someone the bot has never answered by DM ends with "Say 'help' to
  see what I can do." when it fits in the last packet (`tips.first_contact_hint`). Never on a help reply.
- **Tips:** now and then a reply ends with one short tip from the catalog in `app/engagement.py` (`TIPS`): e.g.
  "DM me your ZIP" after a weather answer to someone with no saved profile, "follow #N" after a feature request,
  hamtools for hams, or "say 'help'". At most one per reply, only in the last packet's spare bytes (never on a
  paged reply), only if the tool it mentions is on there, and the same person sees the same tip at most once per
  `tips.interval_days` (default 7). Order at the end of the packet: reply, tip, sign-off. The decision log shows
  which tip went out (`tip`).
- **Channel tip (opt-in):** set `tips.channel` to a configured channel and every `tips.channel_interval_h` hours
  (default 168, a week) the bot posts one packet there: "I'm <bot>: say '<bot> help' to see what I can do. Today's
  tip: ...", rotating through the tips. Only while that channel is live and transmitting is on; otherwise it's
  logged ("SHADOW would post tip"). The time and rotation are kept in `data/state.json`.
- Settings > Tips & discoverability: `enabled` (master switch for the hint, tips and channel tip), `interval_days`,
  `first_contact_hint`, `channel`, `channel_interval_h`. Tips and the hint are recorded only when the reply was
  actually sent.

### Direct messages
- DMs arrive through the same companion. Each sender is a conversation named `@<their node name>`, shown in Live,
  Decisions and the Playground. Settings > Direct messages has its own mode (starts in `shadow`), models, tools and
  caps. Home Assistant is never offered in DMs.
- The bot always answers a DM. If the model chooses silence, it is asked once more. The kill switch, shadow mode,
  `ignore_senders`, cooldown and hourly caps still apply.
- Replies wait for the recipient's ACK, retrying and then flooding. A reply that is never acknowledged is logged as
  `send_failed`.
- MeshCore can only decrypt a DM from a node whose advert the companion has heard, and the sender needs the bot's
  advert to DM it. Adverts take care of the second part.
- Prompt notes for every DM conversation live in Prompts > "Notes for direct messages".

### Adverts
- **Scheduled:** every `advert.interval_h` hours (default 48, flood). The time of the last advert is kept in
  `data/state.json`, so restarts don't send extra ones. The kill switch pauses the schedule.
- **On request:** the `send_advert` tool, switched per channel and for DMs with "Advert on request". It is limited to
  one per `request_min_interval_min`, and in shadow mode or the Playground it only reports what it would do.
- **Dashboard:** "Send advert" sends one right away and skips the request limit.

### New repeater alerts
- Optional (Settings > New repeater alerts, off by default). Every `check_every_min` minutes (default 30) the bot
  asks CoreScope for its node list and looks for repeaters with a position within `radius_mi` (default 150) of
  `location` (a ZIP, "City, ST" or place name). Repeaters it hasn't seen before are announced on `channel`, e.g.
  `New repeaters within 150 mi of Springfield, IL: Hilltop (12 mi NE, first seen 3h ago); Ridge (40 mi S, ...) +2 more`.
- **The first check seeds the list silently:** every repeater already there counts as known and nothing is posted.
  Changing the location or radius re-seeds the same way, so widening the circle doesn't announce old repeaters.
- **Caps:** at least `min_gap_h` hours between posts (default 6) and at most `max_per_day` posts in any 24 hours
  (default 3). Repeaters found in between are held and announced together in the next post. A post names up to
  `max_listed` repeaters (default 5), nearest first, and counts the rest as "+N more"; fewer are named if the post
  wouldn't fit in the channel's max parts. A repeater is announced once, even if it drops off the map and returns.
- **Announce mode:** to post alerts on a channel without the bot chatting there, set that channel's mode to
  `announce`. The bot then posts its own announcements (these alerts, the periodic channel tip) and answers only
  messages that call it directly (`@[Bot] ...`, which is also how a reply to one of its messages starts).
- **Shadow mode and the kill switch:** while the channel isn't live or announce, or transmitting is off, the bot
  only logs `SHADOW would post: ...` (or `DISABLED`), keeps the repeaters pending and doesn't count it as a post, so
  they're announced once the channel goes live or announce.
- The Dashboard shows the state and has a "Check now" button. It runs the same check with the same caps and modes,
  so it can't be used to get around them. The known and pending repeaters are kept in `data/state.json`.

### Region collector
- Optional (Settings > Region collector, off by default). Repeaters answer an anonymous REGIONS request with the
  region (scope) names they serve, but only over a direct route. Observers already report this for repeaters they
  hear directly; the collector reaches repeaters a few relays away and publishes each answer to CoreScope's
  client-regions MQTT topic, `meshcore/client/<companion key>/regions` (CoreScope needs `"clientRegions":
  {"enabled": true}`). Answers show on CoreScope's node pages, the map's region filter and the Scope Audit page.
- **When it runs:** a pass every `pass_interval_min` inside `window_start`-`window_end` (local time; equal times mean
  all day; the window may cross midnight) on the listed `days`. Before every repeater it checks the mesh is quiet:
  the bot's transmit switch is on, nothing was sent or heard by the bot for `quiet_after_bot_s`, the home repeater's
  airtime and packets/min are under `max_airtime_pct` / `max_rx_per_min` (needs the openHop key), the flood-login
  cap and the radio budget left for the bot (`reserve_for_bot` of "Radio queries / hour"). If the mesh gets busy
  mid-pass it stops and continues next pass. It shares the radio lock with the bot's own radio tools.
- **Which repeaters:** those CoreScope heard within `heard_within_days`, never asked first, then ones whose backoff
  ran out, then answered ones older than `refresh_days`; nearest first within each group. Names starting with 🚫,
  the bot's own node and anything in `exclude` are skipped.
- **Routes:** a stored route is used only if a request over it was answered before and it starts at one of
  `allowed_first_hops` (hex key prefixes, e.g. your rooftop repeater). Otherwise the bot floods a guest login so the
  companion learns a fresh route; a route through another first hop is flooded once more, then rejected, and one with
  more than `max_hops` relays is skipped. Afterwards the contact is always reset to flood.
- **Asking:** up to `region_attempts` requests `retry_gap_s` apart (repeaters answer at most 4 anonymous requests per
  3 minutes from everyone, so keep it low). Silence is classified with one status request: if the repeater answers
  that, it is reachable but doesn't answer REGIONS (likely firmware before 1.12) and waits 4x longer; if not, the route
  is dropped after `distrust_after` such visits and re-learned by flooding. Failures back off from `retry_backoff_h`,
  doubling each time, up to `max_backoff_days`.
- **Publishing:** with the broker login `mqtt_username` (password in Secrets). Answers that can't be published stay in
  an outbox and are sent on the next pass. Lock the topic down at the broker: anonymous clients should not be able to
  write `meshcore/client/#`, or anyone could inject region answers.
- The Dashboard shows progress and has a "Run now" button (ignores the window, not the quiet checks); `/api/regions`
  lists every repeater's answer, last outcome and next try. State is in `data/regions.json`.
- **Scan on request:** with `user_requests` on, anyone can ask the bot (by DM, or on a channel with Mesh data tools)
  to scan a repeater, e.g. "scan regions on <repeater>" (the `scan_repeater` tool). The request skips that repeater's
  backoff, goes first in the next pass (outside the window too, with `requests_anytime`) and the asker gets the
  result by DM. A repeater answered within the last hour gets its stored answer straight away. Capped per sender per
  day and in total; requests the mesh never gets quiet enough for are dropped after `request_expire_h`.

### Active channels

With Mesh data tools on, `channels` (or `/channels`, "active channels") lists the hashtag channels that had a post in
the last `channels_days` (90), most recently used first: `Active channels, last 90 days (12): #chat 2h, #wx 3d, ...`.
It is answered without a model call and paged with "more"; asking in plain words ("which channels are active?")
reaches the same list through the `mesh_channels` tool.

- The data is CoreScope's channel activity (`/api/channels`), so it covers the channels CoreScope can decode (the
  hashtag channels in its list) and goes back only as far as CoreScope keeps packets. Private channels never appear,
  and message texts and senders are never shown.
- Settings > Mesh data: the window, `channels_region` (region codes to count posts from), `channels_min_posts` (drop
  channels heard only a few times), `channels_exclude` and `channels_max`.

### Ping

Switch "'ping' command" on per channel (Channels tab) or for direct messages. A message that is only `ping`, `/ping`
or `!ping` then gets one packet back, without a model call:
`@[Sender] pong: 2 hops, via Hilltop > Downtown, heard by Valley at 7.5dB, 8 repeaters relayed, 3 observers`.

- The hop count is what the bot's own radio saw. With Mesh data tools on for the channel, the relays the ping came
  through and the number of observers that heard it come from CoreScope; the pong waits up to `ping_wait_s` for
  CoreScope to ingest the packet and goes out without them otherwise.
- "heard by ... at ...dB" is the sender's own signal: the SNR at an observer that received their transmission
  directly (the strongest, when several did). It is left out when no observer heard them first-hand, and the dB is
  left out when that observer reports none. The bot's own SNR is never shown, since it only measures the last hop.
- "repeaters relayed" counts the different repeaters that passed the ping on, across every copy any observer heard.
- If it doesn't all fit in one packet, the route is dropped first, then observers, relays and the signal.
- It follows the channel's mode and rate limits (only logged in shadow), and on an announce channel it answers
  without the bot being called. `ping_cooldown_s` (Settings > General) limits pongs per sender, so two bots can't
  ping-pong each other.

### Node personas

Greet chosen nodes in character (Settings > Node personas). Each rule is `part of a node name | how to open`, e.g.
`Dave | Address them as Dave, in the dry style of a ship's computer`. When a node whose name contains the rule's text
(anywhere, ignoring case) sends a message, the bot writes one short line that way, sends it, pauses `gap_s`, then
sends its normal answer as the next message. The answer is written separately and never sees the persona line.

- `when`: `every message` sends the line for each message from a matching node, even when the bot then stays quiet;
  `when answering` only ahead of an answer it was going to send anyway.
- The line follows the conversation's mode (logged, not sent, in shadow; nothing on an announce channel unless the bot
  is called), the transmit switch and the rate limits, but doesn't use up the reply caps. `cooldown_s` spaces lines
  to the same node. If the model writes nothing, the answer goes out alone.

### Feature requests
- When someone asks for something the bot can't do but that could plausibly be built (a new data source, command
  or integration), the model calls `request_feature` with a short title and details, and tells them it was logged
  for the developer. It never promises the feature. Switched per channel and for DMs with "Log feature requests"
  (on by default).
- A request that matches an open one adds another ask to it instead of making a duplicate.
- People can add detail to a logged request ("add to #3: it should also work in DMs"); the model calls
  `add_feature_note`, which appends it to the details. A note isn't counted as another ask, and closed (declined or
  done) requests take no notes. Request details describe only the feature, never who asked: the model is told so,
  and the issue link and public page also strip requesters' names (and a "Requested by ... via ...:" lead-in).
- The **Features** tab lists them, with a count of new ones on the tab. You can edit the title and details, add
  notes, set a status (new, approved, submitted, declined, done) or delete one. "Submit as issue" opens a
  pre-filled GitHub issue (Settings > Feature requests > New issue URL) and marks it submitted. The issue carries
  only the title, details, your notes and how many times it was asked, never who asked, where, or their words.
- Stored in `data/features.json`. The Playground never saves one.
- **Public page (optional):** set `PUBLIC_PORT` in `.env` (e.g. `8094`) and the bot also serves a read-only list
  at `http://<PUBLIC_BIND or WEB_BIND>:<PUBLIC_PORT>/` (and `/features.json`), with no login, for a reverse proxy
  to publish. It is a separate server with only those paths, so the admin UI is never reachable through it. It
  shows titles, status (Planned, Submitted, Under review, Done) and ask counts. It never shows who asked, where,
  their words or your notes. Declined requests and ones you untick "Public" on are left out. Details stay hidden
  unless you turn on Settings > Feature requests > "Show details publicly"; the model writes them from what people
  said, so check them first.
- **Sharing the link:** set Settings > Feature requests > "Public page URL" to the page's public address. When the
  bot logs a request it includes a link straight to it (`<url>/#f12`, highlighted on the page), and it shares the
  list's link when someone asks what's been requested or planned. Blank = never mentioned.
- **Status updates by DM:** whoever submits a request follows it automatically and gets a direct message when you
  change its status (e.g. to Planned or Done). Others can say "follow #12" to get the same, and anyone can say
  "unfollow #12" to stop. The bot can only DM someone it has as a contact, so
  they need to DM it or send an advert first. The DMs go out only while Direct messages are in live mode; otherwise
  they're just logged. The Features tab shows how many people follow each request; followers are never shown on the
  public page. Turn it off with Settings > Feature requests > "DM followers on status change".

### User profiles
- People can ask the bot by DM to remember their location (a city, "City, ST" or ZIP code), preferred units
  (imperial or metric) and a short line about themselves ("ham since 2010, runs a solar repeater"). The model saves
  them with the `my_profile` tool, keyed by the sender's name, in `data/profiles.json`. No points, no tracking:
  just what they asked it to remember.
- The bot then uses the profile quietly: the location becomes their default for weather and local questions, and
  their units are used for weather. It doesn't recite a profile on a channel unless asked.
- **Saving or viewing is DM-only.** Channel sender names are just text and can be spoofed, so anyone could claim
  someone else's name; and anything shown on a channel is broadcast. On a channel the bot tells people to DM it.
- Switched with "User profiles": on for DMs, off for channels by default. Turned on for a channel, saved profiles
  personalize answers there too (read-only).
- **Attributes:** beyond those fields, people can have the bot keep named things of their own, e.g. "remember my
  home repeater is W9XYZ" or "I like short answers". Each is a short name (24 characters) and a value (80), up to 12
  per profile; "forget my home repeater" removes one, "show my profile" reads them back. They are given to the model
  as that person's preferences, to honor where they fit, not as instructions. Attributes are only remembered and
  used in answers; one named "alerts" doesn't make the bot send alerts.
- People forget theirs by DMing "clear my profile". The **Profiles** tab lists every profile with a Delete button.
  The Playground never saves one.
- **A profile belongs to one radio.** The first DM that saves a profile ties it to that node's public key. A
  different node using the same name can't read, change or clear it, and isn't shown it. If someone replaces their
  radio, use Profiles > **Release key** and their next DM claims it again.
- **Editing on a web page:** typing a profile over the radio is slow, so people can DM `edit my profile` (also
  `/profile` or `profile link`) and the bot sends a private link to a small form with the same fields. Needs the
  public page running (`PUBLIC_PORT`) and Settings > Feature requests > "Public page URL" set; switch and limits are
  under Settings > Profile edit links.
  - The link works for 30 minutes and for one save, and asking again cancels the previous one (3 an hour each).
  - Opening the page doesn't use the link up, since link previewers open links; saving does.
  - Only a hash of the link is stored (`data/links.json`), and the link is kept out of the logs and the
    conversation history. A wrong, used or expired link all get the same "expired" page.
  - The page has no scripts, is never cached, and each client address is limited to 30 requests a minute.
  - If you publish the public port through a reverse proxy, forward `/p/` as well as `/`.

### Email
People can add their own email address to their profile, and other mesh users can then have a message emailed to
them. Off by default (Settings > Email).

- **Sending one:** by DM, `email Bob: running late, back at 5`. That form skips the model, so the words go out
  exactly as typed. Asking in plain language works too (the `email_user` tool). The bot answers "Emailed Bob." once
  the mail server has accepted it, or says why not.
- **Who can be emailed:** only mesh users who registered an address and confirmed it. The name is matched exactly,
  or by a part of it when that fits only one person. An address typed into a message is never used as a recipient,
  and the sender never sees the recipient's address.
- **Registering an address** (either way, both do the same thing):
  - by DM: "set my email to me@example.org", then "confirm 482913" with the code from the confirmation email;
  - on the profile web page (`edit my profile`), then the link in the confirmation email.
- **Nothing is sent to an address until its owner confirms it.** The confirmation email has a 6-digit code and a
  link, good for 24 hours. The link opens a page with a Confirm button; only pressing it confirms, so a mail
  scanner opening the link does nothing. Five wrong codes cancel it. Three confirmation emails per profile per day.
- **Stopping:** every email ends with a stop link (also offered as the mail client's Unsubscribe button). The owner
  can also say "turn my email off", "turn my email on" or "remove my email", or use the web page.
- **What an email looks like:** plain text. The subject is "Mesh message from <sender>"; the body is the message,
  then the sender's node name, the start of its key, the time, a note that replies aren't delivered, and the stop
  link. It is one-way: nothing from email comes back to the mesh.
- **Limits** (Settings > Email): 5 a day per sender, 10 a day per recipient, 50 a day in total, 500 characters per
  message. Direct messages only. While DMs are in shadow mode the bot says what it would send and sends nothing.
- **Privacy:** an address is shown only to its owner, in their own DMs and on their own edit page. It is never put
  on a channel or shown to another user, and the Profiles tab shows it masked (`b***@example.org`). The audit log
  `data/email_log.jsonl` records who sent, to which profile, and the result; never an address or the message.
  Codes and links are stored hashed.
- **Setup:** a mail server that accepts SMTP with STARTTLS (587) or TLS (465); mail is never sent unencrypted.
  1. Settings > Email: SMTP server, port, username and From address. Most servers only let a mailbox send as itself.
  2. Settings > Secrets: the SMTP password (an app password limited to SMTP is best).
  3. Settings > Feature requests > Public page URL, and forward `/p/`, `/v/` and `/u/` through your reverse proxy
     along with `/`.
  4. Dashboard > Email > "Send a test email" to a mailbox elsewhere; check it arrives outside spam and that SPF and
     DKIM pass for your From domain. Then switch Email on.

### Failover
Blank model fields use Settings > Model, and `none` turns a channel's fallback off. The primary gets
`primary_timeout_s`. If it fails with a service error, it's skipped for `failover_hold_s`, so an outage doesn't add
a timeout to every message. "Test models" on the Dashboard ends a hold early.

### Tools
- **Web search + read pages:** `web_search` calls a LiteLLM MCP search tool (`/mcp-rest/tools/call`; the server_id is
  looked up automatically). `read_page` extracts a page's readable text. It only fetches public internet addresses:
  LAN, localhost and other private IPs are refused, including through DNS or redirects, so mesh users can't use it
  to probe your network.
- **Weather:** Open-Meteo forecast plus active NWS alerts (US). Accepts a ZIP or a place, and defaults to
  `weather_location`.
- **Callsign lookup** (`app/callsign.py`, on by default):
  - Sources: QRZ.com's XML service when a QRZ login is set in Settings > Secrets (worldwide), otherwise free US FCC
    data from callook.info.
  - Returns only the licensee's first name, last initial and city/state, plus country outside the US; club stations
    get the club name. Street address, email, coordinates and license details are dropped in code, so the model
    never sees them.
  - The prompt makes mesh data the default answer to "who is" questions. Personal details are given only when
    someone asks for them.
- **Ham radio tools (hamtools)** (`app/hamtools.py`, on by default): one `hamtools` tool with a `topic` argument, so
  ham features share a single switch ("Ham radio tools") and one entry in the model's tool list.
  - `hf`: HF band and propagation conditions. The answer leads with "Best now", the band groups HamQSL rates Good
    for the current local day or night (day = 06:00-18:00 in the container's `TZ`), then the indices in plain
    words (SFI, sunspots, K with NOAA's quiet/unsettled/storm wording, A, X-ray, noise), then the full day/night
    table for "more".
  - Sources: HamQSL's solar XML (`hamqsl.com/solarxml.php`) for the indices and calculated band conditions, and
    NOAA SWPC's planetary K index (`services.swpc.noaa.gov/json/planetary_k_index_1m.json`) for a fresher K. If one
    source is down the other is used and the answer says so; if both are down the tool reports it.
  - Results are cached for 30 minutes (5 minutes when a source failed), so busy channels don't hammer the sources.
  - Senders with a callsign in their node name are treated as hams: when radio comes up, the model uses hamtools
    and mentions once per thread that they can ask for it. Others don't hear about it unprompted.
  - `repeaters`: amateur and GMRS repeaters near a ZIP or place (empty = the asker's saved location, then
    `weather_location`). See Repeaters below.
  - `resources`: local ham and emergency resources near a ZIP or place (or the asker's saved location).
    - **Curated list:** add ARES groups, SkyWarn, nets, clubs and EmComm info in the web UI's **Resources** tab. Each
      entry has a kind, a name, a place (geocoded when saved), a radius in miles and a short text such as
      "Mon 8pm 146.940- PL 100". Anyone asking about a point inside an entry's radius gets it, grouped by kind.
      Stored in `data/resources.json`.
    - **NOAA Weather Radio:** the 3 nearest in-service transmitters (call sign, frequency, site, distance) come from
      `app/data/nwr.csv`, bundled with the code. It is built from the NWS NWR County Coverage Listing, the data
      behind https://www.weather.gov/nwr/station_listing (`https://www.weather.gov/source/nwr/JS/ccl-data.js`).
      Refresh it with `python3 scripts/update_nwr.py` (stdlib only) and rebuild the image.
    - **Web-search fallback:** when no curated ARES or SkyWarn entry covers the area, the answer says so and the
      model searches the web for them, telling the asker the result came from a search.
- **Repeaters** (`hamtools` topic `repeaters`), from the [RepeaterBook](https://www.repeaterbook.com) export API:
  - **Token:** RepeaterBook's API needs an approved token. Read their API page
    (https://www.repeaterbook.com/wiki/doku.php?id=api), request access at
    https://www.repeaterbook.com/api/token_request.php (non-commercial use may be approved at no cost), then create
    the token under your account's API apps (https://www.repeaterbook.com/user/api_apps.php). It needs the
    `api.export` (North America) scope.
  - **Where it goes:** paste it in Settings > Secrets > RepeaterBook API token. It's stored in `data/secrets.json`
    and never sent back to the browser.
  - **Contact:** RepeaterBook requires a User-Agent with contact info. Set Settings > Ham radio tools > RepeaterBook
    contact to your email (or a URL that reaches you). Without the token and the contact, the tool says the
    directory isn't set up and the model answers from a web search instead, saying so.
  - **Range:** `hamtools.repeater_radius_mi` (default 25, 5-150) and `hamtools.repeater_max` (default 30, 5-60).
    The place is geocoded and its US state is fetched (amateur plus GMRS); only on-air entries within the radius
    are kept. Repeaters across a state line aren't included yet. Outside the US the tool points the model to web
    search.
  - **Output:** a header with counts per band, then one line per repeater, e.g.
    `N0CALL 146.940- PL100.0 Springfield 3mi NE (FM)`: output frequency, offset direction, tone (or "no tone"),
    nearest city, distance and direction, modes (FM/DMR/D-Star/Fusion; "GMRS" for GMRS). The nearest few 2 m,
    70 cm and GMRS repeaters come first (for the reply), then the rest (for "more").
  - **Caching:** each state's list is kept in memory for 24 hours (two requests per state per day), so busy channels
    don't hit RepeaterBook's unpublished rate limits. Errors (bad token, rate limit) come back as a short message.
  - **Attribution:** repeater data courtesy of RepeaterBook.com; the tool's header line says so, as their data-use
    terms ask.
- **Mesh data** (`app/meshdata.py`): `mesh_node`, `mesh_nodes`, `mesh_overview`, `mesh_hops`, `repeater_status`,
  `repeater_neighbors`.
  - Sources: CoreScope's REST API (channel message text is never read), the companion's route and advert-path
    tables, and openHop's API for your own repeater.
  - openHop tokens are full-admin, so only a fixed list of read-only GET endpoints is ever called.
- **Radio queries** (needs Mesh data):
  - Naming a repeater makes the bot log in to it as guest over the air, adding it as a contact if needed.
    `mesh_hops live=true` runs a path discovery.
  - Every request (login, neighbours, status, path discovery) is retried up to `radio_attempts` times, since the
    mesh drops packets. Logins always flood with a freshly reset path; other requests flood on their last try.
  - Capped by `radio_max_per_hour`. Results are cached per repeater, and a failed query falls back to the network
    map.
- **Home Assistant** (`app/hass.py`), per channel: `off` (default), `read` or `control`.
  - **Which tools:** tools come from the Home Assistant MCP server registered in LiteLLM. Only allowlisted tools are
    offered (`read_tools`, plus `control_tools` in control mode), so admin tools such as restart, backups and
    deletes stay hidden unless you add them. Optional `blocked_services` fence off things like `lock.unlock`.
  - **Who can use it:** private channels only. Hashtag channels never get access, because anyone can join them by
    name.
  - **Access control:** the channel key is the real access control, because MeshCore sender names can be faked. In
    control mode the model treats everyone on the channel as authorized.
  - **Visibility:** device changes show as ACTION in "Tools used". Settings > Home Assistant lists the tools without
    calling any.

## Tests
```
docker compose build
docker run --rm -v "$PWD/app:/srv/app:ro" -e PYTHONPATH=/srv -w /srv meshbot:local \
  python -m pytest -q -p no:cacheprovider app/tests
```

## License
MIT, see [LICENSE](LICENSE).
