# extensions/callsign_monitor_loop.py

import re
from discord.ext import tasks
from collections import defaultdict
from extensions.base_monitor import VatsimMonitorLoop
from utils import load_callsign_monitor, load_callsign_mutes, keep_alive
from utils.alert_views import muted_by


class CallsignMonitor(VatsimMonitorLoop):
    """Monitor callsign patterns on the VATSIM network."""

    INCLUDE_CONTROLLERS = True
    ENABLE_MAP_REFRESH = True
    MUTABLE = True

    def __init__(self, bot):
        super().__init__(bot)
        keep_alive(self.callsign_monitor_loop, "callsign monitor")
        self.callsign_monitor_loop.start()

    async def cog_unload(self):
        self.callsign_monitor_loop.cancel()

    def load_config(self, guild_id):
        return load_callsign_monitor(guild_id)

    def match_clients(self, guild_id, pilots, controllers):
        callsigns = self.load_config(guild_id)
        # Read the mute list once per cycle, not once per client.
        mutes = load_callsign_mutes(guild_id)
        patterns = [(mon, re.compile(mon.replace("*", ".*").upper())) for mon in callsigns]
        current_matches = defaultdict(list)
        for client in pilots + controllers:
            callsign = client.get("callsign", "").upper()
            muted = muted_by(mutes, callsign)
            for mon, rx in patterns:
                if not rx.fullmatch(callsign):
                    continue
                if muted:
                    # Still a match, just silenced. It stays in the result,
                    # flagged, or muting someone mid-session would read as
                    # them going offline. A copy, because the datafeed dicts
                    # are shared by every guild.
                    current_matches[mon].append(dict(client, _muted=True))
                else:
                    current_matches[mon].append(client)
        return dict(current_matches)

    def get_display_name(self, guild_id, key, client_data):
        # The stored name ("Delta" for `!csmon add DAL* Delta`) with the
        # actual callsign; just the callsign when no name was given.
        name = (self.load_config(guild_id) or {}).get(key)
        return self.name_with_callsign(name, client_data.get("callsign"), rule=key)

    def rule_label(self, guild_id, key):
        name = (self.load_config(guild_id) or {}).get(key)
        return f"{name} ({key})" if name and name != key else str(key)

    def get_offline_description(self, guild_id, key):
        return f"{key} is offline", f"No clients currently match {key}"

    @tasks.loop(seconds=15)
    async def callsign_monitor_loop(self):
        await self.run_monitor_cycle()

    @callsign_monitor_loop.before_loop
    async def before_loop(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(CallsignMonitor(bot))
