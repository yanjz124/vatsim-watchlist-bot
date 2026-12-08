# utils/paginator.py
"""Previous/Next buttons for any list of embeds.

Usage:

    pages = paginate_lines(lines, title="Watchlist", per_page=15)
    await send_paginated(ctx, pages)

One page is sent plainly, with no buttons. More than one gets a Previous /
Next / page-counter row that only the person who ran the command can press,
and the buttons are removed when the view times out.
"""

import discord

DEFAULT_TIMEOUT = 180
# Discord caps an embed description at 4096 characters. Stay clear of it.
MAX_DESCRIPTION = 3900


class EmbedPaginator(discord.ui.View):
    """Flip through `pages` (a list of discord.Embed) by editing one message."""

    def __init__(self, pages, author_id, start=0, timeout=DEFAULT_TIMEOUT):
        super().__init__(timeout=timeout)
        if not pages:
            raise ValueError("EmbedPaginator needs at least one page")
        self.pages = list(pages)
        self.author_id = author_id
        self.index = max(0, min(start, len(self.pages) - 1))
        self.message = None
        self._sync()

    @property
    def current(self):
        return self.pages[self.index]

    def _sync(self):
        last = len(self.pages) - 1
        self.previous_page.disabled = self.index <= 0
        self.next_page.disabled = self.index >= last
        self.counter.label = f"{self.index + 1}/{len(self.pages)}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who ran this command can change its page.", ephemeral=True
            )
            return False
        return True

    async def _go(self, interaction, index):
        self.index = max(0, min(index, len(self.pages) - 1))
        self._sync()
        await interaction.response.edit_message(embed=self.current, view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, self.index - 1)

    @discord.ui.button(label="1/1", style=discord.ButtonStyle.secondary, disabled=True)
    async def counter(self, interaction: discord.Interaction, button: discord.ui.Button):
        pass  # label only

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, self.index + 1)

    async def on_timeout(self):
        if self.message is None:
            return
        try:
            await self.message.edit(view=None)
        except discord.HTTPException:
            # Deleted, or a slash reply whose token expired: nothing to clean.
            pass


async def send_paginated(ctx, pages, start=0, ephemeral=False, timeout=DEFAULT_TIMEOUT):
    """Send `pages` with buttons when there is more than one. Returns the message."""
    pages = list(pages)
    if not pages:
        raise ValueError("send_paginated needs at least one page")
    kwargs = {"ephemeral": True} if (ephemeral and getattr(ctx, "interaction", None)) else {}
    if len(pages) == 1:
        return await ctx.send(embed=pages[0], **kwargs)
    view = EmbedPaginator(pages, ctx.author.id, start=start, timeout=timeout)
    view.message = await ctx.send(embed=view.current, view=view, **kwargs)
    return view.message


def paginate_lines(lines, title, per_page=15, color=None, footer=None, empty="Nothing to show."):
    """Split text lines into embeds of up to `per_page` lines each.

    A page also breaks early if it would pass the description limit, so long
    lines never produce an embed Discord rejects.
    """
    color = color if color is not None else discord.Color.blurple()
    lines = [str(l) for l in lines] or [empty]
    chunks, cur, size = [], [], 0
    for line in lines:
        line = line[:MAX_DESCRIPTION]
        if cur and (len(cur) >= per_page or size + len(line) + 1 > MAX_DESCRIPTION):
            chunks.append(cur)
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        chunks.append(cur)
    pages = []
    for chunk in chunks:
        embed = discord.Embed(title=title, description="\n".join(chunk), color=color)
        if footer:
            embed.set_footer(text=footer)
        pages.append(embed)
    return pages
