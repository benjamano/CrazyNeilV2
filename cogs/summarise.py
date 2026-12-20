import asyncio
import os
import shutil
import tempfile
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

# Summarises recent chat in a channel so nobody has to scroll through 500 messages.
# Runs through the Claude Code CLI (`claude -p`), logged in with a Claude subscription
# via `claude setup-token` -> CLAUDE_CODE_OAUTH_TOKEN in .env. No API key needed.
CLAUDE_BIN = os.getenv("CLAUDE_BIN") or shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
MODEL = os.getenv("SUMMARY_MODEL", "opus")
TIMEOUT_S = 180
MAX_MESSAGES = int(os.getenv("SUMMARY_MAX_MESSAGES", "3000"))
MAX_HOURS = 168  # one week
EMBED_LIMIT = 4096

SYSTEM_PROMPT = """You summarise a Discord group chat for a friend who missed it. \
The group mostly plans activities together, so the most important things are plans \
and decisions: what is happening, when, where, who is going, what was agreed, and \
anything the reader needs to do (reply, pay, bring something, vote). Lead with those.

Then briefly cover anything else notable (big news, running jokes, drama) in a sentence or two.

Write casually, like a mate filling someone in. Use short Discord markdown: a few bold \
headings and bullet points, not long paragraphs. Use people's display names. If something \
is still undecided, say so rather than guessing. If almost nothing happened, just say that \
in one or two lines. Keep the whole thing under 3000 characters."""


def format_message(message: discord.Message) -> str | None:
    parts = []
    if message.clean_content:
        parts.append(message.clean_content)
    for attachment in message.attachments:
        parts.append(f"[attachment: {attachment.filename}]")
    for embed in message.embeds:
        if embed.title:
            parts.append(f"[link: {embed.title}]")
    if message.poll:
        options = ", ".join(a.text for a in message.poll.answers)
        parts.append(f"[poll: {message.poll.question} — options: {options}]")
    if not parts:
        return None

    timestamp = message.created_at.astimezone().strftime("%a %H:%M")
    author = message.author.display_name
    reply = ""
    ref = message.reference.resolved if message.reference else None
    if isinstance(ref, discord.Message):
        reply = f" (replying to {ref.author.display_name})"
    return f"[{timestamp}] {author}{reply}: {' '.join(parts)}"


class Summarise(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _collect(self, channel, hours: int) -> tuple[list[str], bool]:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        lines = []
        # Newest first so that if we hit the cap we keep the most recent chat.
        async for message in channel.history(after=cutoff, limit=MAX_MESSAGES + 1, oldest_first=False):
            if message.author.bot:
                continue
            line = format_message(message)
            if line:
                lines.append(line)
        truncated = len(lines) > MAX_MESSAGES
        lines = lines[:MAX_MESSAGES]
        lines.reverse()
        return lines, truncated

    async def _summarise(self, channel_name: str, hours: int, lines: list[str], truncated: bool) -> str:
        note = " (only the most recent messages are included)" if truncated else ""
        prompt = (f"Here are the last {hours} hours of #{channel_name}{note}:\n\n"
                  f"<chat>\n" + "\n".join(lines) + "\n</chat>\n\nSummarise what I missed.")

        # Empty temp dir as cwd so Claude Code picks up no project files; no tools, no MCP.
        with tempfile.TemporaryDirectory() as workdir:
            proc = await asyncio.create_subprocess_exec(
                CLAUDE_BIN, "-p",
                "--model", MODEL,
                "--system-prompt", SYSTEM_PROMPT,
                "--tools", "",
                "--strict-mcp-config",
                "--no-session-persistence",
                "--output-format", "text",
                cwd=workdir,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), TIMEOUT_S)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError("claude timed out")

        if proc.returncode != 0:
            raise RuntimeError(f"claude exited {proc.returncode}: {err.decode(errors='replace')[-500:]}")
        return out.decode(errors="replace").strip()

    @commands.hybrid_command(name="summarise", aliases=["summarize", "catchup"],
                             description="Summarise what you missed in a channel")
    @app_commands.describe(
        hours="How far back to look, in hours (default 24)",
        channel="Channel to summarise (defaults to this one)",
        public="Post the summary for everyone to see (default: only you can see it)",
    )
    async def summarise(self, ctx: commands.Context, hours: int = 24,
                        channel: discord.TextChannel | None = None, public: bool = False):
        hours = max(1, min(hours, MAX_HOURS))
        channel = channel or ctx.channel

        perms = channel.permissions_for(ctx.author)
        if not (perms.view_channel and perms.read_message_history):
            await ctx.send("You can't see that channel, so neither can I.", ephemeral=True)
            return

        # By default only the caller sees the reply, so no one can give you grief for asking.
        # (Prefix commands like `oioi summarise` can't be private, so they're always public.)
        await ctx.defer(ephemeral=not public)

        try:
            lines, truncated = await self._collect(channel, hours)
        except discord.Forbidden:
            await ctx.send(f"I don't have permission to read {channel.mention}.", ephemeral=not public)
            return

        if not lines:
            await ctx.send(f"Nothing's been said in {channel.mention} in the last {hours}h. You've missed nothing.",
                           ephemeral=not public)
            return

        try:
            summary = await self._summarise(channel.name, hours, lines, truncated)
        except (RuntimeError, OSError) as e:
            print(f"Summary request failed ({type(e).__name__}): {e}")
            await ctx.send("Couldn't reach the AI right now, try again in a bit.", ephemeral=not public)
            return

        if len(summary) > EMBED_LIMIT:
            summary = summary[:EMBED_LIMIT - 1] + "…"

        embed = discord.Embed(
            title=f"What you missed in #{channel.name}",
            description=summary or "Couldn't make sense of that lot.",
            color=discord.Color.purple(),
        )
        footer = f"Last {hours}h · {len(lines)} messages"
        if public:
            footer += f" · requested by {ctx.author.display_name}"
        embed.set_footer(text=footer)
        await ctx.send(embed=embed, ephemeral=not public)


async def setup(bot):
    await bot.add_cog(Summarise(bot))
