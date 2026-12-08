# extensions/vatsim.py

import logging
import urllib.parse

import aiohttp
import discord
import asyncio
import re
from typing import Optional
from discord import app_commands
from discord.ext import commands
from discord.utils import utcnow
from utils import (
    fetch_vatsim_data, build_status_embed, format_time, get_frequencies_for_callsign,
    get_session, paginate_lines, send_paginated, working, choices,
    add_cid_to_monitor, get_cid_to_monitor, add_callsign_monitor, load_callsign_monitor,
)
from utils.connection_kind import connection_kind, PILOT
from utils.flight_plan import register_flight_plan_button
from utils.embed_limits import truncate, clamp_embed
from utils.lookup import (
    find_by_callsign, find_by_cid, online_callsigns, did_you_mean_text,
    autocomplete_callsigns, detect_who_query, WHO_CID, WHO_CALLSIGN,
    normalize_airport, split_stations, match_atis, build_stats_embed,
)
from utils.lookup_views import LiveStatusView, ProfileView
from utils.member_embeds import build_profile_embed, build_usa_embeds, build_vatusa_page
from utils.vatsim_api import vatsim_apis
from config import atc_rating, pilot_rating, VATUSA_API_KEY

log = logging.getLogger(__name__)

vatsim_url = 'https://data.vatsim.net/v3/vatsim-data.json'

LNAME_USERS_PER_PAGE = 25
MAX_METAR_STATIONS = 10


def lname_pages(lastname, users, per_page=LNAME_USERS_PER_PAGE):
    """One embed per `per_page` users, a field per user (the !lname layout)."""
    total_pages = max(1, (len(users) + per_page - 1) // per_page)
    pages = []
    for n in range(total_pages):
        embed = discord.Embed(
            title=f"Users with last name: {lastname} (Page {n + 1}/{total_pages})",
            color=discord.Color.green()
        )
        for user in users[n * per_page:(n + 1) * per_page]:
            full_name = f"{user['fname']} {user['lname']}"
            embed.add_field(name=full_name, value=f"CID: {user['cid']}", inline=False)
        pages.append(embed)
    return pages


async def fetch_user_name(cid, session=None):
    """'First Last' from VATUSA, or 'N/A'. `session` is ignored (kept for
    callers that still pass one); the shared session is used."""
    if cid in ('N/A', 0, None):
        return 'N/A'

    try:
        url = f"https://api.vatusa.net/v2/user/{cid}"
        timeout = aiohttp.ClientTimeout(total=20)
        async with get_session().get(url, timeout=timeout) as response:
            if response.status == 200:
                data = await response.json()
                user_data = data.get('data', {})
                return f"{user_data.get('fname', '')} {user_data.get('lname', '')}".strip()
    except Exception:
        pass

    return "N/A"


def determine_flight_category(metar: str) -> str:
    # Check for CAVOK
    if "CAVOK" in metar:
        return "VFR"

    # Visibility (defaults to high in case it's not found)
    visibility = 999  # Statute miles or meters depending on format

    sm_match = re.search(r"(\d{1,2})SM", metar)
    m_match = re.search(r"\b(\d{4})\b", metar)  # ICAO meters
    if sm_match:
        visibility = int(sm_match.group(1))
    elif m_match:
        visibility = int(m_match.group(1)) / 1609.34  # meters to miles

    # Ceiling
    ceiling_match = re.findall(r"(FEW|SCT|BKN|OVC)(\d{3})", metar)
    ceiling_ft = 99999
    for layer in ceiling_match:
        cover, height_hundreds = layer
        if cover in ("BKN", "OVC"):
            ceiling_ft = min(ceiling_ft, int(height_hundreds) * 100)

    # Category logic
    if ceiling_ft >= 3000 and visibility >= 5:
        return "VFR"
    elif ceiling_ft >= 1000 and visibility >= 3:
        return "MVFR"
    elif ceiling_ft >= 500 and visibility >= 1:
        return "IFR"
    elif ceiling_ft < 500 or visibility < 1:
        return "LIFR"

    return "Unknown"


CATEGORY_COLOR = {
    "VFR": discord.Color.green(),
    "MVFR": discord.Color.blue(),
    "IFR": discord.Color.red(),
    "LIFR": discord.Color.purple(),
}
_CATEGORY_RANK = {"VFR": 0, "MVFR": 1, "IFR": 2, "LIFR": 3}


# ── shared lookup plumbing ──────────────────────────────────────────


def _vatusa_params():
    # aiohttp rejects a None query value; send the key only when configured.
    return {"apikey": VATUSA_API_KEY} if VATUSA_API_KEY else None


async def _get_json(url, params=None):
    """GET JSON through the shared session; None on any failure."""
    try:
        async with get_session().get(url, params=params) as resp:
            if resp.status != 200:
                return None
            return await resp.json(content_type=None)
    except Exception as e:
        log.warning("GET %s failed: %r", url, e)
        return None


async def _feed():
    try:
        data = await fetch_vatsim_data()
    except Exception:
        log.exception("datafeed fetch failed")
        return None
    return data if isinstance(data, dict) else None


async def _cached_callsigns():
    """Online callsigns for autocomplete: the in-memory datafeed snapshot if
    there is one, else a fetch that gives up quickly (autocomplete has 3 s)."""
    feed = getattr(vatsim_apis, "_datafeed", None)
    if not isinstance(feed, dict):
        try:
            feed = await asyncio.wait_for(fetch_vatsim_data(), timeout=2.0)
        except Exception:
            feed = None
    return online_callsigns(feed)


async def callsign_autocomplete(interaction: discord.Interaction, current: str):
    """Slash autocomplete: online callsigns matching what was typed (max 25)."""
    try:
        calls = await _cached_callsigns()
    except Exception:
        return []
    return [app_commands.Choice(name=c, value=c) for c in autocomplete_callsigns(calls, current)]


def _rating_for(client, kind):
    if kind == PILOT:
        rid = client.get("pilot_rating", -1)
        return pilot_rating.get(rid, f"Unknown ({rid})")
    rid = client.get("rating")
    return atc_rating.get(rid, f"Unknown ({rid})")


async def live_card(client, source, display_name):
    """(embed, file, kind) status card for a datafeed client."""
    kind = connection_kind(client, source)
    embed, file = await build_status_embed(
        client_data=client,
        display_name=display_name,
        rating=_rating_for(client, kind),
        is_atc=kind != PILOT,
        fingerprint={"status": kind},
    )
    return embed, file, kind


def _offline_embed(title, description="Not currently connected to the VATSIM network."):
    return discord.Embed(title=title, description=description, color=discord.Color.red(),
                         timestamp=utcnow())


async def watch_from_button(interaction, what, cid, callsign):
    """The Watch buttons: add to this server's CID or callsign watchlist
    (same data as !cidmon add / !csmon add). The view has already checked
    the server and the Manage Server permission. Returns the reply text."""
    gid = interaction.guild.id
    if what == "cid":
        if not cid:
            return "No CID to watch."
        cid = int(cid)
        if cid in get_cid_to_monitor(gid):
            return f"CID {cid} is already on this server's watchlist."
        await interaction.response.defer(ephemeral=True, thinking=True)
        name = await fetch_user_name(cid)
        if not name or name == "N/A":
            name = str(cid)
        add_cid_to_monitor(gid, cid, name)
        log.info("guild %s: watch button added CID %s", gid, cid)
        return f"Monitoring CID {cid} as `{name}`. Remove with `!cidmon remove {cid}`."
    rule = str(callsign or "").upper()
    if not rule:
        return "No callsign to watch."
    if rule in load_callsign_monitor(gid):
        return f"Callsign rule `{rule}` is already on this server's watchlist."
    add_callsign_monitor(gid, rule, rule)
    log.info("guild %s: watch button added callsign %s", gid, rule)
    return f"Monitoring callsign rule `{rule}` as `{rule}`. Remove with `!csmon remove {rule}`."


async def _send_with_file(ctx, embed, file=None, view=None):
    kwargs = {"embed": embed}
    if file:
        kwargs["file"] = file
    if view is not None:
        kwargs["view"] = view
    msg = await ctx.send(**kwargs)
    if view is not None:
        view.message = msg
    return msg


class Vatsim(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def fetch_facility_details(self, session, facility_id):
        url = f"https://api.vatusa.net/v2/facility/{facility_id}"
        async with session.get(url) as response:
            if response.status == 200:
                return await response.json()
            else:
                return None

    # ── live lookups ────────────────────────────────────────────────

    async def _send_live(self, ctx, client, source, display_name, refetch):
        embed, file, kind = await live_card(client, source, display_name)
        view = LiveStatusView(ctx.author.id, refetch, watch_from_button,
                              cid=client.get("cid"), callsign=client.get("callsign"), kind=kind)
        await _send_with_file(ctx, embed, file, view)

    async def lookup_callsign(self, ctx, callsign, feed=None):
        """Live card for an exact callsign, or a "did you mean" reply."""
        callsign = callsign.strip().upper()
        try:
            feed = feed or await _feed()
            if feed is None:
                await ctx.send("Failed to fetch VATSIM data.")
                return
            client, source = find_by_callsign(feed, callsign)
            if not client:
                hint = did_you_mean_text(callsign, online_callsigns(feed))
                text = f"Callsign `{callsign}` is not currently connected to the VATSIM network."
                await ctx.send(f"{text}\n{hint}" if hint else text)
                return

            async def refetch():
                fresh = await _feed()
                c, s = find_by_callsign(fresh, callsign)
                if not c:
                    return _offline_embed(f"{callsign} is offline"), None, None, None
                e, f, k = await live_card(c, s, callsign)
                return e, f, c, k

            await self._send_live(ctx, client, source, callsign, refetch)
        except Exception:
            log.exception("callsign lookup failed for %s", callsign)
            await ctx.send("Failed to fetch callsign data.")

    async def lookup_cid_live(self, ctx, cid):
        feed = await _feed()
        if feed is None:
            await ctx.send("Failed to fetch VATSIM datafeed.")
            return
        client, source = find_by_cid(feed, cid)
        if not client:
            await ctx.send(embed=_offline_embed(
                f"CID {cid} is Offline",
                "The user is not currently connected to the VATSIM network."))
            return

        async def refetch():
            fresh = await _feed()
            c, s = find_by_cid(fresh, cid)
            if not c:
                return _offline_embed(f"CID {cid} is Offline"), None, None, None
            e, f, k = await live_card(c, s, f"CID {cid}")
            return e, f, c, k

        try:
            await self._send_live(ctx, client, source, f"CID {cid}", refetch)
        except Exception:
            log.exception("status lookup failed for %s", cid)
            await ctx.send("Failed to build the status card.")

    # ── member profile (!who <cid>, !cid) ───────────────────────────

    async def send_profile(self, ctx, cid):
        async with working(ctx):
            ratings, stats, usa_raw, feed = await asyncio.gather(
                _get_json(f"https://api.vatsim.net/api/ratings/{cid}/"),
                _get_json(f"https://api.vatsim.net/v2/members/{cid}/stats"),
                _get_json(f"https://api.vatusa.net/user/{cid}", params=_vatusa_params()),
                _feed(),
            )
        usa = (usa_raw or {}).get("data") if isinstance(usa_raw, dict) else None
        if not isinstance(usa, dict) or usa.get("status") == "error" or not (usa.get("fname") or usa.get("cid")):
            usa = None
        client, source = find_by_cid(feed, cid)
        kind = connection_kind(client, source) if client else None

        if not ratings and not stats and not usa and not client:
            await ctx.send("Error: CID not found or API request failed.")
            return

        name = None
        if usa:
            name = f"{usa.get('fname', '')} {usa.get('lname', '')}".strip() or None
        if not name and client and client.get("name") and str(client["name"]) != str(cid):
            name = str(client["name"])

        pages = {
            "profile": build_profile_embed(cid, ratings if isinstance(ratings, dict) else None,
                                           stats, name=name, live=client, live_kind=kind,
                                           has_vatusa=bool(usa)),
            "stats": build_stats_embed(cid, stats if isinstance(stats, dict) else {}, name),
            "vatusa": build_vatusa_page(cid, usa) if usa else None,
        }

        async def live():
            fresh = await _feed()
            c, s = find_by_cid(fresh, cid)
            if not c:
                return None
            e, f, _k = await live_card(c, s, name or f"CID {cid}")
            return e, f

        view = ProfileView(ctx.author.id, pages, cid=cid,
                           callsign=client.get("callsign") if client else None,
                           kind=kind, live=live if client else None)
        await _send_with_file(ctx, pages["profile"], None, view)

    @commands.hybrid_command()
    @app_commands.describe(query="A CID, an online callsign, or a last name (4+ letters)")
    @app_commands.autocomplete(query=callsign_autocomplete)
    async def who(self, ctx, *, query: str):
        """Look anyone up: CID, online callsign, or last name"""
        query = query.strip()
        feed = await _feed()
        calls = online_callsigns(feed)
        mode = detect_who_query(query, calls)
        if mode == WHO_CID:
            await self.send_profile(ctx, int(query))
            return
        if mode == WHO_CALLSIGN:
            await self.lookup_callsign(ctx, query, feed=feed)
            return

        hint = did_you_mean_text(query, calls)
        if len(query) < 4:
            text = (f"`{query}` is not an online callsign, and last-name search "
                    f"needs at least 4 letters.")
            await ctx.send(f"{text}\n{hint}" if hint else text)
            return
        status, users = await self._lname_users(query)
        if status != 200:
            await ctx.send(f"`{query}` is not an online callsign, and the VATUSA "
                           f"last-name search failed ({status}).")
            return
        if not users:
            text = f"No online callsign or VATUSA last name matches `{query}`."
            await ctx.send(f"{text}\n{hint}" if hint else text)
            return
        await send_paginated(ctx, lname_pages(query, users))

    @commands.hybrid_command()
    @app_commands.describe(cid="VATSIM CID")
    async def cid(self, ctx, cid: int):
        """VATSIM member profile by CID (Stats / VATUSA / Live buttons)"""
        await self.send_profile(ctx, cid)

    @commands.hybrid_command()
    @app_commands.describe(cid="VATSIM CID of a VATUSA member")
    async def usa(self, ctx, cid: int):
        """Get VATUSA user info by CID"""
        url = f"https://api.vatusa.net/user/{cid}"

        session = get_session()
        async with session.get(url, params=_vatusa_params()) as resp:
            if resp.status != 200:
                await ctx.send("Failed to retrieve data from VATUSA API.")
                return
            data = (await resp.json()).get("data", {})

        main, extra = build_usa_embeds(cid, data)
        await ctx.send(embed=main)
        await ctx.send(embed=extra)

    async def _lname_users(self, lastname):
        """(HTTP status, users list or None) from the VATUSA last-name search."""
        url = f"https://api.vatusa.net/v2/user/filterlname/{urllib.parse.quote(lastname)}"
        try:
            async with get_session().get(url) as response:
                if response.status != 200:
                    return response.status, None
                data = await response.json()
        except Exception as e:
            log.warning("lname search failed for %s: %r", lastname, e)
            return 0, None
        return 200, data.get('data', []) or []

    @commands.hybrid_command()
    @app_commands.describe(lastname="Last name, or at least its first 4 letters",
                           page="Results page to open on (default 1)")
    async def lname(self, ctx, lastname: str, page: int = 1):
        """Search VATSIM users by last name"""
        if len(lastname) < 4:
            await ctx.send("Please provide at least **4 letters** for partial last name search.")
            return

        status, users = await self._lname_users(lastname)
        if status != 200:
            await ctx.send(f"Error: VATUSA last-name search failed ({status}).")
            return

        if not users:
            await ctx.send("No users found with that last name.")
            return

        # One page goes out without buttons; more get Previous/Next that only
        # the invoker can press, removed when the view times out.
        await send_paginated(ctx, lname_pages(lastname, users), start=page - 1)

    @commands.hybrid_command()
    @app_commands.describe(icao="Airport code, e.g. KJFK or JFK")
    async def vatis(self, ctx, icao: str):
        """Get VATSIM ATIS for an airport"""
        data = await _feed()
        if data is None:
            await ctx.send("Failed to fetch VATSIM data.")
            return
        airport_code = normalize_airport(icao)

        # Exact callsigns only (KIAD_ATIS, KIAD_D_ATIS, KIAD_A_ATIS): a plain
        # prefix match let IAD pull in every station starting with IAD.
        found_atis = match_atis(data.get("atis", []), icao)

        if not found_atis:
            await ctx.send(f"No ATIS found for {airport_code}.")
            return

        for atis_entry in found_atis:
            callsign = atis_entry.get("callsign", "N/A")
            frequency = atis_entry.get("frequency", "N/A")
            code = atis_entry.get("atis_code") or "N/A"
            text_atis = "\n".join(t for t in atis_entry.get("text_atis") or [] if t)

            embed = discord.Embed(
                title=f"{callsign} ({code})",
                description=truncate(text_atis or "No ATIS text.", 4096),
                color=discord.Color.blue(),
                timestamp=utcnow(),
            )
            embed.set_footer(text=f"Freq: {frequency}")
            await ctx.send(embed=clamp_embed(embed))

    @commands.hybrid_command()
    async def sup(self, ctx):
        """List online VATSIM supervisors"""

        try:
            data = await fetch_vatsim_data()
        except Exception:
            await ctx.send("Failed to fetch VATSIM data.")
            log.exception("sup: datafeed fetch failed")
            return

        if not isinstance(data, dict):
            await ctx.send("Failed to fetch VATSIM data.")
            return

        supervisors = []

        for controller in data.get("controllers", []):
            if controller["callsign"].endswith("_SUP"):
                cid = controller["cid"]
                name = controller.get("name", f"CID {cid}")

                try:
                    session = get_session()
                    async with session.get(f"https://api.vatusa.net/v2/user/{cid}") as resp:
                        if resp.status == 200:
                            user_data = await resp.json()
                            fname = user_data["data"].get("fname")
                            lname = user_data["data"].get("lname")
                            if fname and lname:
                                name = f"{fname} {lname}"
                except Exception as e:
                    log.warning("could not fetch VATUSA name for %s: %s", cid, e)

                supervisors.append(f"{controller['callsign']} — {name} ({cid})")

        if supervisors:
            embed = discord.Embed(title="Online Supervisors", description="\n".join(supervisors), color=0x00FF00)
        else:
            embed = discord.Embed(title="No Supervisors Online", description="Off Duty", color=0xFF0000)

        await ctx.send(embed=embed)


    @commands.hybrid_command()
    @app_commands.describe(target="VATSIM CID, or an online callsign")
    @app_commands.autocomplete(target=callsign_autocomplete)
    async def status(self, ctx, target: str):
        """Check online status of a VATSIM user (CID or callsign)"""
        target = target.strip()
        if target.isdigit():
            await self.lookup_cid_live(ctx, int(target))
        else:
            await self.lookup_callsign(ctx, target)

    @commands.hybrid_command()
    @app_commands.describe(cid="VATSIM CID")
    async def stats(self, ctx, cid: int):
        """Get VATSIM statistics for a user"""
        url = f"https://api.vatsim.net/v2/members/{cid}/stats"
        session = get_session()
        async with session.get(url) as resp:
            if resp.status != 200:
                await ctx.send(f"Error retrieving stats for CID {cid}.")
                return
            data = await resp.json()

        real_name = None
        try:
            async with session.get(f"https://api.vatusa.net/user/{cid}") as resp2:
                if resp2.status == 200:
                    usa_data = (await resp2.json()).get("data", {})
                    real_name = f"{usa_data.get('fname', '')} {usa_data.get('lname', '')}".strip() or None
        except Exception:
            pass

        await ctx.send(embed=build_stats_embed(cid, data, real_name))

    @commands.hybrid_command(name="callsign")
    @app_commands.describe(callsign="Callsign, e.g. DAL123 or JFK_TWR (online ones are suggested)")
    @app_commands.autocomplete(callsign=callsign_autocomplete)
    async def callsign_lookup(self, ctx, callsign: str):
        """Look up a VATSIM callsign with location. Usage: !callsign <callsign>"""
        await self.lookup_callsign(ctx, callsign)

    @commands.hybrid_command(name="com")
    @app_commands.describe(callsign="Callsign to look up frequencies for")
    @app_commands.autocomplete(callsign=callsign_autocomplete)
    async def get_com_frequencies(self, ctx, callsign: Optional[str] = None):
        """Get frequencies for a VATSIM callsign. Usage: !com <callsign>"""
        if not callsign:
            await ctx.send("Usage: `!com [Callsign]`")
            return

        try:
            frequencies = await get_frequencies_for_callsign(callsign.upper())

            if frequencies:
                freq_text = ", ".join(frequencies)
                embed = discord.Embed(title=f"Callsign: {callsign.upper()}", color=discord.Color.blue())
                embed.add_field(name="Frequencies", value=truncate(freq_text, 1024), inline=False)
            else:
                embed = discord.Embed(title="Error", description=f"No frequencies found for {callsign.upper()}",
                                      color=discord.Color.red())

            await ctx.send(embed=embed)

        except Exception as e:
            await ctx.send(f"Error fetching data: {e}")

    @commands.hybrid_command()
    async def faclist(self, ctx):
        """Get list of all VATUSA facilities"""
        async with working(ctx):
            session = get_session()
            url = "https://api.vatusa.net/v2/facility/"
            async with session.get(url) as response:
                if response.status != 200:
                    text = await response.text()
                    await ctx.send(f"Error retrieving facilities: {response.status} - {text}")
                    return
                data = await response.json()

            facilities = data.get('data', [])
            if not facilities:
                await ctx.send("No facilities data available.")
                return

            roles = ("atm", "datm", "ta", "ec", "fe", "wm")
            # Every staff name for every facility, fetched concurrently (the
            # VATUSA client rate-limits per host).
            names = await asyncio.gather(*[
                fetch_user_name(fac.get(role)) for fac in facilities for role in roles
            ])

        lines = []
        for n, fac in enumerate(facilities):
            fac_names = names[n * len(roles):(n + 1) * len(roles)]
            name = fac.get('name', 'N/A')
            fac_url = fac.get('url')
            title = f"[{name}]({fac_url})" if fac_url else name
            staff = " · ".join(
                f"{role.upper()} {nm if nm and nm != 'N/A' else '-'}"
                + (f" `{fac.get(role)}`" if fac.get(role) not in (None, 0, 'N/A') else "")
                for role, nm in zip(roles, fac_names)
            )
            flags = []
            if fac.get('active', 0) != 1:
                flags.append("inactive")
            if fac.get('ace', 0) == 1:
                flags.append("ACE")
            flag_str = f" · {', '.join(flags)}" if flags else ""
            lines.append(f"**{fac['id']}** {title}{flag_str}\n{staff}")

        pages = paginate_lines(lines, title=f"VATUSA Facilities ({len(facilities)})",
                               per_page=8, color=discord.Color.blue())
        await send_paginated(ctx, pages)

    @commands.hybrid_command()
    @app_commands.describe(facility_id="VATUSA facility ID, e.g. ZDC")
    async def facinfo(self, ctx, facility_id: str):
        """Get info for a VATUSA facility (e.g. ZDC)"""
        if not facility_id:
            await ctx.send("Usage: `!facinfo [FACILITY_ID]`\nExample: `!facinfo ZDC`")
            return

        facility_id = facility_id.upper()

        async with working(ctx):
            session = get_session()
            url = f"https://api.vatusa.net/v2/facility/{facility_id}"
            async with session.get(url) as response:
                if response.status != 200:
                    await ctx.send(f"Failed to retrieve data for facility {facility_id}.")
                    return
                data = await response.json()

            if "data" not in data or "facility" not in data["data"]:
                await ctx.send(f"No data available for facility {facility_id}.")
                return

            info = data["data"]["facility"]["info"]
            roles = data["data"]["facility"]["roles"]
            cids = [r["cid"] for r in roles]
            names = await asyncio.gather(*[fetch_user_name(cid) for cid in cids])

        embed = discord.Embed(
            title=f"Details for {facility_id} - {info.get('name', 'Unknown')}",
            color=discord.Color.blue()
        )
        embed.add_field(name="URL", value=info.get('url', 'N/A'), inline=False)
        embed.add_field(name="Region", value=str(info.get('region', 'N/A')), inline=True)
        embed.add_field(name="Active", value='Yes' if info.get('active', 0) == 1 else 'No', inline=True)
        embed.add_field(name="ACE", value='Yes' if info.get('ace', 0) == 1 else 'No', inline=True)

        embeds = [embed]
        field_count = len(embed.fields)

        role_names = [r.get("role", "Unknown") for r in roles]
        created_dates = [r.get("created_at", "")[:10] for r in roles]

        for cid, role_name, created, name in zip(cids, role_names, created_dates, names):
            role_display = f"{role_name} (CID: {cid})"
            value = f"Name: {name}\nSince: {created}"

            if field_count >= 25:
                embed = discord.Embed(title=f"More Roles for {facility_id}", color=discord.Color.blue())
                embeds.append(embed)
                field_count = 0

            embed.add_field(name=role_display, value=value, inline=False)
            field_count += 1

        await send_paginated(ctx, embeds)

    @commands.hybrid_command()
    @app_commands.describe(facility_id="VATUSA facility ID, e.g. ZDC",
                           roster_type="home (default), visit, or both")
    @app_commands.choices(roster_type=choices("home", "visit", "both"))
    async def facroster(self, ctx, facility_id: str = None, roster_type: str = "home"):
        """Get VATUSA facility roster. Usage: !facroster <facility_id> [home/visit/both]"""
        if facility_id is None:
            await ctx.send("Usage: `!facroster [FACILITY_ID] [home/visit/both]`\nExample: `!facroster ZDC home`")
            return

        facility_id = facility_id.upper()
        roster_type = roster_type.lower()
        # Older spellings people type on the prefix side.
        roster_type = {"visitors": "visit", "visiting": "visit", "all": "both"}.get(roster_type, roster_type)

        if roster_type not in ["home", "visit", "both"]:
            await ctx.send("Usage: `!facroster [FACILITY_ID] [home/visit/both]`")
            return

        async with working(ctx):
            session = get_session()
            url = f"https://api.vatusa.net/v2/facility/{facility_id}/roster/{roster_type}"
            async with session.get(url) as response:
                if response.status != 200:
                    await ctx.send(f"Failed to retrieve roster for {facility_id}.")
                    return
                result = await response.json()

            roster = result.get("data", [])
            if not roster:
                await ctx.send(f"No data available for {facility_id} ({roster_type}).")
                return

            # Name-privacy members come back without a usable name; look
            # those up concurrently rather than one at a time.
            private = [p['cid'] for p in roster if p.get("flag_nameprivacy", False)]
            private_names = dict(zip(private, await asyncio.gather(
                *[fetch_user_name(cid) for cid in private])))

        lines = []
        for person in roster:
            cid = person['cid']
            if person.get("flag_nameprivacy", False):
                name = private_names.get(cid, "N/A")
            else:
                name = f"{person['fname']} {person['lname']}"
            rating = person.get("rating_short", "N/A")
            last_active_raw = person.get("lastactivity")
            last_active = format_time(last_active_raw) if last_active_raw else "N/A"
            email = person.get("email")
            row = f"**{name}** · {rating} · `{cid}` · last active {last_active}"
            if email and email != "N/A":
                row += f" · {email}"
            lines.append(row)

        pages = paginate_lines(
            lines,
            title=f"{facility_id} Roster - {roster_type.capitalize()} ({len(roster)} controllers)",
            per_page=20, color=discord.Color.green(),
        )
        await send_paginated(ctx, pages)


    @staticmethod
    async def _fetch_metar(icao):
        """(ok, text): ok False when the HTTP request itself failed."""
        try:
            async with get_session().get(f"https://metar.vatsim.net/{icao}") as resp:
                if resp.status != 200:
                    return False, ""
                return True, (await resp.text()).strip()
        except Exception as e:
            log.warning("METAR fetch failed for %s: %r", icao, e)
            return False, ""

    @staticmethod
    def _metar_available(text):
        return bool(text) and not text.lower().startswith("error") and "no metar" not in text.lower()

    @commands.hybrid_command()
    @app_commands.describe(icao="One or more airport codes, e.g. KJFK or JFK LAX ORD")
    async def metar(self, ctx, *, icao: str):
        """Get METAR for one or more airports"""
        stations = split_stations(icao, limit=MAX_METAR_STATIONS)
        if not stations:
            await ctx.send("Usage: `!metar <ICAO> [ICAO ...]`")
            return

        results = await asyncio.gather(*(self._fetch_metar(s) for s in stations))

        if len(stations) == 1:
            icao = stations[0]
            ok, metar = results[0]
            if not ok:
                return await ctx.send("Could not retrieve METAR.")
            if not self._metar_available(metar):
                color = discord.Color.greyple()
                metar_text = "METAR not available."
            else:
                category = determine_flight_category(metar)
                color = CATEGORY_COLOR.get(category, discord.Color.greyple())
                metar_text = metar
            embed = discord.Embed(
                title=f"{icao} METAR",
                description=truncate(metar_text, 4096),
                color=color,
                timestamp=utcnow()
            )
            await ctx.send(embed=embed)
            return

        embed = discord.Embed(title=f"METAR · {', '.join(stations)}", timestamp=utcnow())
        worst = None
        for icao, (ok, metar) in zip(stations, results):
            if ok and self._metar_available(metar):
                category = determine_flight_category(metar)
                if category in _CATEGORY_RANK and (worst is None or _CATEGORY_RANK[category] > _CATEGORY_RANK[worst]):
                    worst = category
                embed.add_field(name=f"{icao} · {category}", value=truncate(metar, 1024), inline=False)
            else:
                embed.add_field(name=icao, value="METAR not available." if ok else "Could not retrieve METAR.",
                                inline=False)
        embed.color = CATEGORY_COLOR.get(worst, discord.Color.greyple())
        await ctx.send(embed=clamp_embed(embed))


async def setup(bot):
    # Flight plan buttons on alerts and lookup cards sent before a restart
    # keep answering.
    register_flight_plan_button(bot)
    await bot.add_cog(Vatsim(bot))
