# extensions/core.py

import os
import sys
import asyncio
import subprocess
import re
import hashlib
from typing import Optional
import discord
from discord import app_commands
from discord.ext import commands, tasks
from config import ADMIN_ID, CHANNEL_ID
from utils.data_manager import load_all, save_all
import aiohttp
from utils.data_manager import load_json
from utils import load_banned_words, load_triggers, get_cid_to_monitor
from utils import save_banned_words, save_triggers, save_cid_monitor
from datetime import timedelta
from discord.utils import utcnow

banned_words = {}
banned_word_triggers = {}
decay_control = {'active': True}


class Core(commands.Cog):
    REQ_HASH_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".requirements_hash")

    def __init__(self, bot):
        self.bot = bot
        self.save_data_periodically.start()

    async def cog_unload(self):
        self.save_data_periodically.cancel()

    async def _install_requirements_if_needed(self, ctx, force=False):
        """Install pip requirements only if requirements.txt has changed since last install."""
        req_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "requirements.txt")
        if not os.path.exists(req_path):
            await ctx.send("No requirements.txt found; skipping pip install.")
            return

        # Hash current requirements.txt
        with open(req_path, "rb") as f:
            current_hash = hashlib.md5(f.read()).hexdigest()

        # Compare to last installed hash
        if not force and os.path.exists(self.REQ_HASH_FILE):
            with open(self.REQ_HASH_FILE, "r") as f:
                stored_hash = f.read().strip()
            if stored_hash == current_hash:
                await ctx.send("Requirements unchanged — skipping pip install.")
                return

        await ctx.send("Installing new/changed requirements...")
        pip_res = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "pip", "install", "-r", req_path],
            capture_output=True, text=True
        )
        pip_out = (pip_res.stdout or "") + ("\n" + pip_res.stderr if pip_res.stderr else "")

        if pip_res.returncode != 0:
            await ctx.send(f"Pip install FAILED:\n```{pip_out[:1800]}```")
            return

        # Save hash on success
        with open(self.REQ_HASH_FILE, "w") as f:
            f.write(current_hash)

        # Report only if new packages were actually installed
        installed = []
        m = re.search(r"Successfully installed (.+)", pip_out)
        if m:
            installed = m.group(1).strip().split()
        else:
            m2 = re.search(r"Installing collected packages: (.+)", pip_out)
            if m2:
                installed = [p.strip().strip(',') for p in m2.group(1).split(',') if p.strip()]

        if installed:
            cleaned = []
            for tok in installed:
                tok = tok.strip().strip(',')
                mname = re.match(r"^([A-Za-z0-9_.+-]+)", tok)
                cleaned.append(mname.group(1) if mname else tok)
            await ctx.send(f"Pip installed: {', '.join(cleaned)}")
        else:
            await ctx.send("All requirements already satisfied.")

    @commands.Cog.listener()
    async def on_ready(self):
        print(f"Logged in as {self.bot.user}")
        self.load_data()

        if not hasattr(self.bot, 'session'):
            self.bot.session = aiohttp.ClientSession()


    @staticmethod
    async def _is_member_of(guild, user_id):
        """True if user_id is a member of guild (cache first, then the API)."""
        if guild is None:
            return False
        if guild.get_member(user_id) is not None:
            return True
        try:
            await guild.fetch_member(user_id)
            return True
        except discord.NotFound:
            return False
        except discord.HTTPException as e:
            print(f"DM forward: member lookup failed for {user_id}: {e}")
            return False

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot:
            return

        # Forward non-command DMs only
        if isinstance(message.channel, discord.DMChannel) and not message.content.startswith("!"):
            channel = self.bot.get_channel(CHANNEL_ID)
            # Only forward DMs from members of that channel's server, so
            # people who share a different server with the bot cannot post
            # into this one.
            if channel and await self._is_member_of(getattr(channel, "guild", None), message.author.id):
                embed = discord.Embed(
                    description=f"From: {message.author.mention}\n\n{message.content}",
                    timestamp=utcnow(),
                    color=discord.Color.green()
                )
                embed.set_author(name=str(message.author), icon_url=message.author.display_avatar.url)

                if message.attachments:
                    files = [await attachment.to_file() for attachment in message.attachments]
                    await channel.send(embed=embed, files=files)
                else:
                    await channel.send(embed=embed)

    @commands.command(name="dm")
    async def dm_command(self, ctx, user_or_name: Optional[str] = None, *, content: Optional[str] = None):
        """Send a DM to a user. Usage: !dm @user <message>"""

        if user_or_name is None or content is None:
            return await ctx.send("Usage: !dm @User <message>")

        if ctx.guild is not None:
            # In a server, only members of that server can be targeted.
            try:
                user = await commands.MemberConverter().convert(ctx, user_or_name)
            except commands.MemberNotFound:
                return await ctx.send(f"User '{user_or_name}' not found.")
        else:
            # From a DM there is no server to scope to, so only the bot
            # admin may use it.
            if ctx.author.id != ADMIN_ID:
                return await ctx.send("Only the bot admin can use !dm outside a server.")
            try:
                user = await commands.UserConverter().convert(ctx, user_or_name)
            except commands.UserNotFound:
                return await ctx.send(f"User '{user_or_name}' not found.")

        if not content.strip():
            return await ctx.send("Please include a message to send.")

        await ctx.send(await self._deliver_dm(ctx.author, user, content))

    @app_commands.command(name="dm", description="Send a DM to a member of this server")
    @app_commands.describe(user="Who to message", message="What to send")
    async def dm_slash(self, interaction: discord.Interaction, user: discord.User, message: str):
        """Slash version of !dm. Every reply is ephemeral, so nothing shows
        in the channel.

        A plain app command rather than a hybrid one on purpose: the bot's
        global before_invoke hook defers hybrid interactions publicly, which
        would make the replies visible to everyone.
        """
        await interaction.response.defer(ephemeral=True, thinking=True)

        async def reply(text):
            await interaction.followup.send(text, ephemeral=True)

        if interaction.guild is not None:
            # Same rule as !dm: only members of this server can be targeted.
            if not await self._is_member_of(interaction.guild, user.id):
                return await reply(f"User '{user}' not found.")
        elif interaction.user.id != ADMIN_ID:
            return await reply("Only the bot admin can use /dm outside a server.")

        if not message.strip():
            return await reply("Please include a message to send.")

        await reply(await self._deliver_dm(interaction.user, user, message))

    @staticmethod
    async def _deliver_dm(author, user, content):
        """DM content to user on behalf of author; return the status line."""
        try:
            embed = discord.Embed(
                description=f"From: {author.mention}\n\n{content}",
                timestamp=utcnow(),
                color=discord.Color.green()
            )
            embed.set_author(name=str(author), icon_url=author.display_avatar.url)

            await user.send(embed=embed)
            return f"Message sent to {user.name}."
        except Exception as e:
            return f"Failed to send message: {e}"

    @tasks.loop(minutes=60)
    async def save_data_periodically(self):
        self.save_data()

    def save_data(self):
        save_all()
        print("Data saved successfully.")

    def load_data(self):
        global banned_words, banned_word_triggers

        try:
            state = load_all()
            banned_words.update(state.get('banned_words', {}))
            banned_word_triggers.update(state.get('banned_word_triggers', {}))
            print("Data loaded successfully.")
        except Exception as e:
            print(f"Error loading data: {e}")

    @commands.command()
    async def update(self, ctx):
        """Pull latest code from GitHub (admin only)"""
        if ctx.author.id != ADMIN_ID:
            await ctx.send("Unauthorized.")
            return
        # Run git pull in a thread to avoid blocking
        git_res = await asyncio.to_thread(subprocess.run, ["git", "pull"], capture_output=True, text=True)
        git_out = (git_res.stdout or "") + ("\n" + git_res.stderr if git_res.stderr else "")
        await ctx.send(f"Git pull result:\n```{git_out[:1900]}```")

        await self._install_requirements_if_needed(ctx)

    @commands.command()
    async def restartlinux(self, ctx):
        """Update and restart the bot on Linux (admin only)."""
        if ctx.author.id != ADMIN_ID:
            await ctx.send("Unauthorized.")
            return
        # Run git pull
        result = await asyncio.to_thread(
            subprocess.run,
            ["git", "pull"],
            capture_output=True,
            text=True,
        )

        pull_output = (result.stdout or "").strip()
        if result.stderr:
            pull_output += "\n" + result.stderr.strip()

        await ctx.send(f"Git pull result:\n```{pull_output[:1800]}```")

        if "Already up to date" not in pull_output:
            # Show recent commits
            log_result = subprocess.run(
                ["git", "log", "--oneline", "-3"],
                capture_output=True,
                text=True,
            )
            log_output = log_result.stdout.strip()
            if log_output:
                await ctx.send(f"Recent commits:\n```{log_output}```")

            # Show changed files summary
            stat_result = subprocess.run(
                ["git", "diff", "--stat", "HEAD~3..HEAD"],
                capture_output=True,
                text=True,
            )
            stat_output = stat_result.stdout.strip()
            if stat_output:
                await ctx.send(f"Changes summary:\n```{stat_output}```")

        self.save_data()
        await self._install_requirements_if_needed(ctx)

        # Trigger systemd restart
        await ctx.send("Restarting bot via systemd...")
        os._exit(1)  # systemd sees this as a failure → restarts bot

    @commands.command()
    async def shutdown(self, ctx):
        """Shut down the bot (admin only)"""
        if ctx.author.id != ADMIN_ID:
            await ctx.send("You are not authorized to shut me down.")
            return

        self.save_data()
        await ctx.send("Shutting down...")
        await self.bot.close()

    @commands.command()
    async def loadext(self, ctx, ext_name: str):
        """Load an extension at runtime (admin only)"""
        if ctx.author.id != ADMIN_ID:
            await ctx.send("You are not authorized to load extensions.")
            return

        try:
            await self.bot.load_extension(ext_name)
            await ctx.send(f"Loaded extension: {ext_name}")
        except Exception as e:
            await ctx.send(f"Failed to load extension {ext_name}: {e}")

    @commands.command()
    async def unloadext(self, ctx, ext_name: str):
        """Unload an extension at runtime (admin only)"""
        if ctx.author.id != ADMIN_ID:
            await ctx.send("You are not authorized to unload extensions.")
            return

        try:
            await self.bot.unload_extension(ext_name)
            await ctx.send(f"Unloaded extension: {ext_name}")
        except Exception as e:
            await ctx.send(f"Failed to unload extension {ext_name}: {e}")

    @commands.command()
    async def restart(self, ctx):
        """Update and restart the bot (admin only)"""
        if ctx.author.id != ADMIN_ID:
            await ctx.send("Unauthorized.")
            return
        # Run git pull
        result = await asyncio.to_thread(subprocess.run, ["git", "pull"], capture_output=True, text=True)
        pull_output = (result.stdout or "").strip()
        if result.stderr:
            pull_output += "\n" + result.stderr.strip()
        await ctx.send(f"Git pull result:\n```{pull_output[:1800]}```")
        
        if "Already up to date" not in pull_output:
            # Show what changed
            log_result = subprocess.run(["git", "log", "--oneline", "-3"], capture_output=True, text=True)
            log_output = log_result.stdout.strip()
            if log_output:
                await ctx.send(f"Recent commits:\n```{log_output}```")
            
            stat_result = subprocess.run(["git", "diff", "--stat", "HEAD~3..HEAD"], capture_output=True, text=True)
            stat_output = stat_result.stdout.strip()
            if stat_output:
                await ctx.send(f"Changes summary:\n```{stat_output}```")

        self.save_data()
        await self._install_requirements_if_needed(ctx)

        await ctx.send("Updating and restarting...")
        # Exit non-zero so the supervisor brings us back up. bot.close() on its
        # own lets main() return with status 0, which Restart=on-failure reads
        # as a clean finish -- so !restart pulled the new code and then left
        # the bot down until someone started it by hand.
        #
        # !shutdown keeps the clean exit on purpose: that is the difference
        # between "restart me" and "stop me", and it is what lets the unit stay
        # on Restart=on-failure rather than Restart=always (which would make
        # !shutdown impossible).
        os._exit(1)


async def setup(bot):
    await bot.add_cog(Core(bot))
