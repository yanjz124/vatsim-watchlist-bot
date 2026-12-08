# extensions/atis.py

import discord
from discord import app_commands
from discord.ext import commands
from dateutil import parser
from discord.utils import utcnow
from utils import (
    add_atis_monitor, remove_atis_monitor, load_atis_monitor,
    get_session, paginate_lines, send_paginated,
)
from utils.embed_limits import truncate, clamp_embed
from utils.lookup import normalize_airport

ATIS_API = "https://atis.info/api"


async def _fetch_atis(path):
    """GET atis.info/api/<path>; return (status, parsed JSON or None)."""
    session = get_session()
    async with session.get(f"{ATIS_API}/{path}") as resp:
        if resp.status != 200:
            return resp.status, None
        return resp.status, await resp.json()


class Atis(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command()
    @app_commands.describe(icao="Airport code (KJFK or JFK), or 'stations' to list every D-ATIS airport")
    async def atis(self, ctx, icao: str = None):
        """Get real-world ATIS for an airport"""
        if not icao:
            await ctx.send("Usage: `!atis <ICAO>` or `!atis stations`")
            return

        # Handle special case: list all stations
        if icao.lower() == "stations":
            status, stations = await _fetch_atis("stations")
            if status != 200:
                await ctx.send("Failed to retrieve station list.")
                return

            if not stations:
                await ctx.send("No D-ATIS stations available.")
                return

            # Ten stations to a row, ten rows to a page.
            rows = [", ".join(stations[i:i + 10]) for i in range(0, len(stations), 10)]
            pages = paginate_lines(rows, title=f"D-ATIS Stations ({len(stations)})",
                                   per_page=10, color=discord.Color.blue())
            await send_paginated(ctx, pages)
            return

        # Normal lookup; 3-letter US codes become ICAO (JFK -> KJFK).
        icao = normalize_airport(icao)
        status, atis_data = await _fetch_atis(icao)
        if status != 200:
            await ctx.send(f"No ATIS found for {icao}.")
            return

        if not atis_data:
            await ctx.send(f"No ATIS found for {icao}.")
            return

        # Display each ATIS (arr/dep) in separate embeds
        for atis_entry in atis_data:
            airport = atis_entry.get("airport", icao)
            atis_type = atis_entry.get("type", "N/A").upper()
            code = atis_entry.get("code", "N/A")
            time_str = atis_entry.get("time", "N/A")
            datis = atis_entry.get("datis", "No ATIS text available.")
            updated_at = atis_entry.get("updatedAt", "N/A")

            # Parse updated_at for better display
            try:
                dt = parser.isoparse(updated_at)
                updated_display = dt.strftime("%Y-%m-%d %H:%MZ")
            except Exception:
                updated_display = updated_at

            embed = discord.Embed(
                title=f"{airport} {atis_type} ATIS - {code} - {time_str}Z",
                description=truncate(datis, 4096),
                color=discord.Color.green(),
                timestamp=utcnow()
            )
            embed.set_footer(text=f"Updated: {updated_display}")
            await ctx.send(embed=clamp_embed(embed))

    @commands.hybrid_group(
        name="atismon",
        invoke_without_command=True,
        case_insensitive=True
    )
    @commands.guild_only()
    async def atismon(self, ctx):
        """Manage ATIS monitoring"""
        await ctx.send("Usage: `!atismon add <ICAO>`, `!atismon remove <ICAO>`, `!atismon list`")

    @atismon.command(name="add", extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(icao="Airport code, e.g. KJFK or JFK")
    async def atismon_add(self, ctx, icao: str):
        """Add an airport to ATIS monitoring"""
        icao = normalize_airport(icao)

        # Verify the airport has D-ATIS available
        status, _ = await _fetch_atis(icao)
        if status != 200:
            await ctx.send(f"No D-ATIS available for {icao}.")
            return

        if add_atis_monitor(ctx.guild.id, icao):
            await ctx.send(f"Now monitoring ATIS for {icao}.")
        else:
            await ctx.send(f"{icao} is already being monitored.")

    @atismon.command(name="remove", extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(icao="Airport ICAO code to stop watching")
    async def atismon_remove(self, ctx, icao: str):
        """Remove an airport from ATIS monitoring"""
        raw = icao.strip().upper()
        icao = normalize_airport(raw)
        # Entries added before codes were normalized may be stored as typed.
        if remove_atis_monitor(ctx.guild.id, icao) or (raw != icao and remove_atis_monitor(ctx.guild.id, raw)):
            await ctx.send(f"Stopped monitoring ATIS for {icao}.")
        else:
            await ctx.send(f"{icao} is not being monitored.")

    @atismon.command(name="list")
    @commands.guild_only()
    async def atismon_list(self, ctx):
        """List all monitored airports"""
        atis_data = load_atis_monitor(ctx.guild.id)

        if not atis_data:
            await ctx.send("No airports are currently being monitored for ATIS.")
            return

        airports = sorted(atis_data.keys())
        pages = paginate_lines([f"`{a}`" for a in airports],
                               title=f"Monitored ATIS Airports ({len(airports)})",
                               per_page=25, color=discord.Color.blue())
        await send_paginated(ctx, pages)


async def setup(bot):
    await bot.add_cog(Atis(bot))
