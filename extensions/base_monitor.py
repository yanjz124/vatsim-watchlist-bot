# extensions/base_monitor.py

import logging
import discord
from discord.ext import commands
from config import atc_rating, pilot_rating
from utils import fetch_vatsim_data, build_status_embed, iter_alert_channels
from utils.connection_kind import connection_kind, KIND_EMOJI, PILOT, OBSERVER, SUPERVISOR
from utils.alert_views import AlertView, links_view, parse_logon, online_for
import io
import time

log = logging.getLogger(__name__)


class VatsimMonitorLoop(commands.Cog):
    """Base class for VATSIM monitor loops that share fingerprinting,
    change detection, embed management, and disconnection handling.

    Multi-guild: the VATSIM datafeed is network-wide, so a cycle fetches it
    exactly once and then fans out over every guild that has bound an alert
    channel, evaluating that guild's own watchlist against the shared
    snapshot. Every cache is keyed by (guild_id, key, callsign): two guilds
    watching the same CID each get their own embed in their own channel, and
    a rule matching several connections (ATL_*, B748) gives each matched
    callsign its own alert instead of one embed that hops between people.
    """

    # Subclass configuration
    INCLUDE_CONTROLLERS = True
    ENABLE_MAP_REFRESH = True
    ATC_REFRESH_INTERVAL = 600
    PILOT_REFRESH_INTERVAL = 300
    # Whether alerts get the "Mute 1h" button (only monitors that honor the
    # csmute list should offer it).
    MUTABLE = False
    # New alerts per rule per cycle; the rest are summed up in one line.
    MAX_NEW_ALERTS_PER_RULE = 10

    def __init__(self, bot):
        self.bot = bot
        self.status_cache = {}
        self.message_cache = {}
        self.last_map_refresh = {}
        # cache_key -> {"name", "callsign", "cid", "is_pilot", "logon", "view"}
        self.alert_meta = {}
        # cache_keys matched past the per-cycle cap: tracked so they are not
        # announced later, but they never had an alert of their own.
        self.suppressed = set()

    # === Abstract methods (subclass MUST implement) ===

    def load_config(self, guild_id):
        """Return this guild's monitoring config (dict or list)."""
        raise NotImplementedError

    def match_clients(self, guild_id, pilots, controllers):
        """Return {key: [client_data, ...]} matched against this guild's config."""
        raise NotImplementedError

    def get_display_name(self, guild_id, key, client_data):
        """Return display name for a given monitoring key."""
        raise NotImplementedError

    def get_offline_description(self, guild_id, key):
        """Return (title, description) for the offline embed."""
        raise NotImplementedError

    # === Optional hooks ===

    def monitored_keys(self, guild_id):
        """The keys this guild still watches, or None to skip the check.

        Needed to tell "the rule was removed" apart from "they went offline".
        Both make a key vanish from match_clients(), but only one of them
        means the client left the network -- and announcing an offline that
        never happened is worse than saying nothing.

        Config is a dict keyed by the cache key (cid_monitor) or an iterable
        of rules (callsign, type), so a set() over it covers all three.
        """
        try:
            return set(self.load_config(guild_id) or ())
        except TypeError:
            return None

    def forget_key(self, cache_key):
        """Drop every cache entry for a key we no longer watch, so re-adding
        the rule later starts clean instead of resuming a stale embed."""
        self.status_cache.pop(cache_key, None)
        self.message_cache.pop(cache_key, None)
        self.last_map_refresh.pop(cache_key, None)
        self.suppressed.discard(cache_key)
        meta = self.alert_meta.pop(cache_key, None)
        view = (meta or {}).get("view")
        if view is not None:
            view.stop()

    @staticmethod
    def name_with_callsign(name, callsign, rule=None):
        """'Delta (DAL123)' when a real name is stored, else just the callsign.

        A name equal to the rule (the default when none was given) or to the
        callsign adds nothing, so it is left out.
        """
        callsign = str(callsign or "").upper()
        name = str(name or "").strip()
        if not name or name.upper() == callsign or (rule is not None and name.upper() == str(rule).upper()):
            return callsign or name or str(rule or "")
        return f"{name} ({callsign})" if callsign else name

    @staticmethod
    def alert_title(display_name, client_data):
        """'✈️ Delta (DAL123) is online as Pilot' / '👀 ... as Observer'."""
        kind = connection_kind(client_data)
        return f"{KIND_EMOJI[kind]} {display_name} is online as {kind}"

    # === Shared methods ===

    def build_fingerprint(self, client_data):
        """Build fingerprint dict from client data.
        Returns (base_fp, rating, is_atc)."""
        source = client_data.get("_source", "unknown")
        is_atc = (source == "controller")
        callsign = client_data.get("callsign", "N/A")
        rating_id = client_data.get("rating") if is_atc else client_data.get("pilot_rating", -1)
        rating = (atc_rating if is_atc else pilot_rating).get(rating_id, f"Unknown ({rating_id})")
        server = client_data.get("server", "N/A")
        start_time = client_data.get("logon_time")

        if is_atc:
            atis_list = client_data.get("text_atis", []) or []
            base_fp = {
                "status": source,
                "callsign": callsign,
                "rating": rating,
                "server": server,
                "start_time": start_time,
                "frequency": client_data.get("frequency"),
                "facility": client_data.get("facility"),
                "visual_range": client_data.get("visual_range"),
                "text_atis": "\n".join(atis_list),
                "last_updated": client_data.get("last_updated"),
                "atis_code": client_data.get("atis_code"),
            }
        else:
            fp = client_data.get("flight_plan") or {}
            aircraft = fp.get("aircraft_short") or fp.get("aircraft_faa") or fp.get("aircraft")
            base_fp = {
                "status": source,
                "callsign": callsign,
                "rating": rating,
                "server": server,
                "start_time": start_time,
                "transponder": client_data.get("transponder"),
                "assigned_transponder": fp.get("assigned_transponder"),
                "aircraft": aircraft,
                "flight_rules": fp.get("flight_rules"),
                "departure": fp.get("departure"),
                "arrival": fp.get("arrival"),
                "alternate": fp.get("alternate"),
                "cruise_tas": fp.get("cruise_tas"),
                "altitude": fp.get("altitude"),
                "deptime": fp.get("deptime"),
                "enroute_time": fp.get("enroute_time"),
                "fuel_time": fp.get("fuel_time"),
                "route": fp.get("route"),
                "remarks": fp.get("remarks"),
            }

        return base_fp, rating, is_atc

    def detect_changes(self, cache_key, base_fp):
        """Compare fingerprint against cache, return (fingerprint_with_meta, old_fp_list)."""
        old_fp_list = self.status_cache.get(cache_key, [])
        old_fp = old_fp_list[0] if old_fp_list else None
        now_epoch = int(time.time())

        if not old_fp:
            changed_keys = ["initial"]
        else:
            changed_keys = sorted([k for k in base_fp if base_fp.get(k) != old_fp.get(k)])

        fingerprint = dict(base_fp)
        fingerprint["updated_keys"] = changed_keys
        fingerprint["updated_at"] = now_epoch
        return fingerprint, old_fp_list

    async def build_alert_embed(self, client_data, display_name, rating, is_atc, fingerprint):
        """build_status_embed() with the title saying what the connection is.

        The datafeed lists observers with the controllers, so is_atc is True
        for them too; the title uses connection_kind() so an OBS login reads
        "Observer" and only real ATC reads "ATC".
        """
        embed, file = await build_status_embed(
            client_data=client_data,
            display_name=display_name,
            rating=rating,
            is_atc=is_atc,
            fingerprint=fingerprint,
        )
        embed.title = self.alert_title(display_name, client_data)[:256]
        kind = connection_kind(client_data)
        if kind == OBSERVER:
            embed.color = discord.Color.purple()
        elif kind == SUPERVISOR:
            embed.color = discord.Color.gold()
        return embed, file

    def _new_view(self, guild_id, client_data):
        callsign = client_data.get("callsign")
        return AlertView(guild_id, callsign, client_data.get("cid"),
                         connection_kind(client_data) == PILOT,
                         mutable=self.MUTABLE)

    async def send_or_update_embed(self, channel, cache_key, key, client_data, display_name, rating, is_atc, fingerprint, base_fp, old_fp_list):
        """Send new embed or edit existing one on change, in this guild's channel."""
        if not channel:
            return

        if not old_fp_list:
            embed, file = await self.build_alert_embed(client_data, display_name, rating, is_atc, fingerprint)
            view = self._new_view(cache_key[0], client_data)
            self.alert_meta[cache_key] = {
                "name": display_name,
                "callsign": client_data.get("callsign"),
                "cid": client_data.get("cid"),
                "is_pilot": connection_kind(client_data) == PILOT,
                "logon": parse_logon(client_data.get("logon_time")),
                "view": view,
            }
            try:
                if file:
                    sent = await channel.send(embed=embed, file=file, view=view)
                else:
                    sent = await channel.send(embed=embed, view=view)
                view.message = sent
                self.message_cache[cache_key] = sent
                if self.ENABLE_MAP_REFRESH:
                    self.last_map_refresh[cache_key] = time.time()
            except Exception as e:
                view.stop()
                log.warning("%s: could not send new message for %s: %s", type(self).__name__, key, e)

        elif base_fp != old_fp_list[0]:
            meta = self.alert_meta.get(cache_key)
            if meta is not None:
                meta["name"] = display_name
            last_msg = self.message_cache.get(cache_key)
            if not last_msg:
                return
            embed, file = await self.build_alert_embed(client_data, display_name, rating, is_atc, fingerprint)
            try:
                if file:
                    await last_msg.edit(embed=embed, attachments=[file])
                else:
                    await last_msg.edit(embed=embed, attachments=[])
                if self.ENABLE_MAP_REFRESH:
                    self.last_map_refresh[cache_key] = time.time()
            except Exception as e:
                log.warning("%s: could not edit message for %s: %s", type(self).__name__, key, e)

    async def maybe_refresh_map(self, channel, cache_key, key, client_data, display_name, rating, is_atc, base_fp):
        """Periodic map refresh without fingerprint changes."""
        if not self.ENABLE_MAP_REFRESH:
            return

        refresh_interval = self.ATC_REFRESH_INTERVAL if is_atc else self.PILOT_REFRESH_INTERVAL
        last_refresh = self.last_map_refresh.get(cache_key, 0)
        now = time.time()

        if now - last_refresh >= refresh_interval:
            last_msg = self.message_cache.get(cache_key)
            if channel and last_msg:
                try:
                    refresh_fp = dict(self.status_cache.get(cache_key, [base_fp])[0])
                    refresh_fp["updated_keys"] = ["position"]
                    refresh_fp["updated_at"] = int(now)
                    embed, file = await self.build_alert_embed(
                        client_data, display_name, rating, is_atc, refresh_fp)
                    if file:
                        await last_msg.edit(embed=embed, attachments=[file])
                    else:
                        await last_msg.edit(embed=embed, attachments=[])
                    self.last_map_refresh[cache_key] = now
                except Exception as e:
                    log.warning("%s: could not refresh map for %s: %s", type(self).__name__, key, e)

    def _disconnect_line(self, meta, now=None):
        now = int(time.time() if now is None else now)
        line = f"Disconnected <t:{now}:R>"
        dur = online_for((meta or {}).get("logon"), now)
        if dur:
            line += f" \u00b7 online {dur}"
        return line

    async def handle_disconnection(self, channel, cache_key, key, guild_id):
        """Grey out the original alert in place: 'Disconnected <t:..:R> ·
        online 2h14m'. No second message, and the alert is not edited again.

        Only if the original can't be edited (deleted, never sent) does a
        single short line go to the channel instead.

        Two gotchas we hit:
          1. Discord's attachment URLs (cdn.discordapp.com / media.discordapp.net)
             are now signed with an expiring `?ex=` / `?hm=` token. Our
             cached Message object holds the URL from minutes/hours ago,
             so attachment.read() against it can 403/404 silently.
             Re-fetching the message gives us fresh URLs.
          2. discord.py's `attachment://filename` resolution only fires
             when a real File is being uploaded in the same request --
             passing existing Attachment objects in attachments= doesn't
             trigger it. So we have to download the existing image bytes
             and re-upload as a fresh File with the same filename.

        Also rebuilds the embed from scratch instead of round-tripping
        through to_dict/from_dict, which carries over the stale image
        URL state we don't want."""
        meta = self.alert_meta.get(cache_key) or {}
        last_msg = self.message_cache.get(cache_key)
        line = self._disconnect_line(meta)
        view = meta.get("view")
        final_view = (view.finish() if view is not None
                      else links_view(meta.get("callsign"), meta.get("cid"), meta.get("is_pilot")))

        edited = False
        if last_msg is not None:
            edited = await self._grey_out(last_msg, key, line, final_view)

        if not edited and channel:
            name = meta.get("name")
            if not name:
                name = self.get_offline_description(guild_id, key)[0]
            try:
                await channel.send(f"\u26ab **{name}** \u00b7 {line}")
            except Exception as e:
                log.warning("could not send offline message for %s: %s", key, e)

        self.forget_key(cache_key)

    async def _grey_out(self, last_msg, key, line, final_view):
        """Edit `last_msg` to the disconnected look. True on success."""
        # Refresh URLs (the cached message's attachment URLs may have
        # expired their signed params). NotFound means it was deleted.
        try:
            last_msg = await last_msg.channel.fetch_message(last_msg.id)
        except discord.NotFound:
            return False
        except Exception as e:
            log.warning("couldn't re-fetch message for %s: %s", key, e)

        try:
            if not last_msg.embeds:
                return False
            old = last_msg.embeds[0]
            title = old.title or ""
            title = title.replace(" is online as ", " was online as ")
            description = line if not old.description else f"{line}\n{old.description}"
            new = discord.Embed(
                title=title or None,
                description=description[:4096],
                url=old.url,
                color=discord.Color.from_rgb(0x60, 0x7D, 0x8B),
                timestamp=old.timestamp,
            )
            for field in old.fields:
                new.add_field(name=field.name, value=field.value, inline=field.inline)
            if old.author and old.author.name:
                new.set_author(
                    name=old.author.name,
                    url=old.author.url,
                    icon_url=old.author.icon_url,
                )
            if old.thumbnail and old.thumbnail.url:
                new.set_thumbnail(url=old.thumbnail.url)
            new.set_footer(text="Status: Disconnected")

            file = None
            if last_msg.attachments:
                attachment = last_msg.attachments[0]
                try:
                    data = await attachment.read()
                    file = discord.File(io.BytesIO(data), filename=attachment.filename)
                    new.set_image(url=f"attachment://{attachment.filename}")
                except Exception as e:
                    log.warning("couldn't re-read attachment for %s: %s", key, e)

            if file is not None:
                await last_msg.edit(embed=new, attachments=[file], view=final_view)
            else:
                await last_msg.edit(embed=new, attachments=[], view=final_view)
            return True
        except Exception as e:
            log.warning("could not mark %s disconnected: %s", key, e)
            return False

    async def run_monitor_cycle(self):
        """Main loop body. Call from the subclass @tasks.loop method.

        Fetches the network snapshot once, then replays it against every
        configured guild's watchlist.
        """
        targets = list(iter_alert_channels(self.bot))
        if not targets:
            return

        try:
            data = await fetch_vatsim_data()
            if not isinstance(data, dict):
                return
            pilots = data.get("pilots", [])
            controllers = data.get("controllers", []) if self.INCLUDE_CONTROLLERS else []
        except Exception:
            log.exception("%s: error fetching VATSIM data", type(self).__name__)
            return

        for client in pilots:
            client["_source"] = "pilot"
        for client in controllers:
            client["_source"] = "controller"

        for guild_id, channel in targets:
            try:
                await self._run_guild_cycle(guild_id, channel, pilots, controllers)
            except Exception:
                log.exception("%s: cycle failed for guild %s", type(self).__name__, guild_id)

    @staticmethod
    def _callsign_of(client_data):
        return str(client_data.get("callsign") or client_data.get("cid") or "?").upper()

    async def _run_guild_cycle(self, guild_id, channel, pilots, controllers):
        """Evaluate one guild's watchlist against an already-fetched snapshot."""
        # An empty watchlist still runs the cleanup below: removing the last
        # rule has to drop its cache entry, or re-adding it later resumes a
        # stale embed.
        config = self.load_config(guild_id)
        current_matches = (self.match_clients(guild_id, pilots, controllers)
                           if config else {})

        present = set()  # cache_keys still connected this cycle
        for key, matched_clients in current_matches.items():
            if not matched_clients:
                continue

            # One alert per matched callsign, in a stable order.
            by_callsign = {}
            for client in matched_clients:
                by_callsign.setdefault(self._callsign_of(client), client)

            new_alerts = 0
            overflow = []
            for callsign in sorted(by_callsign):
                client_data = by_callsign[callsign]
                cache_key = (guild_id, key, callsign)
                known = bool(self.status_cache.get(cache_key))

                if client_data.get("_muted"):
                    # Muted: keep an existing alert alive (they are still
                    # online) but do not post or update anything.
                    if known:
                        present.add(cache_key)
                    continue

                present.add(cache_key)
                if cache_key in self.suppressed:
                    continue
                if not known:
                    if new_alerts >= self.MAX_NEW_ALERTS_PER_RULE:
                        overflow.append(callsign)
                        self.suppressed.add(cache_key)
                        self.status_cache[cache_key] = [{"suppressed": True}]
                        continue
                    new_alerts += 1

                display_name = self.get_display_name(guild_id, key, client_data)
                base_fp, rating, is_atc = self.build_fingerprint(client_data)
                fingerprint, old_fp_list = self.detect_changes(cache_key, base_fp)

                await self.send_or_update_embed(
                    channel, cache_key, key, client_data, display_name, rating,
                    is_atc, fingerprint, base_fp, old_fp_list
                )

                self.status_cache[cache_key] = [base_fp]

                await self.maybe_refresh_map(
                    channel, cache_key, key, client_data, display_name, rating,
                    is_atc, base_fp
                )

            if overflow and channel:
                await self._send_overflow(channel, guild_id, key, overflow)

        # Disconnections -- only for this guild's slice of the cache
        monitored = self.monitored_keys(guild_id)
        for cache_key in list(self.status_cache.keys()):
            cached_guild_id, key, _callsign = cache_key
            if cached_guild_id != guild_id:
                continue
            if cache_key in present or not self.status_cache.get(cache_key):
                continue
            if monitored is not None and key not in monitored:
                # Unwatched rather than offline: the rule was removed while
                # they were connected, and for all we know they still are.
                self.forget_key(cache_key)
                continue
            if cache_key in self.suppressed:
                # Never had an alert of its own; nothing to grey out.
                self.forget_key(cache_key)
                continue
            await self.handle_disconnection(channel, cache_key, key, guild_id)

    def rule_label(self, guild_id, key):
        """How a rule is named in summary lines; subclasses may override."""
        return str(key)

    async def _send_overflow(self, channel, guild_id, key, callsigns):
        shown, size = [], 0
        for cs in callsigns:
            if size + len(cs) + 2 > 1500:
                break
            shown.append(cs)
            size += len(cs) + 2
        rest = len(callsigns) - len(shown)
        listing = ", ".join(shown) + (f", \u2026 (+{rest})" if rest else "")
        text = (f"+{len(callsigns)} more match **{self.rule_label(guild_id, key)}**: {listing}\n"
                f"-# Up to {self.MAX_NEW_ALERTS_PER_RULE} new alerts per rule per check; "
                f"these get no alert of their own.")
        try:
            await channel.send(text)
        except Exception as e:
            log.warning("could not send overflow line for %s: %s", key, e)
