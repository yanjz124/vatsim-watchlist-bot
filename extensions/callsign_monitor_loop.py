# extensions/callsign_monitor_loop.py

import re
from discord.ext import tasks
from collections import defaultdict
from extensions.base_monitor import VatsimMonitorLoop
from utils import load_callsign_monitor, is_callsign_muted, keep_alive


class CallsignMonitor(VatsimMonitorLoop):
    """Monitor callsign patterns on the VATSIM network."""

    INCLUDE_CONTROLLERS = True
    ENABLE_MAP_REFRESH = True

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
        current_matches = defaultdict(list)
        for client in pilots + controllers:
            callsign = client.get("callsign", "").upper()
            muted = is_callsign_muted(guild_id, callsign)
            for mon in callsigns:
                pattern = mon.replace("*", ".*").upper()
                if not re.fullmatch(pattern, callsign):
                    continue
                if muted:
                    # Still a match, just silenced. The rule has to stay in
                    # the result or muting the only aircraft matching it
                    # reads as that rule going offline.
                    current_matches.setdefault(mon, [])
                else:
                    current_matches[mon].append(client)
        return dict(current_matches)

    def get_display_name(self, guild_id, key, client_data):
        return key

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
