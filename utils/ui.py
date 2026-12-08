# utils/ui.py
"""Small helpers shared by command handlers.

Toggle vocabulary: every on/off switch in the bot takes on | off | status.
Slash commands offer exactly those three as choices (TOGGLE_CHOICES); the
prefix side still accepts the older words (mute/unmute, enable/disable,
true/false, STOP, ...) through parse_toggle(), so nothing anyone has typed
for years stops working.
"""

import discord
from discord import app_commands

ON, OFF, STATUS = "on", "off", "status"

_ON_WORDS = {"on", "enable", "enabled", "unmute", "unmuted", "start", "true", "yes", "1"}
_OFF_WORDS = {"off", "disable", "disabled", "mute", "muted", "stop", "false", "no", "0"}
_STATUS_WORDS = {"status", "state", "show", "?"}

TOGGLE_CHOICES = [
    app_commands.Choice(name="on", value=ON),
    app_commands.Choice(name="off", value=OFF),
    app_commands.Choice(name="status", value=STATUS),
]


def parse_toggle(word, default=STATUS):
    """Map a toggle word to "on", "off" or "status"; None if unrecognized.

    Case-insensitive. None or empty input returns `default`.
    """
    if word is None:
        return default
    w = str(word).strip().lower()
    if not w:
        return default
    if w in _ON_WORDS:
        return ON
    if w in _OFF_WORDS:
        return OFF
    if w in _STATUS_WORDS:
        return STATUS
    return None


def choices(*values):
    """app_commands.Choice list whose names equal their values."""
    return [app_commands.Choice(name=v, value=v) for v in values]


def working(ctx):
    """Typing indicator for a prefix command; nothing for a slash one.

    Slash invocations are already deferred by the before_invoke hook, which
    shows "thinking..."; calling ctx.typing() there would try to defer a
    second time and fail.
    """
    if getattr(ctx, "interaction", None) is not None:
        return _Nothing()
    return ctx.typing()


class _Nothing:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


class ConfirmView(discord.ui.View):
    """Confirm / Cancel buttons usable only by `author_id`."""

    def __init__(self, author_id, timeout=30):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.value = None  # True confirmed, False canceled, None timed out

    async def interaction_check(self, interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who ran this command can answer.", ephemeral=True)
            return False
        return True

    async def _finish(self, interaction, value, text):
        self.value = value
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content=text, view=self)
        self.stop()

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm_button(self, interaction, button):
        await self._finish(interaction, True, "Confirmed.")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(self, interaction, button):
        await self._finish(interaction, False, "Canceled.")


async def confirm(ctx, prompt, timeout=30, ephemeral=True):
    """Ask `prompt` with Confirm/Cancel buttons; True only if confirmed.

    Under slash the question is ephemeral by default. A timeout counts as
    no, and the buttons are disabled with a note.
    """
    view = ConfirmView(ctx.author.id, timeout=timeout)
    kwargs = {"ephemeral": True} if (ephemeral and getattr(ctx, "interaction", None)) else {}
    msg = await ctx.send(prompt, view=view, **kwargs)
    await view.wait()
    if view.value is None:
        for item in view.children:
            item.disabled = True
        try:
            await msg.edit(content=f"{prompt}\n*Timed out, nothing changed.*", view=view)
        except discord.HTTPException:
            pass
        return False
    return bool(view.value)
