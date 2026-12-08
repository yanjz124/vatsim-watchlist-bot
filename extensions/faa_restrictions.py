import logging
import textwrap
import re

import aiohttp
from bs4 import BeautifulSoup
from discord import app_commands
from discord.ext import commands, tasks

from utils import require_manage_guild, get_session, keep_alive

log = logging.getLogger(__name__)

STOP_WORDS = ("STOP", "OFF", "END", "CANCEL")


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
        """Fetch FAA restrictions page and return list of (key, daytime, compact)."""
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
            parsed_rows.append((key, daytime, compact))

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

        daytime_list = [day for _k, day, _c in parsed]
        date_w = max((len(d) for d in daytime_list), default=7)
        date_w = max(date_w, len("DATE/TIME"))
        total_target = 160
        rest_w = max(40, total_target - (date_w + 4))

        lines = []
        cont_prefix = " " * (date_w + 4)
        for _k, daytime, compact in parsed:
            wrapped = textwrap.wrap(compact, rest_w) or ["N/A"]
            left = f"{daytime:<{date_w}}"
            first = f"{left}{' ' * 4}{wrapped[0].strip()}"
            lines.append(first)
            for cont in wrapped[1:]:
                lines.append(f"{cont_prefix}{cont.strip()}")

        def _chunks_from_lines(all_lines, limit=1990):
            chunk = []
            size = 0
            for ln in all_lines:
                ln_len = len(ln) + 1
                if size + ln_len > limit and chunk:
                    yield "\n".join(chunk)
                    chunk = [ln]
                    size = ln_len
                else:
                    chunk.append(ln)
                    size += ln_len
            if chunk:
                yield "\n".join(chunk)

        for part in _chunks_from_lines(lines, limit=1900):
            await ctx.send(f"```{part}```")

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

        def _chunks_from_lines(all_lines, limit=1990):
            chunk = []
            size = 0
            for ln in all_lines:
                ln_len = len(ln) + 1
                if size + ln_len > limit and chunk:
                    yield "\n".join(chunk)
                    chunk = [ln]
                    size = ln_len
                else:
                    chunk.append(ln)
                    size += ln_len
            if chunk:
                yield "\n".join(chunk)

        # Snapshot: a monitor may be stopped while we await a send.
        for key, mon in list(self._monitors.items()):
            parsed = results.get(mon["filters"])
            if parsed is None:
                continue

            new_lines = []
            for row_key, daytime, compact in parsed:
                if row_key in mon["seen"]:
                    continue
                mon["seen"].add(row_key)
                left = f"{daytime:<{max(len(daytime),7)}}"
                new_lines.append(f"{left}{' ' * 4}{compact}")

            if not new_lines:
                continue

            channel = self.bot.get_channel(mon["channel_id"])
            if not channel:
                continue
            for part in _chunks_from_lines(new_lines, limit=1900):
                try:
                    await channel.send(f"```{part}```")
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
            "seen": {row_key for row_key, _, _ in parsed},
            "channel_id": ctx.channel.id,
        }
        self._ensure_loop_running()
        await ctx.send(f"FAA restrictions monitor started for Requesting={req} Providing={prov}. Checking every minute.")


async def setup(bot):
    await bot.add_cog(FAARestrictions(bot))

