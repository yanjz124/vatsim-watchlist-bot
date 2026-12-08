"""Buttons for the lookup commands.

LiveStatusView  -- under a live status card (!callsign, !status, !who on a
                   callsign): Refresh (author only), Watch CID / Watch
                   callsign (Manage Server, adds to this server's
                   watchlists), a Flight plan button (pilots), and links
                   to VATSIM Radar and VATSIM stats. Timeout 300 s; buttons are
                   removed when it expires.

ProfileView     -- under a !who / !cid member profile: Profile, Stats,
                   VATUSA and Live swap the embed in place (author only),
                   plus link buttons. Timeout 180 s.
"""

import logging

import discord

from .connection_kind import PILOT
from .flight_plan import flight_plan_button
from .lookup import radar_url, stats_url

log = logging.getLogger(__name__)

LIVE_TIMEOUT = 300
PROFILE_TIMEOUT = 180


def _link(label, url, row=None):
    return discord.ui.Button(label=label, url=url, style=discord.ButtonStyle.link, row=row)


def add_link_buttons(view, cid=None, callsign=None, kind=None, row=1):
    """Flight plan (pilots only), VATSIM Radar and VATSIM stats.

    The Flight plan button answers anyone who presses it, even under a view
    whose other buttons are limited to the person who ran the command."""
    if kind == PILOT:
        button = flight_plan_button(cid, callsign, row=row)
        if button is not None:
            view.add_item(button)
    view.add_item(_link("VATSIM Radar", radar_url(cid, kind), row=row))
    if cid:
        try:
            view.add_item(_link("VATSIM Stats", stats_url(cid), row=row))
        except (TypeError, ValueError):
            pass


async def _edit(interaction, embed, file, view):
    """Edit the message the button is on, replacing any attachment."""
    attachments = [file] if file else []
    if interaction.response.is_done():
        await interaction.edit_original_response(embed=embed, attachments=attachments, view=view)
    else:
        await interaction.response.edit_message(embed=embed, attachments=attachments, view=view)


async def _remove_buttons(message):
    if message is None:
        return
    try:
        await message.edit(view=None)
    except discord.HTTPException:
        # Deleted, or a slash followup whose token expired.
        pass


class LiveStatusView(discord.ui.View):
    """Refresh / Watch / links under a live status card.

    `fetch` is an async callable returning (embed, file, client, kind) for
    the same lookup the command did (by callsign or by CID); client is
    None when the target has gone offline. `watch` is an async callable
    (interaction, what, cid, callsign) -> reply text, `what` being "cid"
    or "callsign".
    """

    def __init__(self, author_id, fetch, watch, *, cid=None, callsign=None, kind=None,
                 timeout=LIVE_TIMEOUT):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.fetch = fetch
        self.watch = watch
        self.cid = cid
        self.callsign = callsign
        self.kind = kind
        self.message = None
        self._build()

    def _build(self):
        self.clear_items()
        refresh = discord.ui.Button(label="Refresh", emoji="\U0001f504",
                                    style=discord.ButtonStyle.primary, row=0)
        refresh.callback = self._refresh
        self.add_item(refresh)
        if self.cid:
            b = discord.ui.Button(label="Watch CID", style=discord.ButtonStyle.secondary, row=0)
            b.callback = self._watch_cid
            self.add_item(b)
        if self.callsign:
            b = discord.ui.Button(label="Watch callsign", style=discord.ButtonStyle.secondary, row=0)
            b.callback = self._watch_callsign
            self.add_item(b)
        add_link_buttons(self, self.cid, self.callsign, self.kind, row=1)

    async def _refresh(self, interaction: discord.Interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who ran this command can refresh it.", ephemeral=True)
            return
        await interaction.response.defer()
        try:
            embed, file, client, kind = await self.fetch()
        except Exception:
            log.exception("live refresh failed")
            await interaction.followup.send("Could not refresh right now.", ephemeral=True)
            return
        if client:
            self.cid = client.get("cid", self.cid)
            self.callsign = client.get("callsign", self.callsign)
            self.kind = kind or self.kind
            self._build()
        await _edit(interaction, embed, file, self)

    async def _watch(self, interaction, what):
        if interaction.guild is None:
            await interaction.response.send_message(
                "Watchlists are per server; use this in a server.", ephemeral=True)
            return
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and perms.manage_guild):
            await interaction.response.send_message(
                "You need the **Manage Server** permission to add to this server's watchlist.",
                ephemeral=True)
            return
        try:
            text = await self.watch(interaction, what, self.cid, self.callsign)
        except Exception:
            log.exception("watch button failed")
            text = "Could not update the watchlist."
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    async def _watch_cid(self, interaction: discord.Interaction):
        await self._watch(interaction, "cid")

    async def _watch_callsign(self, interaction: discord.Interaction):
        await self._watch(interaction, "callsign")

    async def on_timeout(self):
        await _remove_buttons(self.message)


class ProfileView(discord.ui.View):
    """Swap a member profile between its pages in place.

    `pages` maps "profile", "stats", "vatusa" to a discord.Embed (or None
    to hide that button). `live` is an async callable returning
    (embed, file) for the current live card, or None when offline.
    """

    LABELS = (("profile", "Profile"), ("stats", "Stats"), ("vatusa", "VATUSA"))

    def __init__(self, author_id, pages, *, cid, callsign=None, kind=None, live=None,
                 timeout=PROFILE_TIMEOUT):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.pages = {k: v for k, v in pages.items() if v is not None}
        self.cid = cid
        self.callsign = callsign
        self.kind = kind
        self.live = live
        self.current = "profile"
        self.message = None
        self._build()

    def _build(self):
        self.clear_items()
        for key, label in self.LABELS:
            if key not in self.pages:
                continue
            b = discord.ui.Button(label=label, row=0, disabled=(key == self.current),
                                  style=discord.ButtonStyle.primary if key == self.current
                                  else discord.ButtonStyle.secondary)
            b.callback = self._make_page_cb(key)
            self.add_item(b)
        if self.live is not None:
            b = discord.ui.Button(label="Live", emoji="\U0001f504" if self.current == "live" else None,
                                  row=0, style=discord.ButtonStyle.success)
            b.callback = self._live
            self.add_item(b)
        add_link_buttons(self, self.cid, self.callsign, self.kind, row=1)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who ran this command can switch pages.", ephemeral=True)
            return False
        return True

    def _make_page_cb(self, key):
        async def cb(interaction: discord.Interaction):
            self.current = key
            self._build()
            await _edit(interaction, self.pages[key], None, self)
        return cb

    async def _live(self, interaction: discord.Interaction):
        await interaction.response.defer()
        try:
            result = await self.live()
        except Exception:
            log.exception("profile live view failed")
            result = None
        if not result:
            self.current = "profile"
            self._build()
            await interaction.followup.send("They are not connected right now.", ephemeral=True)
            await _edit(interaction, self.pages["profile"], None, self)
            return
        embed, file = result
        self.current = "live"
        self._build()
        await _edit(interaction, embed, file, self)

    async def on_timeout(self):
        await _remove_buttons(self.message)
