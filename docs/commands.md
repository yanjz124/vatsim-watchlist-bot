# Commands Reference

Every command below works with the `!` prefix. Most are also slash commands
(hybrid); the **Slash** column says how each one appears under `/`. Watchlists
and settings are per server: `!cidmon add` in one server has no effect in
another.

## Conventions

**Who can run it** (the *Who* column):

| Value | Meaning |
|---|---|
| Anyone | Every member who can see the bot. |
| Manage Server | Needs the **Manage Server** permission *in the server the command is run in*. Server admins configure their own server; they do not need to be the bot owner. |
| Anyone / Manage Server | The read-only part (list, status, no arguments) is open to everyone; the part that changes something needs Manage Server. |
| Owner | Only the bot owner (`ADMIN_ID`). Global: these control the host process or affect every server at once. With `ADMIN_ID` unset nobody can run them. |

A refused check gets a short private reply ("You need the Manage Server
permission to do that.", "That command only works in a server.", ...) instead
of silence. A missing argument answers with the usage, e.g.
``Missing `cid`. Usage: `!stats <cid>` ``. On the standalone core bot a
mistyped command gets "Did you mean `!callsign`?" when one is close; anything
else that starts with `!` is ignored.

**Server only** means the command does not work in DMs.

**Private replies.** Commands marked *private* reply ephemerally (only you see
it) when run as a slash command: confirmations, status views, settings and
owner tools. Lookups, lists and reports post in the channel. Under `!` every
reply is a normal channel message.

**Long lists** (watchlists, rosters, `atis stations`, `wlstats`, `wl`, ...) come
as one message with **Previous / Next** buttons. Only the person who ran the
command can press them, and they disappear after three minutes. A list that
fits on one page has no buttons.

**On/off switches** all take `on`, `off` or `status`. Slash offers exactly
those three as choices; the prefix side still accepts the older words
(`mute`/`unmute`, `enable`/`disable`, `true`/`false`, `STOP`, ...).

## Server setup (`extensions/guild_setup.py`)

| Command | Slash | Who | Notes |
|---|---|---|---|
| `!setchannel [#channel]` | `/setchannel [channel]` | Manage Server | Server only, private. Where this server's alerts post (defaults to the current channel). Nothing posts until it is set. Checks the bot can send messages and embed links there. |
| `!config` | `/config` | Anyone | Server only, private. Shows the alert channel and which global feeds are on. |
| `!feeds [<feed> on\|off\|status]` | `/feeds [feed] [enabled]` | Anyone / Manage Server | Server only, private. Subscribe this server to a network-wide feed: `faa`, `newcid`, `atis`, `workload`, `coc`. All default to **off**; turning one on needs an alert channel. No arguments (or `status`) shows the `/config` panel. |
| `!invite` | `/invite` | Anyone | Private. Invite link with the permissions the bot needs. |
| `!synccommands` | — | Owner | Private. Force a slash command sync. Normally automatic: the bot syncs on startup only when the command set changed. |

## Core / admin (`extensions/core.py`, `extensions/admin_install.py`)

| Command | Slash | Who | Notes |
|---|---|---|---|
| `!dm @User <message>` | `/dm user message` | Anyone (in a server) / Owner (from a DM) | Sends the user a DM with your message. In a server only members of that server can be targeted. `/dm` replies are always private, so nothing shows in the channel. |
| `!update` | — | Owner | Private. `git pull`, then install requirements if `requirements.txt` changed. |
| `!restart` | — | Owner | Private. Pull, install requirements, then exit non-zero so systemd restarts the bot. |
| `!restartlinux` | — | Owner | Private. Same as `!restart`, with a recent-commits summary. |
| `!shutdown` | — | Owner | Private. Clean exit; the service stays down. |
| `!loadext <module>` / `!unloadext <module>` | — | Owner | Private. Load or unload an extension at runtime, e.g. `extensions.myext`. |
| `!installext <url>` | — | Owner | Private. Download a single `.py` extension (raw.githubusercontent.com only) into `extensions/` and load it, rolling back on failure. |

Non-command DMs to the bot are forwarded to the legacy `CHANNEL_ID` channel,
from members of that channel's server only.

## VATSIM lookups (`extensions/vatsim.py`)

All public, all usable in DMs.

| Command | Slash | Notes |
|---|---|---|
| `!who <CID\|callsign\|lastname>` | `/who` | One command for any lookup. All digits: the member profile (as `!cid`). An online callsign (any case): the live card (as `!callsign`). Anything else: VATUSA last-name search (4+ letters, paged as `!lname`), with "Did you mean" callsign suggestions when nothing matches. Slash suggests online callsigns as you type. |
| `!cid <CID>` | `/cid` | One-embed member profile: name, ratings, region/division, registered, last rating change, online now (and as what), total hours. Buttons swap the embed in place: **Stats**, **VATUSA** (only for VATUSA members; everything `!usa` shows), **Live** (only while connected). Links to VATSIM Stats and VATSIM Radar. Buttons work for the person who ran it, for 3 minutes. |
| `!usa <CID>` | `/usa` | VATUSA profile: rating, facility, roles, visits, promotions. |
| `!lname <lastname> [page]` | `/lname` | VATUSA last-name search (at least 4 letters), 25 per page with Previous/Next; `page` picks the page to open on. |
| `!vatis <airport>` | `/vatis` | VATSIM (network) ATIS for an airport. `IAD` and `KIAD` both work (3-letter codes get a `K`); only that airport's `_ATIS`, `_D_ATIS` and `_A_ATIS` match. |
| `!sup` | `/sup` | Online supervisors. |
| `!status <CID\|callsign>` | `/status` | Whether a CID (or callsign) is connected, with the live card and map. |
| `!stats <CID>` | `/stats` | Total hours in the title, ATC and pilot hours, then controller hours per rating (one decimal; ratings with no hours are left out). |
| `!callsign <CALLSIGN>` | `/callsign` | Live card for a connected callsign (pilot, ATC, observer, supervisor or ATIS). Not connected: "Did you mean" with up to 5 close online callsigns. Slash suggests online callsigns as you type. |
| `!com <CALLSIGN>` | `/com` | Frequencies a callsign is transmitting on (AFV). |
| `!faclist` | `/faclist` | Every VATUSA facility with its senior staff, one compact row each, paged. |
| `!facinfo <FACILITY>` | `/facinfo` | One facility's details and staff roles, e.g. `ZDC`. |
| `!facroster <FACILITY> [home\|visit\|both]` | `/facroster` | Facility roster, one row per controller (`**Name** · S3 · CID · last active`), paged. Slash offers `home`/`visit`/`both` as choices. |
| `!metar <airport> [airport ...]` | `/metar` | METAR with a VFR/MVFR/IFR/LIFR color. Up to 10 stations at once (`!metar JFK LGA EWR`); 3-letter codes get a `K`. |

**Live cards** (`!callsign`, `!status`, `!who` on a callsign, the Live page of
a profile) say what the person is connected as: ✈️ Pilot, 📡 ATC,
👀 Observer, 🛡️ Supervisor or 📻 ATIS. The datafeed lists observers with the
controllers; they are shown as Observer, without a frequency. Pilots get one
line such as `KIAD → KLAX (alt KONT) · B738 · FL350 · 450 kt · IFR`, then
squawk (`4521 (assigned 4521)`), departure time (`1430Z`) and enroute/fuel
time (`2h15m`); route and remarks follow as fields. Controllers get frequency,
facility, range and how long they have been online, with the controller info /
ATIS text below. Long routes, remarks and ATIS text are cut with "…" to fit
Discord's limits. Monitor alerts use the same card, stamped with the time of
the last change.

Buttons under a live card: **🔄 Refresh** (the person who ran it) re-reads the
datafeed and updates the card in place; **Watch CID** / **Watch callsign**
add it to this server's `!cidmon` / `!csmon` watchlist (Manage Server, server
only; same lists as those commands); **📋 Flight plan** (pilots; anyone can press it)
replies privately with the filed plan written as an ICAO flight plan, plus
cruise, times and squawk, and a **📝 File on VATSIM** link that opens
myVATSIM's flight plan form prefilled with the same plan, and a **📄 SimBrief**
link that opens SimBrief's dispatch page with the airline and flight number,
type, airports, alternate, route, cruise level, departure time and time
enroute filled in (item 18 is trimmed to PBN/REG/OPR/RMK when the full plan
makes the VATSIM link too long for a button; for the longest routes a link
goes in the reply instead); links to VATSIM
Radar and VATSIM Stats. The buttons go away after 5 minutes.

## Real-world ATIS (`extensions/atis.py`)

| Command | Slash | Who | Notes |
|---|---|---|---|
| `!atis <airport>` | `/atis` | Anyone | Real-world D-ATIS (arrival/departure). `JFK` and `KJFK` both work. |
| `!atis stations` | `/atis icao:stations` | Anyone | Every airport with D-ATIS, paged. |
| `!atismon list` | `/atismon list` | Anyone | Server only. Airports this server watches. |
| `!atismon add <airport>` / `!atismon remove <airport>` | `/atismon add\|remove` | Manage Server | Server only, private. Posts ATIS changes for these airports; needs the `atis` feed. 3-letter codes are stored K-prefixed (`JFK` -> `KJFK`). |

## Watchlists (`cid_monitor.py`, `callsign_monitor.py`, `type_monitor.py`)

Each server keeps its own lists; they need no feed subscription, only an
alert channel. All are server only.

| Command | Slash | Who | Notes |
|---|---|---|---|
| `!cidmon list` | `/cidmon list` | Anyone | Watched CIDs, paged. |
| `!cidmon add <CID> [name], <CID> [name], ...` | `/cidmon add` | Manage Server | Private. Names default to the VATUSA name, then the CID. One combined reply, listing anything that was not a valid CID. |
| `!cidmon remove <CID>` | `/cidmon remove` | Manage Server | Private. Says so if the CID was not on the list. |
| `!csmon list` | `/csmon list` | Anyone | Watched callsign rules, paged. |
| `!csmon add <RULE> [name]` | `/csmon add` | Manage Server | Private. `*` wildcards, e.g. `CXK*`, `ATL_*`. |
| `!csmon remove <RULE>` | `/csmon remove` | Manage Server | Private. Says so if the rule was not on the list. |
| `!csmute` | `/csmute` | Anyone | Private. Active callsign mutes. |
| `!csmute <PATTERN> [hours]` | `/csmute callsign hours` | Manage Server | Private. Suppress alerts for matching callsigns without removing the rule. `hours` is 0–720, default 24; `0` = permanent. Expired mutes are pruned automatically. |
| `!csmute -<PATTERN>` | `/csmute callsign:-PATTERN` | Manage Server | Private. Unmute (leading `-`). |
| `!typemon list` | `/typemon list` | Anyone | Watched aircraft types, paged. |
| `!typemon add <PATTERN> [name]` | `/typemon add` | Manage Server | Private. E.g. `B738`, `A320*`. Pilots only. |
| `!typemon remove <PATTERN>` | `/typemon remove` | Manage Server | Private. Says so if the type was not on the list. |

## Code of Conduct (`extensions/coc_monitor.py`)

All server only.

| Command | Slash | Who | Notes |
|---|---|---|---|
| `!cocmonitor [on\|off\|status]` | `/cocmonitor [state]` | Anyone / Manage Server | Private. This server's CoC real-time monitoring switch (on top of the `coc` feed). Survives restarts. |
| `!cocreset` | `/cocreset` | Manage Server | Private. Clear this server's CoC alert cache so current violations alert again. |
| `!a4check` | `/a4check` | Anyone | Suspected A4 name violations right now. |
| `!a4mon [on\|off\|status]` | `/a4mon [action]` | Anyone / Manage Server | Private. A4 violation alerts (`off` = muted, the default). |
| `!fakename [add\|remove\|list] [pattern]` | `/fakename` | Anyone / Manage Server | Private. Fake-name patterns for A4 checks; `list` is paged. |
| `!a1mon [add\|remove\|list] [keyword]` | `/a1mon` | Anyone / Manage Server | Private. A1 keywords (ATIS text, remarks, routes); `list` is paged. |
| `!a9mon [add\|remove\|list] [keyword]` | `/a9mon` | Anyone / Manage Server | Private. A9 keywords; `list` is paged. |

## FAA (`extensions/faa_adv_monitor.py`, `extensions/faa_restrictions.py`)

| Command | Slash | Who | Notes |
|---|---|---|---|
| `!faaadv [new]` | `/faaadv show [mode]` | Anyone | Works in DMs. Posts the current Operations Plan advisory. `new` posts it only if it changed since it was last marked seen. |
| `!faaadv on` / `!faaadv off` | `/faaadv on\|off` | Manage Server | Server only, private. This server's FAA auto-posting; same switch as `/feeds feed:faa`, including its "set a channel first" check. `mute`/`unmute`/`enable`/`disable` still work as aliases. |
| `!faaadv status` | `/faaadv status` | Anyone | Server only, private. |
| `!faares [REQUESTING] [PROVIDING]` | `/faares` | Anyone | Compact FAA restriction entries (defaults ALL/ALL). |
| `!faaresmon [REQUESTING] [PROVIDING]` | `/faaresmon` | Manage Server (in a server) / Anyone (in a DM) | Private. Start a per-minute restrictions monitor in this channel. |
| `!faaresmon STOP` | `/faaresmon requesting:STOP` | same | Stop it (`OFF`, `END`, `CANCEL` also work). Slash suggests `STOP` and `ALL` as you type. |

## New CID tracker (`extensions/newcid_monitor.py`)

| Command | Slash | Who | Notes |
|---|---|---|---|
| `!newcid` | `/newcid show` | Anyone | Server only. The highest CID seen, its registration date, and whether alerts are on here. |
| `!newcid on` / `!newcid off` | `/newcid on\|off` | Manage Server | Server only, private. Same switch as `/feeds feed:newcid`. `mute`/`unmute`/`enable`/`disable` still work as aliases. |
| `!newcid status` | `/newcid status` | Anyone | Server only, private. |
| `!resetcid` | — | Owner | Private. Reset the shared tracker (every subscribed server then gets a "first record" alert). |

## Workload (`extensions/workload.py`)

| Command | Slash | Who | Notes |
|---|---|---|---|
| `!wl [all\|<prefix>]` (alias `!workload`) | `/wl` | Anyone | Works in DMs. Pilots per vNAS controller; default shows positions near the threshold, `all` everything, a prefix such as `ATL` filters. Paged. |
| `!wlmon [on\|off\|status\|<number>]` | `/wlmon` | Anyone / Manage Server | Server only, private. Workload alerts on/off, or set the pilot-count threshold. Also needs the `workload` feed. Slash suggests `on`/`off`/`status`; a number still works. |
| `!wlstats [all\|cs [prefix]\|<prefix>]` | `/wlstats show` | Anyone | Server only. Which controllers tripped the alert: hits, peak, last count. `cs` groups by callsign across CIDs. Paged. |
| `!wlstats clear` | `/wlstats clear` | Manage Server | Server only, private. Wipe this server's stats. |

## System (`extensions/system_stats.py`)

| Command | Slash | Who | Notes |
|---|---|---|---|
| `!sys` (aliases `!piusage`, `!sysstats`, `!sysinfo`) | `/sys` | Anyone | CPU, memory, disk, network, uptime and top processes (needs `psutil`). |
