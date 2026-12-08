# extensions/cid_monitor_loop.py

from discord.ext import tasks
from collections import defaultdict
from extensions.base_monitor import VatsimMonitorLoop
from utils import get_cid_to_monitor, keep_alive


class VATSIMMonitor(VatsimMonitorLoop):
    """Monitor specific CIDs on the VATSIM network."""

    INCLUDE_CONTROLLERS = True
    ENABLE_MAP_REFRESH = True

    def __init__(self, bot):
        super().__init__(bot)
        keep_alive(self.monitor_loop, "CID monitor")
        self.monitor_loop.start()

    async def cog_unload(self):
        self.monitor_loop.cancel()

    def load_config(self, guild_id):
        return get_cid_to_monitor(guild_id)

    def match_clients(self, guild_id, pilots, controllers):
        config = self.load_config(guild_id)
        found_cids = defaultdict(list)
        for client in pilots + controllers:
            cid = int(client["cid"])
            if cid in config:
                found_cids[cid].append(client)
        return dict(found_cids)

    def get_display_name(self, guild_id, key, client_data):
        # "John (DAL123)": the stored name with the callsign in use, so an
        # observer login and a flight are told apart at a glance.
        config = self.load_config(guild_id)
        return self.name_with_callsign(config.get(key, str(key)), client_data.get("callsign"))

    def rule_label(self, guild_id, key):
        return str(self.load_config(guild_id).get(key, key))

    def get_offline_description(self, guild_id, key):
        config = self.load_config(guild_id)
        name = config.get(key, str(key))
        return f"{name} went offline", f"CID {key} is no longer connected to the network."

    @tasks.loop(seconds=15)
    async def monitor_loop(self):
        await self.run_monitor_cycle()

    @monitor_loop.before_loop
    async def before_loop(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(VATSIMMonitor(bot))
