# extensions/coc_monitor.py

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import utcnow
from typing import Optional
import re
from utils.connection_kind import kind_label
from utils import working, fetch_vatsim_data, load_a1_monitor, save_a1_monitor, load_a9_monitor, save_a9_monitor
from utils.data_manager import (load_fake_names, add_fake_name, remove_fake_name,
                                save_a4_muted)
from utils import (require_manage_guild, parse_toggle, TOGGLE_CHOICES, choices,
                   paginate_lines, send_paginated)

LIST_ACTIONS = choices("add", "remove", "list")


class CocMonitor(commands.Cog):
    """VATSIM Code of Conduct monitoring system"""
    
    def __init__(self, bot):
        self.bot = bot
        
    @commands.hybrid_command(name="cocmonitor", extras={"ephemeral": True})
    @commands.guild_only()
    @app_commands.describe(state="on, off, or status (default: status)")
    @app_commands.choices(state=TOGGLE_CHOICES)
    async def coc_monitor_toggle(self, ctx, state: Optional[str] = None):
        """Toggle VATSIM CoC real-time monitoring. Usage: !cocmonitor [on|off|status]"""
        # Get the CocMonitorLoop cog
        coc_loop = self.bot.get_cog("CocMonitorLoop")
        
        if not coc_loop:
            await ctx.send("CoC monitor loop is not loaded.")
            return
        
        toggle = parse_toggle(state)
        if toggle == "status":
            status = "on" if coc_loop.is_enabled(ctx.guild.id) else "off"
            await ctx.send(f"CoC real-time monitoring is currently **{status}** in this server. Use `!cocmonitor on` or `!cocmonitor off` to toggle.")
            return

        if toggle == "on":
            require_manage_guild(ctx)
            coc_loop.set_enabled(ctx.guild.id, True)
            await ctx.send("CoC real-time monitoring is now **on** in this server.")
        elif toggle == "off":
            require_manage_guild(ctx)
            coc_loop.set_enabled(ctx.guild.id, False)
            await ctx.send("CoC real-time monitoring is now **off** in this server.")
        else:
            await ctx.send("Invalid option. Use `!cocmonitor on`, `!cocmonitor off`, or `!cocmonitor status`.")
    
    @commands.hybrid_command(name="cocreset", extras={"ephemeral": True})
    @app_commands.default_permissions(manage_guild=True)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def coc_reset(self, ctx):
        """Reset CoC monitor alert cache"""
        coc_loop = self.bot.get_cog("CocMonitorLoop")
        
        if not coc_loop:
            await ctx.send("CoC monitor loop is not loaded.")
            return
        
        mine = {(g, k) for (g, k) in coc_loop.alerted_users if g == ctx.guild.id}
        count = len(mine)
        coc_loop.alerted_users -= mine
        await ctx.send(f"CoC monitor alert cache cleared. ({count} entries removed) Will re-alert for any current violations on next scan.")

    @commands.hybrid_command(name="a4check")
    @commands.guild_only()
    async def a4_check(self, ctx):
        """Check for VATSIM CoC A4 name violations"""
        async with working(ctx):
            data = await fetch_vatsim_data()
            if not isinstance(data, dict):
                await ctx.send("Couldn't fetch the VATSIM datafeed. Try again in a moment.")
                return
            violations = await self.check_a4_violations(ctx.guild.id, data)

        if violations:
            await self.send_a4_violation_embeds(ctx, violations)
        else:
            await ctx.send("No suspected CoC A4 violations detected.")
    
    @commands.hybrid_command(name="fakename", extras={"ephemeral": True})
    @commands.guild_only()
    @app_commands.describe(action="add, remove, or list", pattern="Name pattern (* wildcards) to add or remove")
    @app_commands.choices(action=LIST_ACTIONS)
    async def manage_fake_names(self, ctx, action: Optional[str] = None, *, pattern: Optional[str] = None):
        """Manage fake name patterns. Usage: !fakename [add/remove/list] [pattern]"""
        if action is None:
            await ctx.send("Usage: `!fakename add <pattern>`, `!fakename remove <pattern>`, or `!fakename list`")
            return
        
        action = action.lower()
        
        if action == "list":
            fake_names = load_fake_names(ctx.guild.id)
            
            if not fake_names:
                await ctx.send("No fake name patterns configured.")
                return
            
            pages = paginate_lines([f"• `{name}`" for name in fake_names],
                                   title=f"Fake Name Patterns ({len(fake_names)})",
                                   per_page=25, color=discord.Color.blue())
            await send_paginated(ctx, pages)
        
        elif action == "add":
            require_manage_guild(ctx)
            if not pattern:
                await ctx.send("Please provide a pattern to add. Usage: `!fakename add <pattern>`")
                return
            
            if add_fake_name(ctx.guild.id, pattern):
                await ctx.send(f"Added fake name pattern: `{pattern}`")
            else:
                await ctx.send(f"Pattern `{pattern}` is already in the list.")
        
        elif action == "remove":
            require_manage_guild(ctx)
            if not pattern:
                await ctx.send("Please provide a pattern to remove. Usage: `!fakename remove <pattern>`")
                return
            
            if remove_fake_name(ctx.guild.id, pattern):
                await ctx.send(f"Removed fake name pattern: `{pattern}`")
            else:
                await ctx.send(f"Pattern `{pattern}` not found in the list.")
        
        else:
            await ctx.send("Invalid action. Use `add`, `remove`, or `list`.")

    @commands.hybrid_command(name="a1mon", extras={"ephemeral": True})
    @commands.guild_only()
    @app_commands.describe(action="add, remove, or list", keyword="Keyword (* wildcards) to add or remove")
    @app_commands.choices(action=LIST_ACTIONS)
    async def a1_monitor_command(self, ctx, action: Optional[str] = None, *, keyword: Optional[str] = None):
        """Manage A1 keyword monitoring. Usage: !a1mon [add/remove/list] [keyword]"""
        
        if action is None:
            await ctx.send("Usage: `!a1mon add <keyword>`, `!a1mon remove <keyword>`, or `!a1mon list`")
            return
        
        action = action.lower()
        
        if action == "list":
            keywords = load_a1_monitor(ctx.guild.id)
            if not keywords:
                await ctx.send("No A1 keywords are currently being monitored.")
                return
            
            pages = paginate_lines([f"• `{kw}`" for kw in keywords],
                                   title=f"A1 Monitor - Active Keywords ({len(keywords)})",
                                   per_page=25, color=discord.Color.blue(),
                                   footer="Monitoring ATIS text, remarks, and routes")
            await send_paginated(ctx, pages)
        
        elif action == "add":
            require_manage_guild(ctx)
            if not keyword:
                await ctx.send("Please provide a keyword to monitor. Usage: `!a1mon add <keyword>`")
                return
            
            keywords = load_a1_monitor(ctx.guild.id)
            if keyword in keywords:
                await ctx.send(f"Keyword `{keyword}` is already being monitored.")
                return
            
            keywords.append(keyword)
            save_a1_monitor(ctx.guild.id, keywords)
            await ctx.send(f"Now monitoring keyword: `{keyword}` (supports * wildcard)")
        
        elif action == "remove":
            require_manage_guild(ctx)
            if not keyword:
                await ctx.send("Please provide a keyword to remove. Usage: `!a1mon remove <keyword>`")
                return
            
            keywords = load_a1_monitor(ctx.guild.id)
            if keyword not in keywords:
                await ctx.send(f"Keyword `{keyword}` is not being monitored.")
                return
            
            keywords.remove(keyword)
            save_a1_monitor(ctx.guild.id, keywords)
            await ctx.send(f"Stopped monitoring keyword: `{keyword}`")
        
        else:
            await ctx.send("Invalid action. Use `add`, `remove`, or `list`.")

    @commands.hybrid_command(name="a4mon", extras={"ephemeral": True})
    @commands.guild_only()
    @app_commands.describe(action="on, off, or status (default: status)")
    @app_commands.choices(action=TOGGLE_CHOICES)
    async def a4_monitor_command(self, ctx, action: Optional[str] = None):
        """Toggle A4 violation alerts. Usage: !a4mon [on|off|status] (mute/unmute also work)"""
        coc_loop = self.bot.get_cog("CocMonitorLoop")
        
        if not coc_loop:
            await ctx.send("CoC monitor loop is not loaded.")
            return
        
        toggle = parse_toggle(action)
        if toggle == "status":
            status = "off (muted)" if coc_loop.a4_muted(ctx.guild.id) else "on"
            await ctx.send(f"A4 violation alerts are currently **{status}** in this server.")
            return

        if toggle == "off":
            require_manage_guild(ctx)
            save_a4_muted(ctx.guild.id, True)
            await ctx.send("A4 violation alerts are now **off** (muted). Use `!a4mon on` to re-enable.")
        elif toggle == "on":
            require_manage_guild(ctx)
            save_a4_muted(ctx.guild.id, False)
            await ctx.send("A4 violation alerts are now **on**.")
        else:
            await ctx.send("Invalid option. Use `!a4mon on`, `!a4mon off`, or `!a4mon status`.")

    @commands.hybrid_command(name="a9mon", extras={"ephemeral": True})
    @commands.guild_only()
    @app_commands.describe(action="add, remove, or list", keyword="Keyword (* wildcards) to add or remove")
    @app_commands.choices(action=LIST_ACTIONS)
    async def a9_monitor_command(self, ctx, action: Optional[str] = None, *, keyword: Optional[str] = None):
        """Manage A9 keyword monitoring. Usage: !a9mon [add/remove/list] [keyword]"""
        
        if action is None:
            await ctx.send("Usage: `!a9mon add <keyword>`, `!a9mon remove <keyword>`, or `!a9mon list`")
            return
        
        action = action.lower()
        
        if action == "list":
            keywords = load_a9_monitor(ctx.guild.id)
            if not keywords:
                await ctx.send("No A9 keywords are currently being monitored.")
                return
            
            pages = paginate_lines([f"• `{kw}`" for kw in keywords],
                                   title=f"A9 Monitor - Active Keywords ({len(keywords)})",
                                   per_page=25, color=discord.Color.purple(),
                                   footer="Monitoring ATIS text, remarks, and routes")
            await send_paginated(ctx, pages)
        
        elif action == "add":
            require_manage_guild(ctx)
            if not keyword:
                await ctx.send("Please provide a keyword to monitor. Usage: `!a9mon add <keyword>`")
                return
            
            keywords = load_a9_monitor(ctx.guild.id)
            if keyword in keywords:
                await ctx.send(f"Keyword `{keyword}` is already being monitored.")
                return
            
            keywords.append(keyword)
            save_a9_monitor(ctx.guild.id, keywords)
            await ctx.send(f"Now monitoring keyword: `{keyword}` (supports * wildcard)")
        
        elif action == "remove":
            require_manage_guild(ctx)
            if not keyword:
                await ctx.send("Please provide a keyword to remove. Usage: `!a9mon remove <keyword>`")
                return
            
            keywords = load_a9_monitor(ctx.guild.id)
            if keyword not in keywords:
                await ctx.send(f"Keyword `{keyword}` is not being monitored.")
                return
            
            keywords.remove(keyword)
            save_a9_monitor(ctx.guild.id, keywords)
            await ctx.send(f"Stopped monitoring keyword: `{keyword}`")
        
        else:
            await ctx.send("Invalid action. Use `add`, `remove`, or `list`.")

    async def check_a4_violations(self, guild_id, data):
        """
        Check for VATSIM CoC A4(b) name convention violations
        
        A4(b) - Account holders shall connect using only:
        1. Their real, registered name (e.g., Joseph Smith, Joseph S.)
        2. Appropriate shortening of given name + surname (e.g., Joe Smith, Joe S.)
        3. Their real given name (e.g., Joseph)
        4. Appropriate shortening of given name (e.g., Joe)
        5. Their VATSIM CID number
        """
        violations = []
        
        # Load this guild's fake-name patterns
        fake_names = load_fake_names(guild_id)
        
        # Check all pilots
        for pilot in data.get("pilots", []):
            result = self._check_user_name(pilot, "Pilot", fake_names)
            if result:
                violations.append(result)
        
        # Check all controllers
        for controller in data.get("controllers", []):
            result = self._check_user_name(controller, "Controller", fake_names)
            if result:
                violations.append(result)
        
        return violations

    def _check_user_name(self, user_data, user_type, fake_names):
        """Check a single user's name for violations"""
        name_raw = user_data.get("name", "").strip()
        cid = user_data.get("cid")
        callsign = user_data.get("callsign", "N/A")
        
        # Clean up the name by removing allowed suffixes
        name = name_raw
        
        # Remove home airports at the end (3-4 char alphanumeric codes like NC0, W00, KW91, etc.)
        # This handles cases where people put their home airport after their name
        name = re.sub(r'\s+[A-Z0-9]{3,4}$', '', name).strip()
        
        # If name became empty after cleaning, use original
        if not name:
            name = name_raw
        
        # Check if the cleaned name is just the CID (allowed by CoC)
        # Also allow CID with home airport suffix (e.g., "123456 KW91")
        cid_str = str(cid)
        is_cid_only = (name == cid_str) or re.match(f'^{re.escape(cid_str)}\\s+[A-Z0-9]{{3,4}}$', name_raw)
        
        violation_reasons = []
        
        # Check if name contains numbers
        if re.search(r'\d', name):
            # If name contains numbers, check if it includes their CID
            cid_str = str(cid)
            if cid_str not in name:
                # Numbers present but CID not found - violation
                violation_reasons.append(f"Contains numbers but CID {cid} not found in name")
        
        # Check for special characters (excluding apostrophe ', hyphen -, period ., comma ,, parentheses, underscore _, and question mark ?)
        if re.search(r'[!@#$%^&*+=\[\]{};:<>/\\|`~]', name):
            violation_reasons.append("Contains invalid special characters")
        
        # Check for commas - should not be flagged as violation
        # Commas are allowed in names
        
        # Check fake name patterns with wildcard support
        for pattern in fake_names:
            # Convert wildcard pattern to regex
            regex_pattern = pattern.replace('*', '.*')
            regex_pattern = f'^{regex_pattern}$'
            
            if re.match(regex_pattern, name, re.IGNORECASE):
                violation_reasons.append(f"Matches fake name pattern: {pattern}")
                break
        
        # Check for very short names (less than 2 characters)
        if len(name) < 2:
            violation_reasons.append("Name too short (less than 2 characters)")
        
        # Check for repeated characters (e.g., "AAAA", "XXXX")
        # Allow apostrophes, hyphens, and commas in the check
        # Skip this check if the name is just the CID (allowed by CoC)
        if not is_cid_only:
            clean_name = name.replace(" ", "").replace("'", "").replace("-", "").replace(",", "")
            if len(set(clean_name)) <= 2 and len(clean_name) > 3:
                violation_reasons.append("Repeated characters")
        
        if violation_reasons:
            # "Type" says what the connection really is: the controllers
            # list also holds observers and supervisors.
            result = {
                "name": name,
                "cid": cid,
                "callsign": callsign,
                "type": kind_label(user_data, "pilot" if user_type == "Pilot" else "controller",
                                   emoji=True),
                "reasons": violation_reasons,
            }
            
            # Add type-specific data
            if user_type == "Pilot":
                result["lat"] = user_data.get("latitude")
                result["lon"] = user_data.get("longitude")
            elif user_type == "Controller":
                result["frequency"] = user_data.get("frequency")
            
            return result
        
        return None

    async def send_a4_violation_embeds(self, channel, violations):
        """Send A4 violation reports in paginated embeds"""
        max_fields_per_embed = 25
        
        # CoC A4(b) rule text
        rule_text = (
            "**VATSIM Code of Conduct A4(b)**: Account holders shall connect using only:\n"
            "1. Their real, registered name (e.g., Joseph Smith)\n"
            "2. Appropriate shortening of given name + surname (e.g., Joe Smith)\n"
            "3. Their real given name (e.g., Joseph)\n"
            "4. Appropriate shortening of given name (e.g., Joe)\n"
            "5. Their VATSIM CID number"
        )
        
        for i in range(0, len(violations), max_fields_per_embed):
            chunk = violations[i:i + max_fields_per_embed]
            page_num = (i // max_fields_per_embed) + 1
            total_pages = (len(violations) + max_fields_per_embed - 1) // max_fields_per_embed
            
            if total_pages > 1:
                title = f"Suspected CoC A4 Violations (Page {page_num}/{total_pages})"
            else:
                title = f"Suspected CoC A4 Violations ({len(violations)} found)"
            
            embed = discord.Embed(
                title=title,
                description=rule_text if page_num == 1 else None,
                color=discord.Color.orange(),
                timestamp=utcnow()
            )
            
            for v in chunk:
                field_value = (
                    f"**CID:** {v['cid']}\n"
                    f"**Callsign:** {v['callsign']}\n"
                    f"**Type:** {v['type']}\n"
                    f"**Issues:** {', '.join(v['reasons'])}"
                )
                
                if v.get('frequency'):
                    field_value += f"\n**Frequency:** {v['frequency']}"
                
                embed.add_field(
                    name=f"{v['name']}",
                    value=field_value,
                    inline=False
                )
            
            embed.set_footer(text="These are suspected violations and may include false positives. Manual review recommended.")
            
            await channel.send(embed=embed)


async def setup(bot):
    await bot.add_cog(CocMonitor(bot))
