"""Owner-only remote control over SSH, from one channel.

`!<prefix> <words>` runs `ssh <target> <words>` and posts what comes back. The cog knows
nothing about the machine on the other end: the remote decides which words it accepts and
which ones need a confirm. Contract with the remote:
  * exit 10 with a first line `CONFIRM: <what will happen>` = "ask first": the cog shows a
    Confirm button that re-sends the same words + ` --confirmed`.
  * exit 255 = ssh itself failed (unreachable, auth).
Only lowercase a-z, 0-9, spaces and '-' are sent, never with a leading '-' (the remote
checks the charset too).

env (credentials.env):
  REMOTE_SSH_TARGET  an alias from ~/.ssh/config (unset = this cog stays off)
  REMOTE_PREFIX      the command word, default "remote"  ->  !remote status
  REMOTE_CHANNEL_ID  the one channel it listens in (unset = this cog stays off; keep it private)
  OWNER_ID           the only user it answers
"""
import asyncio
import logging
import os
import re

import discord
from discord.ext import commands

log = logging.getLogger(__name__)

OWNER_ID = int(os.getenv("OWNER_ID", "0"))
TARGET = os.getenv("REMOTE_SSH_TARGET", "")
PREFIX = os.getenv("REMOTE_PREFIX", "remote")
CHANNEL_ID = int(os.getenv("REMOTE_CHANNEL_ID", "0") or 0)

TIMEOUT = 120          # some checks on the remote take a while
CONFIRM_EXIT = 10
SSH_FAILED = 255
CONFIRM_SECONDS = 30

# No leading '-': OpenSSH keeps parsing options AFTER the host ("-o proxycommand …" would
# run locally). run_remote also passes "--" before the target.
_WORDS = re.compile(r"(?:[a-z0-9][a-z0-9 -]{0,99})?")

C_OK, C_ERR, C_WARN = 0x50FA7B, 0xFF5555, 0xFFB86C


def valid_words(s: str) -> bool:
    return bool(_WORDS.fullmatch(s))


def chunk(text: str, limit: int = 1900) -> list[str]:
    """Split output into code-block-sized parts, on line breaks where possible."""
    text = text.replace("```", "ˋˋˋ")  # a stray fence would break the code block
    parts, cur = [], ""
    for line in text.splitlines() or [""]:
        while len(line) > limit:                     # one very long line
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + 1 + len(line) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur or not parts:
        parts.append(cur)
    return parts


async def run_remote(words: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "ssh", "--", TARGET, words,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, f"no answer after {TIMEOUT}s"
    return proc.returncode, out.decode(errors="replace").strip()


async def send_result(channel, rc: int, out: str):
    if rc == SSH_FAILED:
        out = "can't reach the remote (ssh failed):\n" + out
    elif rc not in (0, CONFIRM_EXIT):
        out = f"[exit {rc}]\n{out}"
    for part in chunk(out or "(no output)"):
        await channel.send(f"```\n{part}\n```")


class ConfirmView(discord.ui.View):
    def __init__(self, words: str, prompt: str):
        super().__init__(timeout=CONFIRM_SECONDS)
        self.words = words
        self.prompt = prompt
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == OWNER_ID

    def _close(self):
        self.stop()
        for item in self.children:
            item.disabled = True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button):
        self._close()
        await interaction.response.edit_message(
            embed=discord.Embed(description=f"{self.prompt}\n\n**running…**", color=C_WARN), view=self)
        log.info("remote: %s --confirmed", self.words)
        async with interaction.channel.typing():
            rc, out = await run_remote(f"{self.words} --confirmed")
        await send_result(interaction.channel, rc, out)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button):
        self._close()
        await interaction.response.edit_message(
            embed=discord.Embed(description=f"{self.prompt}\n\ncancelled — nothing changed", color=C_OK), view=self)

    async def on_timeout(self):
        self._close()
        if self.message:
            try:
                await self.message.edit(
                    embed=discord.Embed(description=f"{self.prompt}\n\nexpired — nothing changed", color=C_OK), view=self)
            except discord.HTTPException:
                pass


class Remote(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.trigger = f"!{PREFIX}".lower()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.author.id != OWNER_ID:
            return
        # lower first: phone keyboards turn "!vpn" into "!Vpn"
        content = message.content.strip().lower()
        if not (content == self.trigger or content.startswith(self.trigger + " ")):
            return
        if message.channel.id != CHANNEL_ID:
            log.info("remote: ignored, not the remote channel")
            return
        words = " ".join(content[len(self.trigger):].split()) or "help"
        if not valid_words(words):
            await message.reply("only a-z, 0-9, spaces and - (max 100 chars)")
            return

        log.info("remote: %s", words)
        async with message.channel.typing():
            rc, out = await run_remote(words)

        if rc == CONFIRM_EXIT and out.startswith("CONFIRM: "):
            prompt = out.splitlines()[0][len("CONFIRM: "):]
            view = ConfirmView(words, prompt)
            view.message = await message.reply(
                embed=discord.Embed(title=f"{PREFIX} {words}", description=prompt, color=C_ERR), view=view)
            return
        await send_result(message.channel, rc, out)


async def setup(bot: commands.Bot):
    if not TARGET or not CHANNEL_ID:
        log.warning("remote: REMOTE_SSH_TARGET or REMOTE_CHANNEL_ID is not set; cog not loaded")
        return
    await bot.add_cog(Remote(bot))
