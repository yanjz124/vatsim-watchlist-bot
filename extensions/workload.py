# extensions/workload.py

import logging
import math
import asyncio

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.utils import utcnow

from config import atc_rating
from utils.data_manager import (
    load_workload_monitor,
    save_workload_monitor,
    load_workload_stats,
    record_workload_trigger,
    clear_workload_stats,
)
from utils import (iter_feed_channels, require_manage_guild, get_session, keep_alive,
                   parse_toggle, working, paginate_lines, send_paginated, confirm)
from utils.transceivers_cache import get_transceivers_data
from utils.vatsim_datafeed import fetch_vatsim_data

log = logging.getLogger(__name__)

VNAS_CONTROLLERS_URL = "https://live.env.vnas.vatsim.net/data-feed/controllers.json"

# OBS positions are excluded from results entirely.
_EXCLUDED_SUFFIXES = {"OBS"}

# Frequencies excluded from counting/display — every client monitors these
# universally so they inflate workload numbers.  Matched by formatted MHz
# string (e.g. "121.500") rather than exact Hz to catch slight offsets in
# the AFV data (e.g. 121499975 Hz still displays as "121.500").
_IGNORED_FREQ_MHZ: frozenset[str] = frozenset({"121.500", "243.000"})


def _is_ignored_freq(freq_hz: int) -> bool:
    return f"{freq_hz / 1_000_000:.3f}" in _IGNORED_FREQ_MHZ

DEFAULT_THRESHOLD = 15
MONITOR_INTERVAL = 60
ESCALATION_STEP = 5   # update the alert each time count climbs this many above threshold


# ── helpers ───────────────────────────────────────────────────────────────────

def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 3440.065
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _radio_range_nm(height_msl_m: float) -> float:
    """
    VHF line-of-sight horizon from a transceiver's height above MSL.
    Formula: 1.23 * sqrt(height_ft).  Minimum 5 nm to handle near-zero heights.

    The AFV system places CTR transceivers across the whole sector (37–54 sites
    for a typical ARTCC), so even a modest per-transceiver radius naturally tiles
    the entire sector.  GND/TWR have fewer, lower transceivers giving a tighter
    local coverage area — exactly matching real-world jurisdiction.
    """
    h_ft = max(height_msl_m, 0.0) * 3.28084
    return max(5.0, 1.23 * math.sqrt(h_ft))


def _normalize_freq(raw) -> str:
    if raw is None:
        return "N/A"
    try:
        v = float(raw)
        if v > 1_000_000:
            v /= 1_000_000
        return f"{v:.3f}"
    except (ValueError, TypeError):
        return str(raw)


def _suffix(callsign: str) -> str:
    return callsign.rsplit("_", 1)[-1].upper() if "_" in callsign else callsign.upper()


def _is_excluded(callsign: str) -> bool:
    return _suffix(callsign) in _EXCLUDED_SUFFIXES


async def _fetch_vnas_controllers() -> list:
    try:
        session = get_session()
        async with session.get(
            VNAS_CONTROLLERS_URL,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 200:
                return await resp.json()
            log.warning("vNAS feed returned HTTP %s", resp.status)
    except Exception as e:
        log.warning("vNAS fetch error: %r", e)
    return []


# ── core data fetch ───────────────────────────────────────────────────────────

async def fetch_workload_data() -> list:
    """
    Merge vNAS controller list with VATSIM transceivers data.

    Coverage is determined entirely from the AFV transceiver data:
      • Each controller transceiver has a heightMslM value.
      • Radio range = 1.23 * sqrt(heightMslM_ft) per transceiver (VHF horizon).
      • A pilot counts if any of their transceivers is within radio range of
        ANY of the controller's transceivers on the same frequency.
      • CTR controllers have 37–54 distributed transceivers → naturally tiles
        the whole sector.  GND/TWR have 1–6 low-altitude transceivers → tight
        local coverage.  No hardcoded position-type ranges needed.

    Returns list sorted by pilot_count descending:
      [{"callsign": str, "frequency": str, "pilot_count": int}, ...]
    """
    vnas_list, trans_data, vatsim_data = await asyncio.gather(
        _fetch_vnas_controllers(),
        get_transceivers_data(),
        fetch_vatsim_data(),
    )

    if not vnas_list:
        return []

    # Build VATSIM controller lookup: callsign.upper() -> {cid, name, rating}
    vatsim_ctrl_lookup: dict[str, dict] = {}
    if vatsim_data:
        for ctrl in vatsim_data.get("controllers", []):
            cs = ctrl.get("callsign", "").upper()
            vatsim_ctrl_lookup[cs] = {
                "cid": ctrl.get("cid", "N/A"),
                "name": ctrl.get("name", "N/A"),
                "rating": atc_rating.get(ctrl.get("rating", 0), "N/A"),
            }

    # Build lookup: callsign.upper() -> list of {freq_hz, lat, lon, height_m}
    trans_lookup: dict[str, list] = {}
    for entry in trans_data:
        cs = entry.get("callsign", "").upper()
        trans = []
        for t in entry.get("transceivers", []):
            lat = t.get("latDeg")
            lon = t.get("lonDeg")
            freq = t.get("frequency")
            if lat is not None and lon is not None and freq is not None:
                trans.append({
                    "freq_hz": int(freq),
                    "lat": float(lat),
                    "lon": float(lon),
                    "height_m": float(t.get("heightMslM", 0.0)),
                })
        if trans:
            trans_lookup[cs] = trans

    # Feed is {"updatedAt": ..., "controllers": [...]}.
    # Each controller has a "positions" list; each position carries
    # "defaultCallsign", "frequency" (Hz), "isActive".
    # Flatten to a deduplicated list of active {callsign, freq_hz} pairs.
    raw_controllers = vnas_list.get("controllers", []) if isinstance(vnas_list, dict) else vnas_list

    seen_callsigns: set[str] = set()
    active_positions: list[dict] = []
    for ctrl in raw_controllers:
        if isinstance(ctrl, str):
            cs = ctrl.upper().strip()
            if cs and cs not in seen_callsigns:
                seen_callsigns.add(cs)
                active_positions.append({"callsign": cs, "freq_hz": None})
            continue
        for pos in ctrl.get("positions", []):
            if not pos.get("isActive", False):
                continue
            cs = (pos.get("defaultCallsign") or pos.get("callsign") or "").upper().strip()
            if not cs or cs in seen_callsigns:
                continue
            seen_callsigns.add(cs)
            active_positions.append({"callsign": cs, "freq_hz": pos.get("frequency")})

    results = []
    for pos in active_positions:
        callsign = pos["callsign"]
        feed_freq_hz = pos["freq_hz"]

        if _is_excluded(callsign):
            continue

        vinfo = vatsim_ctrl_lookup.get(callsign, {})
        ctrl_trans = trans_lookup.get(callsign)

        if not ctrl_trans:
            # No transceiver data — still list the controller, pilot count unknown
            freq_str = f"{feed_freq_hz / 1_000_000:.3f}" if feed_freq_hz else "N/A"
            results.append({"callsign": callsign, "frequency": freq_str, "pilot_count": 0, **vinfo})
            continue

        # Determine the primary frequency from the vNAS feed.
        # Only count pilots on this frequency for workload — secondary
        # frequencies (cross-coupled, monitoring, guard) are excluded from
        # the pilot count to avoid inflating workload numbers.
        primary_mhz = (
            f"{feed_freq_hz / 1_000_000:.3f}"
            if feed_freq_hz and not _is_ignored_freq(feed_freq_hz)
            else None
        )

        # Collect all non-guard transceiver frequencies for display only.
        all_freqs = {t["freq_hz"] for t in ctrl_trans if not _is_ignored_freq(t["freq_hz"])}

        if not all_freqs and not primary_mhz:
            results.append({"callsign": callsign, "frequency": "N/A", "pilot_count": 0, **vinfo})
            continue

        # Build display string: primary first, then any extras.
        all_mhz_set: set[str] = {f"{f / 1_000_000:.3f}" for f in all_freqs}
        if primary_mhz and primary_mhz in all_mhz_set:
            rest = sorted(all_mhz_set - {primary_mhz})
            freq_str = primary_mhz + (" / " + " / ".join(rest) if rest else "")
        elif primary_mhz:
            freq_str = primary_mhz
        else:
            freq_str = " / ".join(sorted(all_mhz_set))

        # For counting, only use transceivers on the primary frequency.
        # Match by MHz display string to handle slight Hz offsets between
        # transceiver sites (e.g. 121499975 vs 121500000).
        if primary_mhz:
            primary_trans = [
                t for t in ctrl_trans
                if f"{t['freq_hz'] / 1_000_000:.3f}" == primary_mhz
            ]
            primary_freq_set = {t["freq_hz"] for t in primary_trans}
        else:
            # No vNAS primary — fall back to all non-guard frequencies
            primary_trans = [t for t in ctrl_trans if t["freq_hz"] in all_freqs]
            primary_freq_set = all_freqs

        # Count other callsigns that can hear this controller on the primary freq.
        count = sum(
            1
            for other_cs, other_trans in trans_lookup.items()
            if other_cs != callsign
            and any(
                ot["freq_hz"] in primary_freq_set
                and _haversine_nm(ct["lat"], ct["lon"], ot["lat"], ot["lon"])
                    <= _radio_range_nm(ct["height_m"])
                for ct in primary_trans
                for ot in other_trans
            )
        )

        results.append({"callsign": callsign, "frequency": freq_str, "pilot_count": count, **vinfo})

    results.sort(key=lambda x: x["pilot_count"], reverse=True)
    return results


# ── embed builders ────────────────────────────────────────────────────────────

def _table_embeds(controllers: list, threshold: int, *, filter_label: str | None = None) -> list[discord.Embed]:
    """Build workload embeds using inline fields (3 per row)."""
    title = "vNAS Controller Workload"

    if not controllers:
        desc = "No matching controllers found." if filter_label else "No vNAS controllers currently online."
        return [discord.Embed(
            title=title,
            description=desc,
            color=discord.Color.greyple(),
            timestamp=utcnow(),
        )]

    any_high = any(c["pilot_count"] >= threshold for c in controllers)
    color = discord.Color.red() if any_high else discord.Color.blue()

    footer_parts = [f"Threshold: {threshold}"]
    if filter_label:
        footer_parts.append(filter_label)
    footer_text = " | ".join(footer_parts)

    # One field per controller; max 25 fields per embed
    ROWS_PER_EMBED = 25
    total_pages = (len(controllers) + ROWS_PER_EMBED - 1) // ROWS_PER_EMBED
    embeds: list[discord.Embed] = []

    for page, i in enumerate(range(0, len(controllers), ROWS_PER_EMBED), start=1):
        chunk = controllers[i: i + ROWS_PER_EMBED]
        page_title = title if total_pages == 1 else f"{title} ({page}/{total_pages})"

        e = discord.Embed(title=page_title, color=color, timestamp=utcnow())

        for c in chunk:
            count = c["pilot_count"]
            cid = c.get("cid", "N/A")
            name = c.get("name", "N/A")
            rating = c.get("rating", "N/A")
            field_name = c["callsign"]
            field_value = (
                f"{c['frequency']} · {count} aircraft\n"
                f"{name} ({cid}) · {rating}"
            )
            e.add_field(name=field_name, value=field_value, inline=False)

        e.set_footer(text=footer_text)
        embeds.append(e)

    return embeds


def _alert_embed(c: dict, threshold: int) -> discord.Embed:
    """One busy position, as posted (and later edited) by the monitor."""
    count = c["pilot_count"]
    e = discord.Embed(
        title=f"📈 {c['callsign']} is busy: {count} aircraft",
        description=(f"{c.get('frequency', 'N/A')} · {c.get('name', 'N/A')} "
                     f"({c.get('cid', 'N/A')}) · {c.get('rating', 'N/A')}"),
        color=discord.Color.red(),
        timestamp=utcnow(),
    )
    peak = c.get("_peak")
    if peak and peak > count:
        e.description += f"\nPeak this session: {peak}"
    e.set_footer(text=f"Threshold {threshold} · updates in place every +{ESCALATION_STEP}")
    return e


def _calm_embed(old: discord.Embed, threshold: int) -> discord.Embed:
    """The alert after its position dropped back below the threshold."""
    now = int(utcnow().timestamp())
    e = discord.Embed(
        title=(old.title or "").replace(" is busy: ", " was busy: "),
        description=f"Back below threshold ({threshold}) <t:{now}:R>\n{old.description or ''}".strip(),
        color=discord.Color.greyple(),
        timestamp=old.timestamp,
    )
    e.set_footer(text=f"Threshold {threshold}")
    return e


async def _wlmon_autocomplete(interaction, current: str):
    """Suggest on/off/status in the slash UI; a typed number still works."""
    opts = ["on", "off", "status"]
    cur = (current or "").strip().lower()
    out = [app_commands.Choice(name=o, value=o) for o in opts if o.startswith(cur)]
    if cur.isdigit():
        out.insert(0, app_commands.Choice(name=f"threshold {cur}", value=cur))
    return out


# ── cog ───────────────────────────────────────────────────────────────────────

class WorkloadMonitor(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # Maps (guild_id, callsign) -> last escalation band that triggered an
        # alert. Absent = controller is currently below that guild's threshold.
        # Band N = count in [threshold + N*STEP, threshold + (N+1)*STEP).
        # Keyed per guild because thresholds differ between servers.
        self._alerted_band: dict[tuple, int] = {}
        # (guild_id, callsign) -> the alert message, edited in place as the
        # position climbs bands instead of posting a new embed each time.
        self._alert_msgs: dict[tuple, discord.Message] = {}
        # (guild_id, callsign) -> highest count seen since it crossed.
        self._peak: dict[tuple, int] = {}
        keep_alive(self.monitor_loop, "workload monitor")
        self.monitor_loop.start()

    def threshold_for(self, guild_id):
        """This guild's alert threshold. guild_id None (a DM) has nothing
        stored, so it gets the default -- which keeps `!wl` usable in DMs."""
        return load_workload_monitor(guild_id)['threshold']

    async def cog_unload(self):
        self.monitor_loop.cancel()

    # ── monitor loop ──────────────────────────────────────────────────────────

    @tasks.loop(seconds=MONITOR_INTERVAL)
    async def monitor_loop(self):
        try:
            targets = []
            for guild_id, channel in iter_feed_channels(self.bot, 'workload'):
                state = load_workload_monitor(guild_id)
                if state['enabled']:
                    targets.append((guild_id, channel, state['threshold']))
            if not targets:
                return

            controllers = await fetch_workload_data()
        except Exception:
            log.exception("workload monitor cycle failed")
            return

        for guild_id, channel, threshold in targets:
            try:
                await self._alert_guild(guild_id, channel, threshold, controllers)
            except Exception:
                log.exception("workload monitor failed for guild %s", guild_id)

    async def _alert_guild(self, guild_id, channel, threshold, controllers):
        # Reset state for any callsign that dropped back below this guild's
        # threshold. Only touch this guild's slice of the band cache.
        above_cs = {c["callsign"] for c in controllers if c["pilot_count"] >= threshold}
        for key in list(self._alerted_band):
            cached_guild_id, cs = key
            if cached_guild_id == guild_id and cs not in above_cs:
                del self._alerted_band[key]
                self._peak.pop(key, None)
                msg = self._alert_msgs.pop(key, None)
                if msg is not None and msg.embeds:
                    try:
                        await msg.edit(embed=_calm_embed(msg.embeds[0], threshold))
                    except Exception as e:
                        log.debug("workload calm edit failed for %s: %s", cs, e)

        if not channel:
            return

        # Escalation bands:
        #   band 0 = first crossing (count in [threshold, threshold+5))
        #   band 1 = count in [threshold+5, threshold+10), etc.
        # A first crossing posts a new alert; climbing into a higher band
        # edits that same message. Nothing new is posted until the count
        # drops below threshold and crosses again.
        escalated = []
        for c in controllers:
            if c["pilot_count"] < threshold:
                continue
            band = (c["pilot_count"] - threshold) // ESCALATION_STEP
            key = (guild_id, c["callsign"])
            self._peak[key] = max(self._peak.get(key, 0), c["pilot_count"])
            if band > self._alerted_band.get(key, -1):
                self._alerted_band[key] = band
                escalated.append(c)

        if not escalated:
            return

        # Record each escalation event for !wlstats.
        for c in escalated:
            try:
                record_workload_trigger(
                    guild_id,
                    callsign=c["callsign"],
                    cid=c.get("cid"),
                    name=c.get("name"),
                    rating=c.get("rating"),
                    pilot_count=c.get("pilot_count"),
                )
            except Exception as e:
                log.warning("workload stats record failed: %s", e)

        for c in escalated:
            key = (guild_id, c["callsign"])
            embed = _alert_embed(dict(c, _peak=self._peak.get(key)), threshold)
            msg = self._alert_msgs.get(key)
            if msg is not None:
                try:
                    await msg.edit(embed=embed)
                    continue
                except discord.NotFound:
                    # Deleted: post a fresh one below.
                    self._alert_msgs.pop(key, None)
                except Exception as e:
                    log.warning("workload alert edit failed for %s: %s", c["callsign"], e)
                    continue
            try:
                self._alert_msgs[key] = await channel.send(embed=embed)
            except Exception as e:
                log.warning("workload alert send failed for %s: %s", c["callsign"], e)

    @monitor_loop.before_loop
    async def before_loop(self):
        await self.bot.wait_until_ready()

    # ── commands ──────────────────────────────────────────────────────────────

    @commands.hybrid_command(name="wl", aliases=["workload"])
    @app_commands.describe(arg="Empty: busy positions only; 'all': every position; or a callsign prefix such as ATL")
    async def wl_cmd(self, ctx, *, arg: str = ""):
        """
        Show current vNAS controller workload.
        Usage:
          !wl           — positions at or above threshold-5
          !wl all       — show every position
          !wl <prefix>  — show positions matching prefix (e.g. !wl ATL)
        """
        try:
            async with working(ctx):
                controllers = await fetch_workload_data()
        except Exception as e:
            await ctx.send(f"Error fetching workload data: {e}")
            return

        arg = arg.strip()
        filter_label = None

        if arg.lower() == "all" or arg == "":
            if arg == "":
                # Default: only show positions at or above threshold - 5
                cutoff = self.threshold_for(ctx.guild and ctx.guild.id) - 5
                controllers = [c for c in controllers if c["pilot_count"] >= cutoff]
                filter_label = f"showing ≥ {cutoff} pilots"
            # else "all": no filtering
        else:
            # Prefix filter (case-insensitive)
            prefix = arg.upper()
            controllers = [
                c for c in controllers
                if c["callsign"].upper().startswith(prefix + "_")
                or c["callsign"].upper() == prefix
            ]
            filter_label = f"filter: {prefix}"

        pages = _table_embeds(controllers, self.threshold_for(ctx.guild and ctx.guild.id),
                              filter_label=filter_label)
        await send_paginated(ctx, pages)

    @commands.hybrid_command(name="wlmon", extras={"ephemeral": True})
    @commands.guild_only()
    @app_commands.describe(arg="on, off, status, or a number to set the pilot-count alert threshold")
    @app_commands.autocomplete(arg=_wlmon_autocomplete)
    async def wlmon_cmd(self, ctx, arg: str = ""):
        """
        Control the workload monitor.
        Usage:
          !wlmon           — show status (also: !wlmon status)
          !wlmon on/off    — enable/disable monitor
          !wlmon <number>  — set pilot-count alert threshold (e.g. !wlmon 20)
        """
        # A bare number is a threshold, even "1" or "0", which parse_toggle
        # would otherwise read as on/off.
        toggle = None if arg.strip().lstrip("-").isdigit() else parse_toggle(arg)
        if toggle == "status":
            state = load_workload_monitor(ctx.guild.id)
            enabled, threshold = state['enabled'], state['threshold']
            status = "enabled" if enabled else "disabled"
            embed = discord.Embed(
                title="Workload Monitor Status",
                color=discord.Color.green() if enabled else discord.Color.greyple(),
            )
            embed.add_field(name="Status", value=status.capitalize(), inline=True)
            embed.add_field(name="Threshold", value=f"{threshold} pilots", inline=True)
            embed.add_field(name="Escalation", value=f"every +{ESCALATION_STEP}", inline=True)
            embed.add_field(
                name="Alert logic",
                value=(
                    f"Fires when a controller first crosses **{threshold}** pilots, "
                    f"then again each time the count climbs another **{ESCALATION_STEP}** "
                    f"(i.e. {threshold}, {threshold + ESCALATION_STEP}, "
                    f"{threshold + ESCALATION_STEP * 2}, …). "
                    f"Resets if the count drops below **{threshold}**."
                ),
                inline=False,
            )
            embed.add_field(
                name="Commands",
                value=(
                    "`!wlmon on/off` — enable/disable\n"
                    "`!wlmon <number>` — set threshold (e.g. `!wlmon 20`)"
                ),
                inline=False,
            )
            await ctx.send(embed=embed)
            return

        # The status view above is open to everyone; changing it is not.
        require_manage_guild(ctx)

        state = load_workload_monitor(ctx.guild.id)

        if toggle == "on":
            save_workload_monitor(ctx.guild.id, True, state['threshold'])
            await ctx.send(
                f"Workload monitor **enabled**. Threshold: **{state['threshold']}** pilots."
            )
        elif toggle == "off":
            save_workload_monitor(ctx.guild.id, False, state['threshold'])
            await ctx.send("Workload monitor **disabled**.")
        else:
            try:
                n = int(arg)
                if n < 1:
                    await ctx.send("Threshold must be at least 1.")
                    return
                # Drop this guild's escalation bands so the new threshold
                # re-arms cleanly instead of inheriting stale bands.
                for key in [k for k in self._alerted_band if k[0] == ctx.guild.id]:
                    del self._alerted_band[key]
                for key in [k for k in self._alert_msgs if k[0] == ctx.guild.id]:
                    del self._alert_msgs[key]
                    self._peak.pop(key, None)
                save_workload_monitor(ctx.guild.id, state['enabled'], n)
                await ctx.send(f"Workload alert threshold set to **{n}** pilots.")
            except ValueError:
                await ctx.send(
                    f"Unknown argument `{arg}`. Use `on`, `off`, `status`, or a number for threshold."
                )


    @commands.hybrid_group(name="wlstats", invoke_without_command=True,
                           case_insensitive=True, fallback="show")
    @commands.guild_only()
    @app_commands.describe(arg="Empty: top 25; 'all'; 'cs [prefix]' to group per callsign; or a callsign prefix")
    async def wlstats_cmd(self, ctx, *, arg: str = ""):
        """
        Show workload alert trigger statistics.
        Usage:
          !wlstats              — top 25 (callsign, cid) pairs by trigger count
          !wlstats all          — every recorded pair
          !wlstats cs           — grouped per callsign (sums across all CIDs)
          !wlstats cs <prefix>  — grouped per callsign, filtered by prefix
          !wlstats <prefix>     — filter pairs by callsign prefix (e.g. !wlstats ATL)
          !wlstats clear        — wipe all recorded stats
        """
        import time as _t

        arg = (arg or "").strip()

        stats = load_workload_stats(ctx.guild.id)
        if not stats:
            await ctx.send(
                f"No workload triggers recorded yet "
                f"(threshold: {self.threshold_for(ctx.guild.id)}, escalation step: +{ESCALATION_STEP})."
            )
            return

        # Grouped-by-callsign mode: `!wlstats cs` or `!wlstats cs <prefix>`.
        parts = arg.split(None, 1)
        if parts and parts[0].lower() in ("cs", "callsign", "bycallsign"):
            cs_prefix = parts[1].upper().strip() if len(parts) > 1 else None
            await self._send_wlstats_grouped(ctx, stats, cs_prefix)
            return

        rows = list(stats.values())

        filter_label = None
        show_all = False
        if arg.lower() == "all":
            show_all = True
        elif arg:
            prefix = arg.upper()
            rows = [
                r for r in rows
                if r.get("callsign", "").startswith(prefix + "_")
                or r.get("callsign", "") == prefix
            ]
            filter_label = f"filter: {prefix}"

        rows.sort(key=lambda r: (int(r.get("triggers", 0)), int(r.get("last_trigger", 0))), reverse=True)

        if not rows:
            await ctx.send("No matching workload stats.")
            return

        if not show_all and not filter_label:
            rows = rows[:25]

        def _rel(ts):
            if not ts:
                return "never"
            d = int(_t.time()) - int(ts)
            if d < 0:
                return "just now"
            if d < 60:
                return f"{d}s ago"
            if d < 3600:
                return f"{d // 60}m ago"
            if d < 86400:
                return f"{d // 3600}h ago"
            return f"{d // 86400}d ago"

        # One short entry per pair instead of a wide code-block table, so
        # it reads on a phone.
        entries = []
        for r in rows:
            last_count = f" · last {int(r['last_count'])}" if "last_count" in r else ""
            entries.append(
                f"**{r.get('callsign', '?')}** · {r.get('name', '?') or '?'} "
                f"({r.get('cid', '-')}) · {r.get('rating', '-') or '-'}\n"
                f"{int(r.get('triggers', 0))} hits · peak {int(r.get('peak_count', 0))}"
                f"{last_count} · {_rel(r.get('last_trigger'))}"
            )

        total = sum(int(r.get("triggers", 0)) for r in stats.values())
        unique = len(stats)
        header = f"**{total} alerts across {unique} (callsign, CID) pair(s)**"
        if filter_label:
            header += f"\n_({filter_label})_"
        elif not show_all and len(stats) > 25:
            header += f"\n_top 25 of {len(stats)} — use `!wlstats all` for everything_"

        pages = paginate_lines(
            entries, title="Workload Trigger Stats", per_page=10,
            color=discord.Color.orange(),
            footer=f"Threshold {self.threshold_for(ctx.guild.id)}, escalation +{ESCALATION_STEP}",
        )
        for page in pages:
            page.description = f"{header}\n\n{page.description}"
        await send_paginated(ctx, pages)

    @wlstats_cmd.command(name="clear", extras={"ephemeral": True})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def wlstats_clear(self, ctx):
        """Wipe this server's recorded workload trigger statistics."""
        stats = load_workload_stats(ctx.guild.id)
        if not stats:
            await ctx.send("There are no workload trigger statistics to clear.")
            return
        total = sum(int(r.get("triggers", 0)) for r in stats.values())
        if not await confirm(
                ctx, f"Clear all workload trigger statistics for this server "
                     f"({total} alerts across {len(stats)} pair(s))? This can't be undone."):
            return
        clear_workload_stats(ctx.guild.id)
        await ctx.send("Workload trigger statistics cleared.")

    async def _send_wlstats_grouped(self, ctx, stats: dict, cs_prefix: str | None):
        """Render workload trigger stats grouped per callsign (across all CIDs)."""
        import time as _t

        groups: dict[str, dict] = {}
        for rec in stats.values():
            cs = rec.get("callsign", "?")
            if cs_prefix and not (cs == cs_prefix or cs.startswith(cs_prefix + "_")):
                continue
            g = groups.setdefault(cs, {
                "callsign": cs,
                "cids": set(),
                "triggers": 0,
                "peak_count": 0,
                "last_trigger": 0,
                "last_cid": None,
                "last_name": None,
                "last_count": None,
            })
            cid = rec.get("cid")
            if cid and str(cid) != "N/A":
                g["cids"].add(str(cid))
            g["triggers"] += int(rec.get("triggers", 0))
            g["peak_count"] = max(g["peak_count"], int(rec.get("peak_count", 0)))
            lt = int(rec.get("last_trigger", 0) or 0)
            if lt > g["last_trigger"]:
                g["last_trigger"] = lt
                g["last_cid"] = str(cid) if cid is not None else "-"
                g["last_name"] = rec.get("name") or "?"
                g["last_count"] = rec.get("last_count")

        if not groups:
            await ctx.send("No matching workload stats.")
            return

        ordered = sorted(
            groups.values(),
            key=lambda g: (g["triggers"], g["last_trigger"]),
            reverse=True,
        )

        def _rel(ts):
            if not ts:
                return "never"
            d = int(_t.time()) - int(ts)
            if d < 0:
                return "just now"
            if d < 60:
                return f"{d}s ago"
            if d < 3600:
                return f"{d // 60}m ago"
            if d < 86400:
                return f"{d // 3600}h ago"
            return f"{d // 86400}d ago"

        entries = []
        for g in ordered:
            ncids = len(g["cids"])
            last_count = f" · {g['last_count']} aircraft" if g["last_count"] is not None else ""
            entries.append(
                f"**{g['callsign']}** · {g['triggers']} hits · peak {g['peak_count']}"
                f" · {ncids or '-'} CID{'s' if ncids != 1 else ''}\n"
                f"last: {g['last_name'] or '?'} ({g['last_cid'] or '-'}){last_count}"
                f" · {_rel(g['last_trigger'])}"
            )

        total_hits = sum(g["triggers"] for g in ordered)
        total_cids = sum(len(g["cids"]) for g in ordered)
        header = (f"**{total_hits} alerts, {len(ordered)} callsign(s), "
                  f"{total_cids} distinct CIDs**")
        if cs_prefix:
            header += f"\n_filter: {cs_prefix}_"

        pages = paginate_lines(
            entries, title="Workload Stats by Callsign", per_page=10,
            color=discord.Color.orange(),
            footer=f"Threshold {self.threshold_for(ctx.guild.id)}, escalation +{ESCALATION_STEP}",
        )
        for page in pages:
            page.description = f"{header}\n\n{page.description}"
        await send_paginated(ctx, pages)


async def setup(bot):
    await bot.add_cog(WorkloadMonitor(bot))
