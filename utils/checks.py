# utils/checks.py
"""Shared command checks.

Two tiers of authority exist in this bot:

  * Bot admin -- the single Discord user in config.ADMIN_ID. Gates anything
    that controls the host process or affects every server at once (update,
    restart, extension loading, the shared CID tracker). Use
    @bot_admin_only().

  * Server manager -- anyone with Manage Server in the guild the command runs
    in. Gates per-server configuration and watchlist edits. Use
    @commands.has_guild_permissions(manage_guild=True) on commands that only
    mutate, and require_manage_guild(ctx) inside commands that mix a public
    read-only view with a mutating action (e.g. `!a1mon list` vs
    `!a1mon add`), so the read-only half stays open to everyone.
"""

from discord.ext import commands

import config


def is_bot_admin(user_id):
    """True if user_id is the configured bot owner.

    Read at call time rather than import time so the value config ends up
    with (including a deployment's own config.py shadowing core's) is the
    one that counts. ADMIN_ID unset (0) matches nobody: an unconfigured bot
    is locked, not open.
    """
    admin_id = getattr(config, "ADMIN_ID", 0)
    return bool(admin_id) and user_id == admin_id


def _bot_admin_predicate(ctx):
    return is_bot_admin(ctx.author.id)


def bot_admin_only():
    """Check: only the bot owner (config.ADMIN_ID) may run this command.

    Fails with a plain CheckFailure, which the error handler reports as
    "not allowed".
    """
    return commands.check(_bot_admin_predicate)


def require_manage_guild(ctx, allow_dm=False):
    """Raise unless the invoker has Manage Server here.

    For commands whose read-only path is open to everyone but whose mutating
    path is not. Raises the same exceptions as
    commands.has_guild_permissions(manage_guild=True), so the error handler
    reports both the same way.

    allow_dm: let the call through in a DM, for commands that scope their
    state to the DM channel and have no server to protect there.
    """
    if ctx.guild is None:
        if allow_dm:
            return
        raise commands.NoPrivateMessage()
    perms = getattr(ctx.author, "guild_permissions", None)
    if perms is None or not perms.manage_guild:
        raise commands.MissingPermissions(["manage_guild"])
