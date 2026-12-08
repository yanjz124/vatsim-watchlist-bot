# extensions/type_monitor_loop.py

import re
from discord.ext import tasks
from collections import defaultdict
from extensions.base_monitor import VatsimMonitorLoop
from utils import load_type_monitor, load_callsign_mutes, keep_alive
from utils.alert_views import muted_by


class TypeMonitorLoop(VatsimMonitorLoop):
    """Monitor aircraft type patterns on the VATSIM network (pilots only)."""

    INCLUDE_CONTROLLERS = False
    ENABLE_MAP_REFRESH = False
    # Type alerts honor the csmute list too, so they get the Mute button.
    MUTABLE = True

    def __init__(self, bot):
        super().__init__(bot)
        keep_alive(self.type_monitor_loop, "type monitor")
        self.type_monitor_loop.start()

    async def cog_unload(self):
        self.type_monitor_loop.cancel()

    def load_config(self, guild_id):
        return load_type_monitor(guild_id)

    def match_clients(self, guild_id, pilots, controllers):
        type_rules = self.load_config(guild_id)
        mutes = load_callsign_mutes(guild_id)
        current_matches = defaultdict(list)
        for client in pilots:
            fp = client.get("flight_plan")
            aircraft_short = fp.get("aircraft_short") if fp else None
            if not aircraft_short:
                continue
            muted = muted_by(mutes, client.get("callsign"))
            for pattern in type_rules:
                if self._match_type(pattern, aircraft_short):
                    current_matches[pattern].append(
                        dict(client, _muted=True) if muted else client)
        return dict(current_matches)

    def _match_type(self, pattern, aircraft_short):
        if "*" not in pattern:
            return pattern.upper() == aircraft_short.upper()
        regex_pattern = "^" + re.escape(pattern).replace(r"\*", ".*") + "$"
        return re.match(regex_pattern, aircraft_short.upper()) is not None

    def get_display_name(self, guild_id, key, client_data):
        # "Jumbo (CPA123)" for `!typemon add B748 Jumbo`; "B748 (CPA123)"
        # when no name was stored.
        name = (self.load_config(guild_id) or {}).get(key) or key
        return self.name_with_callsign(name, client_data.get("callsign"))

    def rule_label(self, guild_id, key):
        name = (self.load_config(guild_id) or {}).get(key)
        return f"{name} ({key})" if name and name != key else str(key)

    def get_offline_description(self, guild_id, key):
        return f"{key} is offline", f"No pilots currently match {key}"

    @tasks.loop(seconds=15)
    async def type_monitor_loop(self):
        await self.run_monitor_cycle()

    @type_monitor_loop.before_loop
    async def before_loop(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(TypeMonitorLoop(bot))
