# utils/alert_views.py
"""Buttons and small formatting helpers for background watch alerts.

AlertView carries a "Mute 1h" button (Manage Server only, mutes that one
callsign for the guild through the existing csmute store) plus link buttons
to VATSIM Radar and VATSIM stats, and for pilots a Flight plan button
(utils/flight_plan.py). links_view() is the same without the mute button,
for alerts that have ended or monitors the mute list does not cover; it
leaves the Flight plan button off once the pilot has logged off.

Views are in-memory only: after a restart the buttons on older alerts stop
answering, which is fine for alerts that live a few hours at most.
"""

import fnmatch
import logging
import time
from datetime import datetime, timezone
import discord

from .data_manager import add_callsign_mute
from .flight_plan import flight_plan_button

log = logging.getLogger(__name__)

ALERT_VIEW_TIMEOUT = 6 * 3600
MUTE_HOURS = 1


def muted_by(mutes, callsign):
    """True if `callsign` matches any pattern in a mute dict from
    load_callsign_mutes() (same * wildcard rules as is_callsign_muted)."""
    callsign = str(callsign or "").upper()
    return bool(callsign) and any(fnmatch.fnmatchcase(callsign, pat) for pat in mutes)


def alert_links(callsign, cid, is_pilot):
    """[(label, url), ...] for an alert about one connection."""
    links = []
    cs = str(callsign or "").strip()
    cid = str(cid or "").strip()
    if cid.isdigit():
        radar = f"https://vatsim-radar.com/?pilot={cid}" if is_pilot else "https://vatsim-radar.com/"
        links.append(("VATSIM Radar", radar))
        links.append(("Stats", f"https://stats.vatsim.net/stats/{cid}"))
    else:
        links.append(("VATSIM Radar", "https://vatsim-radar.com/"))
    return links


def _add_links(view, links):
    for label, url in links:
        view.add_item(discord.ui.Button(label=label, url=url, style=discord.ButtonStyle.link))


def _add_flight_plan(view, callsign, cid, is_pilot):
    button = flight_plan_button(cid, callsign) if is_pilot else None
    if button is not None:
        view.add_item(button)


def links_view(callsign, cid, is_pilot, flight_plan=False):
    """A view with only the link buttons (never times out, needs no state).
    flight_plan adds the pilot's Flight plan button, for a pilot still online."""
    view = discord.ui.View(timeout=None)
    if flight_plan:
        _add_flight_plan(view, callsign, cid, is_pilot)
    _add_links(view, alert_links(callsign, cid, is_pilot))
    return view


class AlertView(discord.ui.View):
    """Mute 1h + links, attached to a live watch alert."""

    def __init__(self, guild_id, callsign, cid, is_pilot, mutable=True,
                 timeout=ALERT_VIEW_TIMEOUT, mute_fn=None):
        super().__init__(timeout=timeout)
        self.guild_id = guild_id
        self.callsign = str(callsign or "").upper()
        self.cid = cid
        self.is_pilot = is_pilot
        self.message = None
        self._mute_fn = mute_fn or add_callsign_mute
        if not mutable or not self.callsign:
            self.remove_item(self.mute_button)
        _add_flight_plan(self, self.callsign, cid, is_pilot)
        _add_links(self, alert_links(self.callsign, cid, is_pilot))

    @discord.ui.button(label="Mute 1h", style=discord.ButtonStyle.secondary, emoji="\U0001f515")
    async def mute_button(self, interaction, button):
        guild = interaction.guild
        perms = getattr(interaction.user, "guild_permissions", None)
        if guild is None or guild.id != self.guild_id or not (perms and perms.manage_guild):
            await interaction.response.send_message(
                "You need the **Manage Server** permission to mute alerts.", ephemeral=True)
            return
        try:
            self._mute_fn(self.guild_id, self.callsign, MUTE_HOURS)
        except Exception:
            log.exception("mute from alert button failed for %s", self.callsign)
            await interaction.response.send_message("Could not save the mute.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"Muted {self.callsign} for 1 hour.", ephemeral=True)
        button.disabled = True
        button.label = "Muted 1h"
        try:
            await interaction.message.edit(view=self)
        except Exception:
            pass

    def finish(self):
        """Stop listening; the message gets a links-only view instead."""
        self.stop()
        return links_view(self.callsign, self.cid, self.is_pilot)

    async def on_timeout(self):
        if self.message is None:
            return
        try:
            # Timed out while the alert is still live: keep the Flight plan button.
            await self.message.edit(view=links_view(self.callsign, self.cid, self.is_pilot,
                                                    flight_plan=True))
        except Exception:
            pass


def parse_logon(value):
    """Epoch seconds from a datafeed logon_time (ISO 8601), or None."""
    if not value:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        s = str(value).strip().replace("Z", "+00:00")
        # Python < 3.11 rejects more than 6 fractional digits.
        if "." in s:
            head, _, tail = s.partition(".")
            frac = "".join(ch for ch in tail if ch.isdigit())
            rest = tail[len(frac):]
            s = f"{head}.{frac[:6]}{rest}"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def format_duration(seconds):
    """2h14m, 45m, 3d2h. None or negative gives ''."""
    if seconds is None or seconds < 0:
        return ""
    seconds = int(seconds)
    m = seconds // 60
    h, m = divmod(m, 60)
    d, h = divmod(h, 24)
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m:02d}m"
    return f"{m}m"


def online_for(logon_epoch, now=None):
    if not logon_epoch:
        return ""
    now = time.time() if now is None else now
    return format_duration(now - logon_epoch)
