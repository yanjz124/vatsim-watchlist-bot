import logging
import re
from urllib.parse import urlencode

import aiohttp
import discord
from bs4 import BeautifulSoup
from discord import app_commands
from discord.ext import commands, tasks

from utils import require_manage_guild, get_session, keep_alive, paginate_lines, send_paginated

log = logging.getLogger(__name__)

STOP_WORDS = ("STOP", "OFF", "END", "CANCEL")
SOURCE_URL = "https://www.fly.faa.gov/restrictions/restrictions"
# Embeds per monitor message (Discord allows 10).
MAX_EMBEDS_PER_MESSAGE = 10


def format_restriction(row):
    """One phone-friendly line for a parsed restriction row:

        **8/1400–2200Z** · ZDC→ZNY · 20 MIT ...

    `row` is (key, daytime, compact[, info]); without `info` (older callers)
    it falls back to "**daytime** · compact", which carries the same text.
    """
    info = row[3] if len(row) > 3 and isinstance(row[3], dict) else None
    if not info:
        _key, daytime, compact = row[:3]
        return f"**{daytime}** · {discord.utils.escape_markdown(compact or 'N/A')}"

    day, start, stop = info.get("day"), info.get("start"), info.get("stop")
    if start and stop:
        when = f"{start}–{stop}Z"
    elif start:
        when = f"{start}Z"
    else:
        when = info.get("raw_start") or "?"
    if day:
        when = f"{day}/{when}"
    req, prov = info.get("req") or "?", info.get("prov") or "?"
    text = discord.utils.escape_markdown(info.get("restriction") or "N/A")
    return f"**{when}** · {req}→{prov} · {text}"


def source_url(req, prov):
    return f"{SOURCE_URL}?{urlencode({'reqFac': req, 'provFac': prov})}"


def restriction_embeds(rows, title, footer=None):
    """Embeds of formatted restriction lines, split to fit."""
    return paginate_lines(
        [format_restriction(r) for r in rows], title=title, per_page=15,
        color=discord.Color.dark_orange(), footer=footer,
        empty="No restrictions.",
    )


async def _faaresmon_requesting_autocomplete(interaction, current: str):
    """Offer STOP (and ALL) in the slash UI; any facility code still works."""
    options = [
        app_commands.Choice(name="STOP (stop this channel's monitor)", value="STOP"),
        app_commands.Choice(name="ALL (every requesting facility)", value="ALL"),
    ]
    cur = (current or "").upper()
    out = [o for o in options if o.value.startswith(cur)]
    if cur and cur not in ("STOP", "ALL"):
        out.insert(0, app_commands.Choice(name=cur, value=cur))
    return out[:25]


class FAARestrictions(commands.Cog):
    """FAA restrictions fetch and per-minute monitor.

    Commands:
      - `!faares [REQUESTING] [PROVIDING]` : one-shot fetch
      - `!faaresmon [REQUESTING] [PROVIDING]` : start monitor (or `!faaresmon STOP` to stop)
    """

    def __init__(self, bot):
        self.bot = bot
        keep_alive(self._faa_monitor_loop, "FAA restrictions monitor")

        # monitor state, one monitor per scope (a server, or a DM channel):
        # {key: {"filters": (req, prov), "seen": set(), "channel_id": int}}
        # One shared loop serves them all; it runs only while any exist.
        self._monitors = {}
        # True between cancelling the loop and its task finishing, so a start
        # in that window restarts it instead of being lost.
        self._loop_cancel_pending = False

    @staticmethod
    def _monitor_key(ctx):
        """Scope key for a monitor: the server id, or ("dm", channel id)."""
        if ctx.guild is not None:
            return ctx.guild.id
        return ("dm", ctx.channel.id)

    async def cog_unload(self):
        try:
            if getattr(self, "_faa_monitor_loop", None) and self._faa_monitor_loop.is_running():
                self._faa_monitor_loop.cancel()
        except Exception:
            pass

    async def _get_parsed_rows(self, req: str, prov: str):
        """Fetch FAA restrictions page.

        Returns a list of (key, daytime, compact, info): `key` identifies the
        row for change detection, `daytime`/`compact` are the old one-line
        summary, and `info` holds the parts (day, start, stop, req, prov,
        restriction) the embed lines are built from.
        """
        query_url = f"https://www.fly.faa.gov/restrictions/restrictions?reqFac={req}&provFac={prov}"

        session = get_session()
        async with session.get(query_url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"unexpected status {resp.status}")
            text = await resp.text()

        soup = BeautifulSoup(text, "html.parser")

        # Find the table that contains the restriction headers
        target_table = None
        for table in soup.find_all("table"):
            headers = [th.get_text(strip=True).upper() for th in table.find_all("th")]
            if set(["REQUESTING", "PROVIDING", "RESTRICTION", "START TIME", "STOP TIME"]).issubset(set(headers)):
                target_table = table
                break

        rows = []
        if target_table:
            for tr in target_table.find_all("tr"):
                tds = tr.find_all("td")
                if len(tds) >= 5:
                    r = [td.get_text(" ", strip=True) for td in tds[:5]]
                    rows.append(r)
        else:
            # Fallback: look for tr with 5 tds anywhere
            for tr in soup.find_all("tr"):
                tds = tr.find_all("td")
                if len(tds) >= 5:
                    r = [td.get_text(" ", strip=True) for td in tds[:5]]
                    rows.append(r)

        parsed_rows = []
        for r_row in rows:
            try:
                r_req, r_prov, r_restr, r_start, r_stop = r_row[:5]
            except Exception:
                continue
            if req != "ALL" and r_req.upper() != req:
                continue
            if prov != "ALL" and r_prov.upper() != prov:
                continue

            # parse start/stop time to extract day and HHMM
            start_hm = ""
            stop_hm = ""
            daynum = ""
            try:
                from datetime import datetime as _dt

                sdt = _dt.strptime(r_start, "%m/%d/%Y %H%M")
                edt = _dt.strptime(r_stop, "%m/%d/%Y %H%M")
                start_hm = sdt.strftime("%H%M")
                stop_hm = edt.strftime("%H%M")
                daynum = str(sdt.day)
            except Exception:
                parts = r_start.split()
                if len(parts) >= 2:
                    daynum = parts[0].split("/")[-1]
                    start_hm = parts[1]
                else:
                    daynum = "?"
                    start_hm = r_start

            daytime = f"{daynum}/{start_hm}"

            compact = r_restr or ""
            has_time = bool(re.search(r"\b\d{3,4}-\d{3,4}\b", compact))

            prov_tokens = re.split(r"[,/\s]+", (r_prov or ""))
            has_provider = False
            for tok in prov_tokens:
                if not tok:
                    continue
                pattern_word = rf"\b{re.escape(tok)}\b"
                pattern_colon = rf"{re.escape(tok)}:"
                if re.search(pattern_word, compact) or re.search(pattern_colon, compact):
                    has_provider = True
                    break

            parts = [compact]
            if start_hm and stop_hm and not has_time:
                parts.append(f"{start_hm}-{stop_hm}")
            if r_prov and not has_provider:
                parts.append(r_prov)

            compact = " ".join(p for p in parts if p).strip()

            key = f"{r_req}|{r_prov}|{r_restr}|{r_start}|{r_stop}"
            info = {
                "day": daynum if daynum != "?" else "",
                "start": start_hm,
                "stop": stop_hm,
                "raw_start": r_start,
                "req": r_req,
                "prov": r_prov,
                "restriction": r_restr,
            }
            parsed_rows.append((key, daytime, compact, info))

        return parsed_rows

    @commands.hybrid_command(name="faares")
    @app_commands.describe(requesting="Requesting facility, e.g. ZDC (default ALL)",
                           providing="Providing facility, e.g. PCT (default ALL)")
    async def faares(self, ctx, requesting: str = "ALL", providing: str = "ALL"):
        """Fetch FAA restrictions (compact output)."""
        req = requesting.upper()
        prov = providing.upper()

        try:
            parsed = await self._get_parsed_rows(req, prov)
        except Exception as e:
            await ctx.send(f"FAA restrictions: error fetching page: {e}")
            return

        if not parsed:
            await ctx.send(f"No FAA restrictions found for Requesting={req} Providing={prov}.")
            return

        pages = restriction_embeds(
            parsed, title=f"FAA restrictions · {req} → {prov} ({len(parsed)})",
            footer="Source: fly.faa.gov",
        )
        for page in pages:
            page.url = source_url(req, prov)
        await send_paginated(ctx, pages)

    @tasks.loop(minutes=1)
    async def _faa_monitor_loop(self):
        if not self._monitors:
            # Nothing left to watch (e.g. stopped right after a restart).
            self._faa_monitor_loop.stop()
            return

        # Fetch each distinct filter pair once per tick.
        results = {}
        for filters in {m["filters"] for m in self._monitors.values()}:
            try:
                results[filters] = await self._get_parsed_rows(*filters)
            except Exception as e:
                log.warning("FAA restrictions fetch error for %s: %r", filters, e)

        # Snapshot: a monitor may be stopped while we await a send.
        for key, mon in list(self._monitors.items()):
            parsed = results.get(mon["filters"])
            if parsed is None:
                continue

            new_rows = []
            for row in parsed:
                row_key = row[0]
                if row_key in mon["seen"]:
                    continue
                mon["seen"].add(row_key)
                new_rows.append(row)

            if not new_rows:
                continue

            channel = self.bot.get_channel(mon["channel_id"])
            if not channel:
                continue
            req, prov = mon["filters"]
            embeds = restriction_embeds(
                new_rows, title=f"New FAA restrictions · {req} → {prov} ({len(new_rows)})",
                footer="Source: fly.faa.gov",
            )
            for embed in embeds:
                embed.url = source_url(req, prov)
            for i in range(0, len(embeds), MAX_EMBEDS_PER_MESSAGE):
                try:
                    await channel.send(embeds=embeds[i:i + MAX_EMBEDS_PER_MESSAGE])
                except Exception as e:
                    log.warning("FAA restrictions send error (%s): %s", key, e)

    def _stop_loop_if_idle(self):
        if not self._monitors and self._faa_monitor_loop.is_running():
            self._faa_monitor_loop.cancel()
            self._loop_cancel_pending = True

    def _ensure_loop_running(self):
        loop = self._faa_monitor_loop
        if not loop.is_running():
            loop.start()
        elif self._loop_cancel_pending:
            # Cancelled but not finished yet: start again once it is.
            loop.restart()
        self._loop_cancel_pending = False

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        if self._monitors.pop(guild.id, None) is not None:
            self._stop_loop_if_idle()

    @commands.hybrid_command(name="faaresmon", extras={"ephemeral": True})
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(requesting="Requesting facility (default ALL), or STOP to stop the monitor",
                           providing="Providing facility (default ALL)")
    @app_commands.autocomplete(requesting=_faaresmon_requesting_autocomplete)
    async def faaresmon(self, ctx, requesting: str = "ALL", providing: str = "ALL"):
        """Start/stop a per-minute FAA restrictions monitor.

        Usage:
          `!faaresmon` -> start monitor ALL/ALL
          `!faaresmon ZDC PCT` -> start monitor requesting ZDC, providing PCT
          `!faaresmon STOP` -> stop monitor
        """
        # Starting or stopping posts into a channel on the server's behalf, so
        # in a server it takes Manage Server. A DM monitor only ever posts to
        # the invoker's own DM, so DMs stay open.
        require_manage_guild(ctx, allow_dm=True)

        key = self._monitor_key(ctx)

        # stop case: the stop word on its own, nothing in `providing`
        if (requesting.upper() in STOP_WORDS
                and providing.upper() == "ALL"):
            if self._monitors.pop(key, None) is not None:
                self._stop_loop_if_idle()
                await ctx.send("FAA restrictions monitor stopped.")
            else:
                await ctx.send("No FAA restrictions monitor is running.")
            return

        req = requesting.upper()
        prov = providing.upper()

        if key in self._monitors:
            await ctx.send("A FAA restrictions monitor is already running. Stop it first with `!faaresmon STOP`.")
            return

        try:
            parsed = await self._get_parsed_rows(req, prov)
        except Exception as e:
            await ctx.send(f"Failed to start monitor: {e}")
            return

        # Re-check: another start in this scope may have finished during the fetch.
        if key in self._monitors:
            await ctx.send("A FAA restrictions monitor is already running. Stop it first with `!faaresmon STOP`.")
            return

        self._monitors[key] = {
            "filters": (req, prov),
            "seen": {row[0] for row in parsed},
            "channel_id": ctx.channel.id,
        }
        self._ensure_loop_running()
        await ctx.send(f"FAA restrictions monitor started for Requesting={req} Providing={prov}. Checking every minute.")


async def setup(bot):
    await bot.add_cog(FAARestrictions(bot))

