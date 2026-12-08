# extensions/type_monitor.py

import discord
from discord import app_commands
from discord.ext import commands
from utils import (
    add_type_monitor,
    remove_type_monitor,
    load_type_monitor,
    paginate_lines,
    send_paginated,
)

class Typemon(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_group(
        name="typemon",
        invoke_without_command=True,
        case_insensitive=True
    )
    @commands.guild_only()
    async def typemon(self, ctx):
        """Manage aircraft type monitoring"""
        await ctx.send(
            "Usage: `!typemon add <PATTERN> <NAME(optional)>`, "
            "`!typemon remove <PATTERN>`, `!typemon list`"
        )

    @typemon.command(name="add", extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(entry="Aircraft type pattern (* wildcards), optionally followed by a name: A320* Airbus")
    async def add(self, ctx, *, entry: str):
        """Watch an aircraft type pattern, e.g. B738 or A320*."""
        parts = entry.strip().split()
        if not parts:
            await ctx.send("Please provide an aircraft type pattern (e.g., `B738`, `A320*`, etc.).")
            return

        pattern = parts[0].upper()
        name = " ".join(parts[1:]) if len(parts) > 1 else pattern  # Default to pattern if no name
        add_type_monitor(ctx.guild.id, pattern, name)
        await ctx.send(f"Monitoring aircraft type `{pattern}` as `{name}`.")

    @typemon.command(name="remove", extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(pattern="The aircraft type pattern to stop watching, exactly as listed")
    async def remove(self, ctx, pattern: str):
        """Stop watching an aircraft type pattern."""
        pattern = pattern.upper()
        if remove_type_monitor(ctx.guild.id, pattern):
            await ctx.send(f"Removed aircraft type `{pattern}` from monitoring.")
        else:
            await ctx.send(f"Aircraft type `{pattern}` is not on the list.")

    @typemon.command(name="list")
    @commands.guild_only()
    async def list(self, ctx):
        """Show every aircraft type being watched."""
        rule_map = load_type_monitor(ctx.guild.id)
        if not rule_map:
            await ctx.send("No aircraft types are currently being monitored.")
            return

        lines = [f"`{pattern}` · {name}" for pattern, name in rule_map.items()]
        pages = paginate_lines(lines, title=f"Currently Monitored Aircraft Types ({len(lines)})",
                               per_page=20, color=discord.Color.teal())
        await send_paginated(ctx, pages)

async def setup(bot):
    await bot.add_cog(Typemon(bot))
