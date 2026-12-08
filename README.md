# VATSIM Watchlist Bot

This repository contains a Discord bot that monitors VATSIM data and provides useful alerts and utilities for controllers and pilots. It is designed to be configurable and easy to deploy.

One bot instance can serve many Discord servers. Each server picks its own
alert channel, keeps its own watchlists, and opts into whichever network-wide
feeds it wants — nothing is shared between servers.

## Features
- VATSIM data monitoring and notifications
- CID/callsign/type monitors with persistent JSON-backed state, scoped per server
- Position embeds with a live map trail coloured by altitude
- Real-world ATIS change alerts, FAA advisories, controller workload alerts
- Code-of-Conduct keyword and name-convention monitoring
- Moderation / CoC tools (optional)

## Adding the bot to a server

Invite it, then tell it where to talk:

1. **`/setchannel #your-channel`** — the channel alerts post to. Nothing posts
   until this is set. Requires the **Manage Server** permission.
2. **`/feeds`** — subscribe to network-wide feeds. All of them are **off by
   default**, so a fresh invite never floods a server.
3. **`!cidmon add <CID>`**, **`!csmon add <CALLSIGN>`**, **`!typemon add <TYPE>`** —
   build the server's watchlist. Watchlists need no subscription: a server with
   an empty watchlist is silent, and one with entries gets alerts for exactly
   those entries.

`/config` shows the current channel and feed settings. `!invite` generates an
invite link for the running bot with the right permissions preselected.

### Watchlists vs. global feeds

Two different things share the word "monitor":

| | Scope | Opt-in |
|---|---|---|
| **Watchlists** (`!cidmon`, `!csmon`, `!typemon`) | Only the CIDs / callsigns / types that server added | None needed — empty list means silent |
| **Global feeds** (`faa`, `newcid`, `atis`, `workload`, `coc`) | Network-wide, identical for every server | `/feeds`, default off |

Per-server settings live in `data/guild_config.json`; watchlists live in the
other `data/*.json` files keyed by guild id.

## Requirements
- Python 3.9+
- `pip` to install dependencies

## Installation
1. Clone the repository:

```powershell
git clone https://github.com/youruser/vatsim-watchlist-bot.git
cd vatsim-watchlist-bot
```

2. Create and activate a virtual environment, then install requirements:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

3. Configure environment variables. Create a `.env` file in the repo root or set these in your environment. Minimal recommended variables:

- `DISCORD_TOKEN` (required) - your bot token
- `ADMIN_ID` (optional) - numeric Discord user id allowed to run admin-only commands
- `CHANNEL_ID` (optional) - channel id used for forwarded DMs
- `VATUSA_TOKEN`, `MAPBOX_TOKEN`, `OPENCAGE_KEY`, etc. (optional) - API keys for features

Example `.env`:

```
DISCORD_TOKEN=bot_token_here
ADMIN_ID=123456789012345678
CHANNEL_ID=987654321098765432
```

## Running
Run the bot with:

```powershell
python bot.py
```

The bot will load the included `extensions/` modules by default. To change which extensions are loaded, edit `bot.py`.

## Creating a Discord Bot (quick start)
1. Go to the Discord Developer Portal: https://discord.com/developers/applications and create a new Application.
2. In the application page open the **Bot** tab and click **Add Bot**. Under the **Token** section click **Reset Token** (or **Copy**) and save the token — this becomes your `DISCORD_TOKEN`.
3. Under **OAuth2 → URL Generator** select **both** the `bot` and
   `applications.commands` scopes — the second one is required for
   `/setchannel`, `/config` and `/feeds` to appear. In **Bot Permissions**
   choose the permissions below, then copy the generated invite URL.

If the bot is already running, `!invite` produces the same URL for you.

## Optional API keys

The bot runs without any of these; each one just enables a feature. Nothing
errors or retries when a key is absent.

| Key | Enables | Without it |
|---|---|---|
| `DISCORD_TOKEN` | **required** | won't start |
| `MAPBOX_TOKEN` | position map images on monitor embeds | embeds render with full position telemetry, no map picture |
| `OPENCAGE_KEY` | a place name under the coordinates | the line is omitted |
| `OPENCAGE_DAILY_CAP` | ceiling on geocode requests per UTC day (default 2000) | — |
| `VATUSA_TOKEN` | authenticated VATUSA fields (rosters, staff) | public VATUSA data only |
| `ADMIN_ID` | owner-only commands (`!update`, `!restart`, `!installext`, …) | those commands are locked for everyone (fails closed) |

**A note on cost if you host this for other people.** Maps and geocoding are
billed per request against *your* account, and the request rate scales with
(servers x watched entries currently online) — one call each per embed, on a
5-minute refresh for pilots and 10 for controllers. Geocoding is cached
(controllers never move, so they cost one lookup no matter how long they sit),
but map images are not cacheable. If you're running a shared instance, either
leave `MAPBOX_TOKEN` unset or put a billing alert on it.

Geocoding has a hard daily ceiling (`OPENCAGE_DAILY_CAP`, default 2000, just
under OpenCage's 2,500/day free tier). Once it trips, embeds drop the location
line until UTC midnight rather than spending past the free tier. Caching does
most of the work below that: a controller costs one lookup no matter how long
they stay online, and cruising aircraft are reported region-only against a
coarse cell, which lands around 58% cache hits. Aircraft below 18,000 ft get
city-level detail and effectively no caching — that's where the resolution is
worth paying for.

## Permissions & Intents

Required permissions:

| Permission | Why |
|---|---|
| View Channels | See the alert channel |
| Send Messages | Post alerts |
| Embed Links | Every alert is an embed |
| Attach Files | Position maps are uploaded as images |
| Read Message History | Edit an existing alert in place instead of reposting |

`/setchannel` verifies Send Messages and Embed Links before accepting a
channel, and warns if Attach Files is missing (maps silently won't render).

### Privileged intents

The bot requests exactly one privileged intent: **Message Content**, needed
for the `!` prefix commands. Enable it under **Bot → Privileged Gateway
Intents** in the Developer Portal. It does *not* need Server Members or
Presence.

Discord requires bots in **100+ servers** to be verified before privileged
intents keep working. Below that threshold no verification is needed. If you
ever cross it and would rather not verify, the prefix commands would have to
move to slash commands and `intents.message_content` can then be dropped.

- How to get your numeric Discord user id (for `ADMIN_ID`): enable Developer Mode in Discord (Appearance → Advanced → Developer Mode), then right-click your username in a server or the members list and choose **Copy ID**.

## Hosting & Running
Basic local run (Linux/macOS):

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
# set environment variables (or create a .env file)
python bot.py
```

Basic local run (Windows PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python bot.py
```

Systemd (example): copy `systemd/vatsim-watchlist-bot.service.example` to `/etc/systemd/system/vatsim-watchlist-bot.service`, edit `User`, `WorkingDirectory`, and `ExecStart` to point at your install path and python interpreter (virtualenv), then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable vatsim-watchlist-bot.service
sudo systemctl start vatsim-watchlist-bot.service
sudo journalctl -u vatsim-watchlist-bot.service -f
```

Logging & troubleshooting:
- Check `systemctl status vatsim-watchlist-bot.service` and `journalctl -u vatsim-watchlist-bot.service` for runtime errors.
- Ensure `DISCORD_TOKEN` is correct and that required API keys (Mapbox, VATUSA, etc.) are set if you use related features.

Advanced: you can run the bot inside a Docker container or supervise it with process managers (supervisord, pm2). The simplest approach is systemd for Linux hosts.

## Customization
- Owner-only commands (`!update`, `!restart`, `!shutdown`, `!loadext`) check
  `ADMIN_ID`, the bot owner's Discord user id. These are global, not per-server.
- Per-server settings (`/setchannel`, `/feeds`) require the **Manage Server**
  permission in that server — server admins configure their own server without
  needing to be the bot owner.
- `CHANNEL_ID` is legacy and optional. It exists so an install that predates
  multi-guild support keeps working: on first start, if it is set and no server
  has been configured yet, the owning server adopts it and existing watchlist
  files are migrated into it. Leave it unset on a fresh deployment.

## Admin / Auto-update
- The bot includes an admin extension (`extensions.admin_install`) that can install single-file extensions remotely and admin commands for `update`, `restart`, `shutdown`, `loadext`, and `unloadext`.
- To enable admin commands, set `ADMIN_ID` to your Discord user id in the `.env` file. Admin commands will refuse to run if `ADMIN_ID` is unset or `0`.

Usage examples (on Discord):

- Update from GitHub and optionally install requirements: `!update`
- Restart the bot after an update: `!restart`
- Load an extension at runtime: `!loadext extensions.my_extension`
- Install a single-file extension from raw GitHub (admin-only): `!installext https://raw.githubusercontent.com/user/repo/main/extensions/myext.py`

## Disabling Optional Features
- Some extensions expect API keys (Mapbox, VATUSA). If you don't set those environment variables, the corresponding commands will be disabled or return an error message.

## Troubleshooting
- If the bot refuses to start, check `DISCORD_TOKEN` and that the Python version is compatible (3.9+).
- To run in a systemd service, see `docs/deploy_rpi.md` for an example systemd unit and post-merge hook.

## Commands
The full reference, with who can run each command, which replies are private
under `/`, and the slash form of each, is in
[`docs/commands.md`](docs/commands.md). In short:

- **Setup** (Manage Server): `/setchannel`, `/feeds`, `/config`, `/invite`.
- **Watchlists** (list: anyone; add/remove: Manage Server): `!cidmon`,
  `!csmon`, `!csmute`, `!typemon`, `!atismon`.
- **Lookups** (anyone): `!cid`, `!usa`, `!lname`, `!status`, `!stats`,
  `!callsign`, `!com`, `!sup`, `!vatis`, `!atis`, `!metar`, `!faclist`,
  `!facinfo`, `!facroster`, `!faares`, `!wl`, `!sys`.
- **Feeds and switches** (status: anyone; change: Manage Server): `!faaadv`,
  `!newcid`, `!wlmon`, `!wlstats`, `!cocmonitor`, `!a4mon`, `!a1mon`,
  `!a9mon`, `!fakename`, `!faaresmon`. Every on/off switch takes
  `on | off | status`; the older `mute`/`unmute`/`enable`/`disable` words still
  work with `!`.
- **Owner** (`ADMIN_ID`): `!update`, `!restart`, `!shutdown`, `!loadext`,
  `!unloadext`, `!installext`, `!resetcid`, `!synccommands`.

Global feeds (FAA auto-posting, new CID, ATIS, workload, CoC) default to **off**
in every server; turn them on with `/feeds` once an alert channel is set. Their
state is saved to disk and survives restarts.

## Contributing
If you add new extensions, place them in `extensions/` and add them to the `extensions` list in `bot.py` if you want them loaded by default.

A few shared helpers keep extensions consistent:

- **HTTP**: use `utils.get_session()` (one process-wide `aiohttp` session,
  20 s default timeout) instead of opening a `ClientSession` per request, and
  never close it yourself. `bot.close()` calls `utils.close_session()`; a
  deployment that runs its own `Bot` must do the same in its `close()`.
- **Logging**: `log = logging.getLogger(__name__)`, no `print()`. `bot.py`
  calls `discord.utils.setup_logging()`; a deployment with its own entry
  point should configure logging too, or INFO messages are dropped.
- **Background loops**: call `utils.keep_alive(self.my_loop, "name")` before
  starting a `tasks.loop`, so an unexpected exception is logged and the loop
  restarts instead of stopping silently.
- **Lists**: `utils.paginate_lines()` + `utils.send_paginated()` for anything
  that can run past one embed.
- **Switches**: `utils.parse_toggle()` and `utils.TOGGLE_CHOICES` for on/off/status.

## License
This repository is provided as-is. See `LICENSE` for licensing information.
