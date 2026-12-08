# bot.py
import asyncio
import difflib
import logging

import discord
from discord import app_commands
from discord.ext import commands
from config import DISCORD_TOKEN
from utils import start_transceivers_cache, close_session

log = logging.getLogger(__name__)

# Intents.all() requests every privileged intent, which Discord only grants
# an unverified bot in a handful of servers. Ask for what we actually use:
# message_content for the ! prefix commands, guilds for channel resolution.
intents = discord.Intents.default()
intents.message_content = True



class CoreBot(commands.Bot):
    async def close(self):
        try:
            await super().close()
        finally:
            # The process-wide aiohttp session (utils.http). A deployment
            # with its own Bot must do the same in its close().
            await close_session()


bot = CoreBot(command_prefix='!',
              intents=intents,
              case_insensitive=True
              )


@bot.before_invoke
async def defer_slash_invocations(ctx):
    """Buy time for every slash invocation, once, centrally.

    Discord kills an interaction that goes 3 seconds without a response, and
    most commands do a network lookup first. Deferring turns that into a
    "thinking..." state so ctx.send() works the same under / as under !.

    A command whose replies only matter to the invoker (confirmations,
    status views, owner tools) sets extras={"ephemeral": True}; the defer
    then goes out ephemeral and so does the first followup, which inherits
    it. Commands that send more than one message pass ephemeral=True on the
    later sends themselves.

    Prefix invocations have no interaction and are left alone.
    """
    if ctx.interaction is None:
        return
    try:
        await ctx.defer(ephemeral=bool(ctx.command.extras.get("ephemeral")))
    except discord.HTTPException as e:
        # Already answered, or the interaction expired before we got here.
        log.warning("could not defer /%s: %s", ctx.command, e)


def suggest_command(bot, invoked):
    """Closest visible command name or alias to `invoked`, or None.

    Only a close match counts, so ordinary chat that happens to start with
    "!" stays unanswered.
    """
    word = str(invoked or "").strip().lower()
    if not word or len(word) > 32:
        return None
    names = [name for name, cmd in getattr(bot, "all_commands", {}).items()
             if not getattr(cmd, "hidden", False)]
    match = difflib.get_close_matches(word, names, n=1, cutoff=0.75)
    return match[0] if match else None


def usage_text(ctx):
    """'!cidmon add <entries>' for the command that was run."""
    cmd = getattr(ctx, "command", None)
    if cmd is None:
        return ""
    sig = getattr(cmd, "signature", "") or ""
    return f"!{cmd.qualified_name} {sig}".strip()


def _unwrap(error):
    """Peel CommandInvokeError / HybridCommandError down to the cause."""
    seen = set()
    while id(error) not in seen:
        seen.add(id(error))
        inner = getattr(error, "original", None)
        if inner is None:
            break
        error = inner
    return error


@bot.event
async def on_command_error(ctx, error):
    """Tell the invoker why a command refused to run; log everything else.

    Without this a failed check (Manage Server, server-only, owner-only) is
    silent: a prefix command does nothing and a slash command shows "the
    application did not respond".
    """
    error = _unwrap(error)

    if isinstance(error, commands.CommandNotFound):
        # "Did you mean" only for a close match; otherwise stay silent.
        match = suggest_command(getattr(ctx, "bot", None) or bot, getattr(ctx, "invoked_with", None))
        if match:
            try:
                await ctx.send(f"Unknown command. Did you mean `!{match}`?")
            except discord.HTTPException:
                pass
        return
    if isinstance(error, (commands.MissingPermissions, app_commands.MissingPermissions)):
        if "manage_guild" in error.missing_permissions:
            text = "You need the **Manage Server** permission to do that."
        else:
            text = f"You're missing permission(s): {', '.join(error.missing_permissions)}."
    elif isinstance(error, (commands.NoPrivateMessage, app_commands.NoPrivateMessage)):
        text = "That command only works in a server."
    elif isinstance(error, (commands.CheckFailure, app_commands.CheckFailure)):
        text = "You're not allowed to use that command."
    elif isinstance(error, commands.MissingRequiredArgument):
        usage = usage_text(ctx)
        text = f"Missing `{error.param.name}`."
        if usage:
            text += f" Usage: `{usage}`"
    elif isinstance(error, commands.UserInputError):
        text = str(error)
    else:
        log.error("command %s failed", ctx.command,
                  exc_info=(type(error), error, error.__traceback__))
        text = "Something went wrong running that command."

    try:
        await ctx.send(text, ephemeral=True)
    except discord.HTTPException:
        pass

extensions = [
    "extensions.guild_setup",
    "extensions.core",
    "extensions.vatsim",
    "extensions.cid_monitor",
    "extensions.cid_monitor_loop",
    "extensions.callsign_monitor",
    "extensions.callsign_monitor_loop",
    "extensions.faa_adv_monitor",
    "extensions.faa_restrictions",
    "extensions.system_stats",
    "extensions.admin_install",
    "extensions.coc_monitor",
    "extensions.coc_monitor_loop",
    "extensions.newcid_monitor",
    "extensions.newcid_monitor_loop",
    "extensions.type_monitor",
    "extensions.type_monitor_loop",
    "extensions.workload",
    "extensions.atis",
    "extensions.atis_monitor_loop"
]

async def main():
    # bot.start() (unlike bot.run()) configures no logging; without this
    # only warnings and errors would reach the journal.
    discord.utils.setup_logging(level=logging.INFO)
    if not DISCORD_TOKEN:
        raise ValueError("DISCORD_TOKEN is not set in environment variables or config")
    for ext in extensions:
        await bot.load_extension(ext)

    # Start the transceivers cache
    start_transceivers_cache()

    await bot.start(DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
