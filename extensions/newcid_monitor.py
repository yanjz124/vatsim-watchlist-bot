# extensions/newcid_monitor.py


import discord
from discord.ext import commands
from utils import (
    is_feed_enabled,
    try_set_feed_enabled,
    NEED_ALERT_CHANNEL,
    bot_admin_only,
)
from discord.utils import utcnow
from datetime import timezone


class NewCidMonitor(commands.Cog):
    """Commands for managing new CID monitoring"""
    
    def __init__(self, bot):
        self.bot = bot
    
    @commands.hybrid_group(name="newcid", invoke_without_command=True,
                           case_insensitive=True, fallback="show")
    @commands.guild_only()
    async def newcid_command(self, ctx):
        """View the highest CID. Subcommands: mute, unmute, status."""
        newcid_loop = self.bot.get_cog("NewCidMonitorLoop")

        if not newcid_loop:
            await ctx.send("New CID monitor loop is not loaded.")
            return

        highest_cid = newcid_loop.highest_cid
        mute_status = "unmuted" if is_feed_enabled(ctx.guild.id, 'newcid') else "muted"

        embed = discord.Embed(
            title="📊 Highest CID Tracker",
            description=f"The highest CID currently tracked on the network.",
            color=discord.Color.blue(),
            timestamp=utcnow()
        )

        if highest_cid > 0:
            embed.add_field(
                name="Highest CID",
                value=f"**{int(highest_cid)}**",
                inline=False
            )

            # Fetch registration date and last rating change
            import aiohttp
            from dateutil import parser as dateparser
            
            url = f"https://api.vatsim.net/api/ratings/{highest_cid}/"
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        reg_date = data.get("reg_date", "N/A")
                        last_change = data.get("lastratingchange", "N/A")
                        
                        # Format registration date with Discord timestamp
                        if reg_date != "N/A":
                            try:
                                reg_dt = dateparser.parse(reg_date)
                                # Ensure UTC timezone
                                if reg_dt.tzinfo is None:
                                    reg_dt = reg_dt.replace(tzinfo=timezone.utc)
                                else:
                                    reg_dt = reg_dt.astimezone(timezone.utc)
                                reg_str = reg_dt.strftime("%Y-%m-%dT%H:%MZ")
                                reg_timestamp = int(reg_dt.timestamp())
                                reg_formatted = f"{reg_str}\n<t:{reg_timestamp}:R>"
                            except Exception:
                                reg_formatted = reg_date
                        else:
                            reg_formatted = "N/A"
                        
                        # Format last rating change with Discord timestamp
                        if last_change != "N/A":
                            try:
                                change_dt = dateparser.parse(last_change)
                                # Ensure UTC timezone
                                if change_dt.tzinfo is None:
                                    change_dt = change_dt.replace(tzinfo=timezone.utc)
                                else:
                                    change_dt = change_dt.astimezone(timezone.utc)
                                change_str = change_dt.strftime("%Y-%m-%dT%H:%MZ")
                                change_timestamp = int(change_dt.timestamp())
                                change_formatted = f"{change_str}\n<t:{change_timestamp}:R>"
                            except Exception:
                                change_formatted = last_change
                        else:
                            change_formatted = "N/A"
                        
                        embed.add_field(
                            name="Registration Date",
                            value=reg_formatted,
                            inline=True
                        )
                        embed.add_field(
                            name="Last Rating Change",
                            value=change_formatted,
                            inline=True
                        )
                    else:
                        embed.add_field(
                            name="Registration Date",
                            value="N/A",
                            inline=True
                        )
                        embed.add_field(
                            name="Last Rating Change",
                            value="N/A",
                            inline=True
                        )
        else:
            embed.add_field(
                name="Highest CID",
                value="No data yet (waiting for first scan)",
                inline=False
            )

        embed.add_field(
            name="Alert Status",
            value=f"Alerts are currently **{mute_status}**",
            inline=False
        )

        embed.set_footer(text="Use /newcid mute or /newcid unmute to toggle alerts")

        await ctx.send(embed=embed)

    async def _set_newcid_feed(self, ctx, enabled):
        word = "unmuted" if enabled else "muted"
        if is_feed_enabled(ctx.guild.id, 'newcid') == enabled:
            await ctx.send(f"New CID alerts are already **{word}**.", ephemeral=True)
            return
        if not try_set_feed_enabled(ctx.guild.id, 'newcid', enabled):
            prefix = "/" if ctx.interaction else "!"
            await ctx.send(NEED_ALERT_CHANNEL.format(prefix=prefix), ephemeral=True)
            return
        await ctx.send(f"New CID alerts are now **{word}**. {'🔔' if enabled else '🔇'}",
                       ephemeral=True)

    @newcid_command.command(name="mute", aliases=["off", "disable"],
                            extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def newcid_mute(self, ctx):
        """Stop new-CID alerts in this server (same switch as `/feeds newcid`)."""
        await self._set_newcid_feed(ctx, False)

    @newcid_command.command(name="unmute", aliases=["on", "enable"],
                            extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def newcid_unmute(self, ctx):
        """Resume new-CID alerts in this server (same switch as `/feeds newcid`)."""
        await self._set_newcid_feed(ctx, True)

    @newcid_command.command(name="status", extras={"ephemeral": True})
    @commands.guild_only()
    async def newcid_status(self, ctx):
        """Show the highest CID and whether alerts are on here."""
        newcid_loop = self.bot.get_cog("NewCidMonitorLoop")
        if not newcid_loop:
            await ctx.send("New CID monitor loop is not loaded.", ephemeral=True)
            return
        mute_status = "unmuted" if is_feed_enabled(ctx.guild.id, 'newcid') else "muted"
        highest_cid = newcid_loop.highest_cid

        status_msg = f"**Highest CID:** {highest_cid:,}\n" if highest_cid > 0 else "**Highest CID:** No data yet\n"
        status_msg += f"**Alerts:** {mute_status}"

        await ctx.send(status_msg, ephemeral=True)

    # The tracker is shared by every server, and a reset makes each
    # subscribed server get a "first record" alert, so only the bot admin may
    # do it.
    @commands.command(name="resetcid", extras={"ephemeral": True})
    @bot_admin_only()
    async def reset_cid(self, ctx):
        """Reset the highest CID tracker (bot admin only)"""
        newcid_loop = self.bot.get_cog("NewCidMonitorLoop")
        
        if not newcid_loop:
            await ctx.send("New CID monitor loop is not loaded.")
            return
        
        old_cid = newcid_loop.highest_cid
        newcid_loop.highest_cid = 0
        newcid_loop.alerted_cids.clear()
        newcid_loop._save_highest_cid(0)
        
        embed = discord.Embed(
            title="🔄 Highest CID Reset",
            description=f"The highest CID tracker has been reset.",
            color=discord.Color.orange(),
            timestamp=utcnow()
        )
        
        embed.add_field(
            name="Previous Highest",
            value=f"{old_cid:,}" if old_cid > 0 else "No data",
            inline=True
        )
        
        embed.add_field(
            name="Current Highest",
            value="0 (reset)",
            inline=True
        )
        
        embed.set_footer(text="The tracker will detect the highest CID on the next scan.")
        
        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(NewCidMonitor(bot))
