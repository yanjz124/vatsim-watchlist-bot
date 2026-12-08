# extensions/vatsim.py

import logging

import aiohttp
import discord
import asyncio
import re
from dateutil import parser
from datetime import timezone
from typing import Optional
from discord import app_commands
from discord.ext import commands
from discord.utils import utcnow
from utils import (
    fetch_vatsim_data, build_status_embed, format_time, get_frequencies_for_callsign,
    get_session, paginate_lines, send_paginated, working, choices,
)
from config import atc_rating, pilot_rating, military_rating, facility, VATUSA_API_KEY

log = logging.getLogger(__name__)

vatsim_url = 'https://data.vatsim.net/v3/vatsim-data.json'

LNAME_USERS_PER_PAGE = 25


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

    @commands.hybrid_command()
    @app_commands.describe(cid="VATSIM CID")
    async def cid(self, ctx, cid: int):
        """Get VATSIM user info by CID"""
        url = f"https://api.vatsim.net/api/ratings/{cid}/"
        session = get_session()
        async with session.get(url) as resp:
            if resp.status != 200:
                await ctx.send("Error: CID not found or API request failed.")
                return
            data = await resp.json()

        embed = discord.Embed(title=f"Information for CID: {cid}", color=discord.Color.orange())
        field_count = 0

        def get_field_name(key):
            mapping = {
                "id": "CID",
                "rating": "Controller Rating",
                "pilotrating": "Pilot Rating",
                "militaryrating": "Military Rating",
                "reg_date": "Reg Date",
                "susp_date": "Susp Date",
                "region": "Region",
                "division": "Division",
                "subdivision": "Subdivision",
                "lastratingchange": "Last Rating Change"
            }
            return mapping.get(key, key.replace('_', ' ').title())

        def get_field_value(key, value):
            if key in ("reg_date", "susp_date", "lastratingchange") and value:
                try:
                    dt = parser.isoparse(value)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    else:
                        dt = dt.astimezone(timezone.utc)
                    zulu_str = dt.strftime("%Y-%m-%d %H:%MZ")
                    discord_ts = int(dt.timestamp())
                    return f"{zulu_str}\n<t:{discord_ts}:R>"
                except Exception:
                    return str(value)
            if key == "rating":
                return atc_rating.get(int(value), str(value))
            if key == "pilotrating":
                return pilot_rating.get(int(value), str(value))
            if key == "militaryrating":
                return military_rating.get(int(value), str(value))
            if key == "facility":
                return facility.get(int(value), str(value))
            return str(value)

        for key, value in data.items():
            if field_count >= 25:
                break
            if value is None:
                continue

            field_name = get_field_name(key)
            field_value = get_field_value(key, value)

            embed.add_field(name=field_name, value=field_value, inline=False)
            field_count += 1

        if field_count >= 25:
            embed.add_field(
                name="Notice",
                value="Not all data could be displayed due to Discord's embed field limits.",
                inline=False,
            )

        await ctx.send(embed=embed)

        # Now try VATUSA
        vatusa_url = f"https://api.vatusa.net/user/{cid}"
        try:
            session = get_session()
            async with session.get(vatusa_url, params={"apikey": VATUSA_API_KEY}) as resp:
                if resp.status != 200:
                    return
                vatusa_data = await resp.json()
                if vatusa_data.get("data", {}).get("status") == "error":
                    return
        except Exception:
            return

        await self.usa(ctx, cid)

    @commands.hybrid_command()
    @app_commands.describe(cid="VATSIM CID of a VATUSA member")
    async def usa(self, ctx, cid: int):
        """Get VATUSA user info by CID"""
        url = f"https://api.vatusa.net/user/{cid}"

        session = get_session()
        async with session.get(url, params={"apikey": VATUSA_API_KEY}) as resp:
            if resp.status != 200:
                await ctx.send("Failed to retrieve data from VATUSA API.")
                return
            data = (await resp.json()).get("data", {})

        def format_date(date_str):
            if not date_str:
                return "N/A"
            try:
                dt = parser.parse(date_str)
                return dt.strftime("%b %d, %Y")
            except Exception:
                return date_str

        def format_bool(val):
            return str(val) if val is not None else "N/A"

        # Main Embed
        name = f"{data.get('fname', '')} {data.get('lname', '')}".strip()
        embed = discord.Embed(title=f"{name} | CID: {cid}", color=discord.Color.teal())

        # Resolve rating: prefer rating_short, fall back to numeric mapping
        rating_num = data.get("rating")
        rating_display = data.get("rating_short") or (
            atc_rating.get(int(rating_num), str(rating_num)) if rating_num is not None else "N/A"
        )

        fields = {
            "CID": cid,
            "Name": name,
            "Email": data.get("email", "N/A"),
            "Facility": data.get("facility", "N/A"),
            "Rating": rating_display,
            "Home Controller": format_bool(data.get("flag_homecontroller")),
            "Created At": format_date(data.get("created_at")),
            "Updated At": format_date(data.get("updated_at")),
            "Flag Needbasic": format_bool(data.get("flag_needbasic")),
            "Flag Xferoverride": format_bool(data.get("flag_xferOverride")),
            "Facility Join": format_date(data.get("facility_join")),
            "Flag BroadcastoptedIn": format_bool(data.get("flag_broadcastOptedIn")),
            "Flag PreventstaffAssign": format_bool(data.get("flag_preventStaffAssign")),
            "Last Activity": format_date(data.get("lastactivity")),
            "Discord ID": f"<@{data.get('discord_id')}>" if data.get("discord_id") else "N/A",
            "Last Cert Sync": format_date(data.get("last_cert_sync")),
            "Flag Nameprivacy": format_bool(data.get("flag_nameprivacy")),
            "Last Competency Date": format_date(data.get("last_competency_date")),
            "Promotion Eligible": format_bool(data.get("promotion_eligible")),
            "Transfer Eligible": format_bool(data.get("transfer_eligible")),
            "Is Mentor": format_bool(data.get("isMentor")),
            "Is Sup/Ins": format_bool(data.get("isSupIns")),
            "Last Promotion": format_date(data.get("last_promotion")),
        }

        for i, (k, v) in enumerate(fields.items()):
            embed.add_field(name=k, value=v, inline=True)

        await ctx.send(embed=embed)

        # Second Embed - Roles and Visiting Facilities
        roles = data.get("roles", [])
        # Support both old "visiting_facilities" and new "visits" keys
        visits = data.get("visiting_facilities") or data.get("visits") or []
        promotions = data.get("promotions") or []
        competencies = data.get("academy_competencies") or []
        roles_str = "N/A"
        visits_str = "N/A"

        if roles:
            role_lines = []
            for role in roles:
                role_lines.append(
                    f"Facility: {role.get('facility', 'N/A')}; "
                    f"Role: {role.get('role', 'N/A')}; "
                    f"Created At: {format_date(role.get('created_at'))}"
                )
            roles_str = "\n".join(role_lines)

        if visits:
            visit_lines = []
            for visit in visits:
                visit_lines.append(
                    f"Facility: {visit.get('facility', 'N/A')}; "
                    f"Created At: {format_date(visit.get('created_at'))}; "
                    f"Updated At: {format_date(visit.get('updated_at'))}"
                )
            visits_str = "\n".join(visit_lines)

        embed2 = discord.Embed(title=f"Additional Info for CID: {cid}", color=discord.Color.dark_blue())
        embed2.add_field(name="Roles", value=roles_str, inline=True)
        embed2.add_field(name="Visiting Facilities", value=visits_str, inline=True)

        if promotions:
            promo_lines = []
            for promo in promotions:
                from_raw = promo.get('from', 'N/A')
                to_raw = promo.get('to', 'N/A')
                from_str = atc_rating.get(from_raw, str(from_raw)) if isinstance(from_raw, int) else from_raw
                to_str = atc_rating.get(to_raw, str(to_raw)) if isinstance(to_raw, int) else to_raw
                promo_lines.append(
                    f"From: {from_str} → To: {to_str}; "
                    f"Date: {format_date(promo.get('created_at'))}"
                )
            embed2.add_field(name="Promotions", value="\n".join(promo_lines), inline=False)

        if competencies:
            comp_lines = []
            for comp in competencies:
                comp_lines.append(
                    f"{comp.get('name', comp.get('competency', 'N/A'))}; "
                    f"Date: {format_date(comp.get('created_at'))}"
                )
            embed2.add_field(name="Academy Competencies", value="\n".join(comp_lines), inline=False)

        await ctx.send(embed=embed2)

    @commands.hybrid_command()
    @app_commands.describe(lastname="Last name, or at least its first 4 letters",
                           page="Results page to open on (default 1)")
    async def lname(self, ctx, lastname: str, page: int = 1):
        """Search VATSIM users by last name"""
        url = f"https://api.vatusa.net/v2/user/filterlname/{lastname}"

        if len(lastname) < 4:
            await ctx.send("Please provide at least **4 letters** for partial last name search.")
            return

        session = get_session()
        async with session.get(url) as response:
            if response.status != 200:
                text = await response.text()
                await ctx.send(f"Error: {response.status} - {text}")
                return

            data = await response.json()
            users = data.get('data', [])

        if not users:
            await ctx.send("No users found with that last name.")
            return

        # One page goes out without buttons; more get Previous/Next that only
        # the invoker can press, removed when the view times out.
        await send_paginated(ctx, lname_pages(lastname, users), start=page - 1)

    @commands.hybrid_command()
    @app_commands.describe(icao="Airport ICAO code, e.g. KJFK")
    async def vatis(self, ctx, icao: str):
        """Get VATSIM ATIS for an airport"""
        data = await fetch_vatsim_data()
        if not isinstance(data, dict):
            await ctx.send("Failed to fetch VATSIM data.")
            return
        airport_code = icao.upper()

        found_atis = [
            atis for atis in data.get("atis", [])
            if atis.get("callsign", "").startswith(airport_code)
        ]

        if not found_atis:
            await ctx.send(f"No ATIS found for {airport_code}.")
            return

        for atis_entry in found_atis:
            callsign = atis_entry.get("callsign", "N/A")
            frequency = atis_entry.get("frequency", "N/A")
            code = atis_entry.get("atis_code", "N/A")
            text_atis = "\n".join(atis_entry.get("text_atis", []))

            embed = discord.Embed(
                title=f"{callsign} ({code})",
                description=text_atis,
                color=discord.Color.blue()
            )
            embed.set_footer(text=f"Freq: {frequency}")
            await ctx.send(embed=embed)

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
    @app_commands.describe(cid="VATSIM CID")
    async def status(self, ctx, cid: int):
        """Check online status of a VATSIM user"""
        feed = await fetch_vatsim_data()
        if not isinstance(feed, dict):
            await ctx.send("Failed to fetch VATSIM datafeed.")
            return

        pilots = feed.get("pilots", [])
        atcs = feed.get("controllers", [])

        client_data = next((c for c in atcs if c.get("cid") == cid), None)
        is_atc = True

        if not client_data:
            client_data = next((p for p in pilots if p.get("cid") == cid), None)
            is_atc = False

        if not client_data:
            embed = discord.Embed(
                title=f"CID {cid} is Offline",
                description="The user is not currently connected to the VATSIM network.",
                color=discord.Color.red()
            )
            await ctx.send(embed=embed)
            return

        display_name = f"CID {cid}"
        rating_id = client_data.get("rating") if is_atc else client_data.get("pilot_rating", -1)

        rating_map = atc_rating if is_atc else pilot_rating
        rating_str = rating_map.get(rating_id, f"Unknown ({rating_id})")
        status_label = "ATC" if is_atc else "Pilot"

        fingerprint = {"status": status_label}

        embed, file = await build_status_embed(
            client_data=client_data,
            display_name=display_name,
            rating=rating_str,
            is_atc=is_atc,
            fingerprint=fingerprint
        )

        if file:
            await ctx.send(embed=embed, file=file)
        else:
            await ctx.send(embed=embed)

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

        real_name = "N/A"
        try:
            async with session.get(f"https://api.vatusa.net/user/{cid}") as resp2:
                if resp2.status == 200:
                    usa_data = (await resp2.json()).get("data", {})
                    real_name = f"{usa_data.get('fname', '')} {usa_data.get('lname', '')}".strip()
        except Exception:
            pass

        embed = discord.Embed(
            title=f"Statistics for CID: {cid}",
            color=discord.Color.green()
        )

        embed.add_field(name="CID", value=str(cid), inline=True)
        embed.add_field(name="Real Name", value=real_name, inline=True)
        embed.add_field(name="\u200b", value="\u200b", inline=True)

        embed.add_field(name="ATC Hours", value=str(data.get("atc", 0.0)), inline=True)
        embed.add_field(name="Pilot Hours", value=str(data.get("pilot", 0.0)), inline=True)
        embed.add_field(name="\u200b", value="\u200b", inline=True)

        left = ['s1', 's2', 's3', 'c1', 'c2', 'c3']
        right = ['i1', 'i2', 'i3', 'sup', 'adm']

        def format_column(keys):
            return "\n".join(f"{key.upper()}: {data.get(key, 0.0)}" for key in keys)

        embed.add_field(name="Controller Hours", value=format_column(left), inline=True)
        embed.add_field(name="\u200b", value=format_column(right), inline=True)

        await ctx.send(embed=embed)

    @commands.hybrid_command(name="callsign")
    @app_commands.describe(callsign="Exact callsign, e.g. DAL123 or JFK_TWR")
    async def callsign_lookup(self, ctx, callsign: str):
        """Look up a VATSIM callsign with location. Usage: !callsign <callsign>"""
        callsign = callsign.upper()

        try:
            data = await fetch_vatsim_data()
            if not isinstance(data, dict):
                await ctx.send("Failed to fetch VATSIM data.")
                return

            match = next(
                (client for client in data.get("pilots", []) if client.get("callsign") == callsign),
                None
            )
            source = "pilot"

            if not match:
                match = next(
                    (client for client in data.get("controllers", []) if client.get("callsign") == callsign),
                    None
                )
                source = "controller"

            if not match:
                match = next(
                    (client for client in data.get("atis", []) if client.get("callsign") == callsign),
                    None
                )
                source = "atis"

            if not match:
                await ctx.send(f"Callsign `{callsign}` is not currently connected to the VATSIM network.")
                return

            is_atc = source in ("controller", "atis")
            rating_id = match.get("rating") if is_atc else match.get("pilot_rating", -1)
            rating_map = atc_rating if is_atc else pilot_rating
            rating_str = rating_map.get(rating_id, f"Unknown ({rating_id})")

            fingerprint = {"status": source.upper()}
            display_name = callsign

            embed, file = await build_status_embed(
                client_data=match,
                display_name=display_name,
                rating=rating_str,
                is_atc=is_atc,
                fingerprint=fingerprint
            )

            if file:
                await ctx.send(embed=embed, file=file)
            else:
                await ctx.send(embed=embed)

        except Exception:
            log.exception("callsign lookup failed for %s", callsign)
            await ctx.send("Failed to fetch callsign data.")

    @commands.hybrid_command(name="com")
    @app_commands.describe(callsign="Callsign to look up frequencies for")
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
                embed.add_field(name="Frequencies", value=freq_text, inline=False)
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

    @commands.hybrid_command()
    @app_commands.describe(icao="Airport ICAO code, e.g. KJFK")
    async def metar(self, ctx, icao: str):
        """Get METAR for an airport"""
        icao = icao.upper()

        url = f"https://metar.vatsim.net/{icao}"

        session = get_session()
        async with session.get(url) as resp:
            if resp.status != 200:
                return await ctx.send("Could not retrieve METAR.")

            metar = (await resp.text()).strip()

        if not metar or metar.lower().startswith("error") or "no metar" in metar.lower():
            color = discord.Color.greyple()
            category = "Unknown"
            metar_text = "METAR not available."
        else:
            category = determine_flight_category(metar)
            color = {
                "VFR": discord.Color.green(),
                "MVFR": discord.Color.blue(),
                "IFR": discord.Color.red(),
                "LIFR": discord.Color.purple(),
            }.get(category, discord.Color.greyple())
            metar_text = metar

        embed = discord.Embed(
            title=f"{icao} METAR",
            description=metar_text,
            color=color,
            timestamp=utcnow()
        )

        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(Vatsim(bot))
