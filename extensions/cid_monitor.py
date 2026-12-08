# extensions/cid_monitor.py

import logging

import discord
from discord import app_commands
from discord.ext import commands
from utils import (
    add_cid_to_monitor, remove_cid_from_monitor, get_cid_to_monitor,
    get_session, paginate_lines, send_paginated,
)
from utils.watch_status import online_clients, match_cid, mark_lines

log = logging.getLogger(__name__)


class Cidmon(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_group(
        name="cidmon",
        invoke_without_command=True,
        case_insensitive=True
    )
    @commands.guild_only()
    async def cidmon(self, ctx):
        """Manage CID monitoring"""
        await ctx.send("Usage: `!cidmon add <CID1> name1(optional), <CID2> name2(optional),...`, `!cidmon remove <CID>`, `!cidmon list`")

    @staticmethod
    async def _vatusa_name(cid):
        """'First Last' from VATUSA, or None."""
        try:
            session = get_session()
            async with session.get(f"https://api.vatusa.net/v2/user/{cid}") as resp:
                if resp.status == 200:
                    data = await resp.json()
                    fname = data["data"].get("fname")
                    lname = data["data"].get("lname")
                    if fname and lname:
                        return f"{fname} {lname}"
        except Exception as e:
            log.warning("could not fetch VATUSA name for CID %s: %s", cid, e)
        return None

    @cidmon.command(name="add", extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(entries="CIDs to watch, comma-separated, each optionally followed by a name: 1234567 John, 7654321")
    async def add(self, ctx, *, entries: str):
        """Watch one or more CIDs (comma-separated)."""
        chunks = [e.strip() for e in entries.split(',') if e.strip()]

        added, invalid = [], []
        for chunk in chunks:
            parts = chunk.split()
            if not parts:
                continue

            cid_part = parts[0]
            if not cid_part.isdigit():
                invalid.append(cid_part)
                continue

            cid = int(cid_part)
            name = " ".join(parts[1:]) if len(parts) > 1 else None
            # Pull the name from VATUSA only if none was given.
            resolved_name = name or await self._vatusa_name(cid) or str(cid)

            add_cid_to_monitor(ctx.guild.id, cid, resolved_name)
            added.append(f"Monitoring CID {cid} as `{resolved_name}`.")

        # One combined reply, so the whole result lands in the single
        # (ephemeral, for slash) followup.
        lines = list(added)
        if invalid:
            lines.append("Invalid CID(s): " + ", ".join(f"`{c}`" for c in invalid))
        if not lines:
            lines.append("No CIDs given. Usage: `!cidmon add <CID> [name], <CID> [name], ...`")
        text = "\n".join(lines)
        if len(text) > 1900:
            text = text[:1900] + f"\n... ({len(added)} added in total)"
        await ctx.send(text)

    @cidmon.command(name="remove", extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(cid="The VATSIM CID to stop watching")
    async def monitor_remove(self, ctx, cid: int):
        """Stop watching a CID."""
        if remove_cid_from_monitor(ctx.guild.id, cid):
            await ctx.send(f"Removed CID `{cid}` from monitoring.")
        else:
            await ctx.send(f"CID `{cid}` is not on the list.")

    @cidmon.command(name="list")
    @commands.guild_only()
    async def list(self, ctx):
        """Show every CID on this server's watch list."""
        cid_map = get_cid_to_monitor(ctx.guild.id)
        if not cid_map:
            await ctx.send("No CIDs are currently being monitored.")
            return

        clients = await online_clients()
        lines, n_online = mark_lines(
            cid_map.items(), match_cid, clients,
            lambda cid, name: f"`{cid}` · {name}")
        title = f"Currently Monitored CIDs ({len(lines)})"
        if clients is not None:
            title += f" · {n_online} online"
        pages = paginate_lines(lines, title=title, per_page=20, color=discord.Color.blue())
        await send_paginated(ctx, pages)


async def setup(bot):
    await bot.add_cog(Cidmon(bot))
