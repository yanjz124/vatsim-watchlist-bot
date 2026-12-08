import logging
import os
import json
import hashlib
from urllib.parse import urljoin

import aiohttp
from bs4 import BeautifulSoup
from typing import Optional
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import (
    iter_feed_channels,
    is_feed_enabled,
    try_set_feed_enabled,
    NEED_ALERT_CHANNEL,
    get_session,
    keep_alive,
    choices,
)
from utils.data_manager import DATA_DIR, load_json, save_json

log = logging.getLogger(__name__)


SEEN_FILENAME = "seen_faa.json"
# Where this file lived before it went through data_manager: next to the
# code, at <core>/data. That is the same place as DATA_DIR for a standalone
# install, but under a deployment that vendors core as a submodule and sets
# BOT_DATA_DIR it is a different directory, so read it once from there.
LEGACY_SEEN_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", SEEN_FILENAME)
BASE_URL = "https://www.fly.faa.gov"
LIST_URL = "https://www.fly.faa.gov/adv/adv_spt"


def _clip(text, limit):
    text = str(text or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _load_seen():
    new_path = os.path.join(DATA_DIR, SEEN_FILENAME)
    if (not os.path.exists(new_path)
            and os.path.exists(LEGACY_SEEN_FILE)
            and os.path.abspath(LEGACY_SEEN_FILE) != os.path.abspath(new_path)):
        try:
            with open(LEGACY_SEEN_FILE, "r", encoding="utf-8") as f:
                legacy = json.load(f)
            if isinstance(legacy, list):
                save_json(SEEN_FILENAME, legacy)
                log.info("migrated %d seen advisories from %s to %s",
                         len(legacy), LEGACY_SEEN_FILE, new_path)
                return set(legacy)
        except Exception as e:
            log.warning("couldn't migrate %s: %s", LEGACY_SEEN_FILE, e)

    data = load_json(SEEN_FILENAME)
    # Stored as a JSON list; load_json answers {} for a missing file.
    return set(data) if isinstance(data, list) else set()


def _save_seen(seen):
    save_json(SEEN_FILENAME, sorted(seen))


class FAAAdvMonitor(commands.Cog):
    """Poll the FAA adv_spt page and post new advisories to a Discord channel.

    - Poll interval: 10 minutes
    - Persists seen advisory IDs to `data/seen_faa.json`
    """

    def __init__(self, bot):
        self.bot = bot
        self.seen = _load_seen()
        keep_alive(self.faa_loop, "FAA advisory monitor")
        self.faa_loop.start()

    async def cog_unload(self):
        self.faa_loop.cancel()

    def _targets(self):
        """Guilds subscribed to the FAA feed. Advisory dedup (self.seen) is
        deliberately global: the upstream feed is the same for everyone, so a
        guild that subscribes later starts from the current advisories rather
        than replaying a backlog."""
        return list(iter_feed_channels(self.bot, 'faa'))

    @tasks.loop(minutes=10)
    async def faa_loop(self):
        if not self._targets():
            return
        try:
            text = await self._fetch_list_page()
            if text is None:
                return
            await self._process_list_page(text)
        except Exception:
            # Parsing or dispatch failed; log it and try again next cycle
            # rather than letting the loop die.
            log.exception("FAA monitor cycle failed")

    async def _fetch_list_page(self):
        """The adv_spt page as text, or None (logged) on any failure."""
        try:
            session = get_session()
            async with session.get(LIST_URL, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status != 200:
                    log.warning("FAA monitor: unexpected status %s", resp.status)
                    return None
                return await resp.text()
        except Exception as e:
            log.warning("FAA monitor: error fetching list page: %r", e)
            return None

    async def _process_list_page(self, text):
        soup = BeautifulSoup(text, "html.parser")

        # Try to find anchors first
        anchors = [a for a in soup.find_all("a", href=True) if "/adv/" in a["href"]]

        if anchors:
            new_items = []
            for a in anchors:
                href = a["href"].strip()
                title = (a.get_text() or "").strip()
                full_url = urljoin(BASE_URL, href)
                digest = hashlib.sha256(f"{full_url}|{title}".encode("utf-8")).hexdigest()
                if digest in self.seen:
                    continue
                self.seen.add(digest)
                new_items.append({"title": title or full_url, "url": full_url})

            if not new_items:
                return

            _save_seen(self.seen)

            embeds = []
            for item in new_items:
                # The advisory's own title is the link; no raw-URL field.
                embed = discord.Embed(
                    title=_clip(item["title"], 256),
                    url=item["url"],
                    description="New FAA advisory / special publication",
                    color=discord.Color.blue(),
                    timestamp=discord.utils.utcnow()
                )
                embed.set_footer(text="Source: fly.faa.gov")
                embeds.append(embed)
        else:
            # Fallback to raw text parsing
            body_text = soup.get_text(separator="\n")
            sections = self._parse_faa_text(body_text)
            full_digest = hashlib.sha256(body_text.encode("utf-8")).hexdigest()
            if full_digest in self.seen:
                return
            self.seen.add(full_digest)
            _save_seen(self.seen)
            embeds = self._create_embeds_from_sections(sections)

        for guild_id, channel in self._targets():
            for embed in embeds:
                try:
                    await channel.send(embed=embed)
                except Exception as e:
                    log.warning("FAA monitor: failed to send embed to guild %s: %s", guild_id, e)

    @commands.hybrid_group(name="faaadv", invoke_without_command=True,
                           case_insensitive=True, fallback="show")
    @app_commands.describe(mode="all (default) posts the current advisory; new posts it only if not seen before",
                           limit="Unused; kept for compatibility")
    @app_commands.choices(mode=choices("all", "new"))
    async def faaadv(self, ctx, mode: Optional[str] = None, limit: int = 5):
        """Fetch FAA advisories and post them as embeds.

        Usage: `!faaadv` — post the current advisories
               `!faaadv new` — post only if not seen before, and mark them seen
               `!faaadv on` / `!faaadv off` / `!faaadv status` — this
               server's FAA auto-posting (same switch as `/feeds faa`;
               mute/unmute still work)
        """
        try:
            session = get_session()
            async with session.get(LIST_URL, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status != 200:
                    await ctx.send(f"FAA monitor: unexpected status {resp.status}")
                    return
                text = await resp.text()
        except Exception as e:
            await ctx.send(f"FAA monitor: error fetching list page: {e}")
            return

        soup = BeautifulSoup(text, "html.parser")
        body_text = soup.get_text(separator="\n")
        sections = self._parse_faa_text(body_text)
        full_digest = hashlib.sha256(body_text.encode("utf-8")).hexdigest()

        new_only = (mode or "").lower() == "new"
        if new_only and full_digest in self.seen:
            await ctx.send("No new FAA advisories.")
            return

        embeds = self._create_embeds_from_sections(sections)
        if not embeds:
            await ctx.send("No FAA advisories found.")
            return

        for embed in embeds:
            try:
                await ctx.send(embed=embed)
            except Exception as e:
                log.warning("faaadv: embed send failed: %s", e)
                await ctx.send(f"Failed to send embed: {e}")

        if new_only:
            self.seen.add(full_digest)
            _save_seen(self.seen)

    async def _set_faa_feed(self, ctx, enabled):
        prefix = "/" if ctx.interaction else "!"
        if not try_set_feed_enabled(ctx.guild.id, 'faa', enabled):
            await ctx.send(NEED_ALERT_CHANNEL.format(prefix=prefix), ephemeral=True)
            return
        if enabled:
            await ctx.send("FAA advisory auto-posting is now **on** in this server.",
                           ephemeral=True)
        else:
            await ctx.send("FAA advisory auto-posting is now **off** in this server. "
                           f"Use `{prefix}faaadv on` to re-enable.", ephemeral=True)

    @faaadv.command(name="off", aliases=["mute", "disable"], extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def faaadv_mute(self, ctx):
        """Stop FAA advisory auto-posting in this server."""
        await self._set_faa_feed(ctx, False)

    @faaadv.command(name="on", aliases=["unmute", "enable"], extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def faaadv_unmute(self, ctx):
        """Resume FAA advisory auto-posting in this server."""
        await self._set_faa_feed(ctx, True)

    @faaadv.command(name="status", extras={"ephemeral": True})
    @commands.guild_only()
    async def faaadv_status(self, ctx):
        """Show whether FAA advisories auto-post in this server."""
        status = "on" if is_feed_enabled(ctx.guild.id, 'faa') else "off"
        await ctx.send(f"FAA advisory auto-posting is currently **{status}** in this server.",
                       ephemeral=True)

    def _parse_faa_text(self, text):
        # Known section headers
        headers = [
            "EVENT TIME:",
            "STAFFING TRIGGER(S):",
            "TERMINAL CONSTRAINTS:",
            "TERMINAL ACTIVE:",
            "TERMINAL PLANNED:",
            "EN ROUTE CONSTRAINTS:",
            "EN ROUTE ACTIVE:",
            "EN ROUTE PLANNED:",
            "CDRS/SWAP/CAPPING/TUNNELING/HOTLINE/DIVERSION RECOVERY:",
            "RUNWAY/EQUIPMENT/POSSIBLE SYSTEM IMPACT REPORTS (SIRs):",
            "AIRSPACE FLOW PROGRAM(S) ACTIVE:",
            "AIRSPACE FLOW PROGRAM(S) PLANNED:",
            "PLANNED LAUNCH/REENTRY:",
            "FLIGHT CHECK(S):",
            "VIP MOVEMENT(S):",
            "NEXT PLANNING WEBINAR:"
        ]
        
        sections = []
        lines = text.splitlines()
        current_header = None
        current_content = []
        
        for line in lines:
            line = line.strip()
            if not line:
                continue
            # Check if line is a header
            if any(line.startswith(h) for h in headers):
                # Save previous section
                if current_header:
                    content = "\n".join(current_content).strip()
                    if content:
                        sections.append((current_header, content))
                # Start new section
                current_header = line
                current_content = []
            else:
                if current_header:
                    current_content.append(line)
        
        # Last section
        if current_header:
            content = "\n".join(current_content).strip()
            if content:
                sections.append((current_header, content))
        
        return sections

    def _create_embeds_from_sections(self, sections):
        embeds = []
        embed = discord.Embed(
            title="FAA: Current Operations Plan Advisory",
            url=LIST_URL,
            color=discord.Color.blue(),
            timestamp=discord.utils.utcnow()
        )
        embed.set_footer(text="Source: fly.faa.gov/adv/adv_spt")
        
        for header, content in sections:
            # Clean header
            field_name = header.rstrip(":")
            field_value = content[:1020] + ("..." if len(content) > 1020 else "")
            
            # Check if adding this field would exceed embed limits
            # Roughly: title + desc + fields
            # If current embed has too many chars, start new
            current_chars = len(str(embed.title or "")) + len(str(embed.description or "")) + sum(len(str(f.name)) + len(str(f.value)) for f in embed.fields)
            if current_chars + len(field_name) + len(field_value) > 5500 or len(embed.fields) >= 20:
                embeds.append(embed)
                embed = discord.Embed(
                    title="FAA: Current Operations Plan Advisory (continued)",
                    url=LIST_URL,
                    color=discord.Color.blue(),
                    timestamp=discord.utils.utcnow()
                )
                embed.set_footer(text="Source: fly.faa.gov/adv/adv_spt")
            
            embed.add_field(name=field_name, value=field_value, inline=False)
        
        if embed.fields:
            embeds.append(embed)
        
        return embeds


async def setup(bot):
    await bot.add_cog(FAAAdvMonitor(bot))
