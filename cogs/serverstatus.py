import os
import aiohttp
import discord
from datetime import datetime, timezone
from discord.ext import commands, tasks
from dotenv import load_dotenv
from services.mcping import ping_server

load_dotenv()

# Keeps ONE message in a channel up to date with the Minecraft server's player count.
STATUS_CHANNEL_ID = int(os.getenv("MC_STATUS_CHANNEL_ID", "723280384460062833"))
STATUS_HOST = os.getenv("MC_STATUS_HOST", "mc.benjaminmercer.co.uk")
STATUS_PORT = int(os.getenv("MC_STATUS_PORT", "25565"))
DISPLAY_ADDRESS = os.getenv("MC_STATUS_DISPLAY_ADDRESS", "mc.benjaminmercer.co.uk")
MESSAGE_ID_FILE = "statusMessageId.txt"
EMBED_TITLE = "Minecraft Server Status"
# LAN-only endpoint on the Minecraft container (mc-weather.service). Set to "" to disable.
WEATHER_URL = os.getenv("MC_WEATHER_URL", "http://192.168.0.118:8101/weather")

WEATHER_LABELS = {
    "clear": ("☀️ Clear", "rain in"),
    "rain": ("🌧️ Raining", "clears in"),
    "thunder": ("⛈️ Thunderstorm", "clears in"),
}


async def fetch_weather() -> dict | None:
    if not WEATHER_URL:
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session:
            async with session.get(WEATHER_URL) as resp:
                if resp.status != 200:
                    return None
                return await resp.json()
    except Exception as e:
        print(f"Minecraft weather fetch failed ({type(e).__name__}): {e}")
        return None


def format_weather(weather: dict) -> str:
    label, change_word = WEATHER_LABELS.get(weather.get("weather"), ("❔ Unknown", None))
    seconds = weather.get("changes_in_s")
    # Game time only passes while someone is online (the server pauses when empty).
    if change_word and seconds:
        minutes = max(1, round(seconds / 60))
        label += f" ({change_word} ~{minutes} min)"
    return label


def build_embed(status: dict | None, weather: dict | None = None) -> discord.Embed:
    now = datetime.now(timezone.utc)

    if status is None:
        embed = discord.Embed(title=EMBED_TITLE, color=discord.Color.red())
        embed.add_field(name="Status", value="🔴 Server offline", inline=True)
    else:
        players = status.get("players", {}) or {}
        online = players.get("online", 0)
        maximum = players.get("max", 0)
        names = sorted((p.get("name", "?") for p in players.get("sample", []) or []), key=str.lower)

        embed = discord.Embed(title=EMBED_TITLE, color=discord.Color.green())
        embed.add_field(name="Status", value="🟢 Online", inline=True)
        embed.add_field(name="Players", value=f"{online}/{maximum}", inline=True)
        embed.add_field(name="Version", value=(status.get("version", {}) or {}).get("name", "?"), inline=True)
        if weather:
            embed.add_field(name="Weather", value=format_weather(weather), inline=False)
        if names:
            listed = "\n".join(f"- {discord.utils.escape_markdown(n)}" for n in names)
            if online > len(names):
                listed += f"\n…and {online - len(names)} more"
            embed.add_field(name="Online now", value=listed[:1024], inline=False)

    embed.add_field(name="Address", value=f"`{DISPLAY_ADDRESS}`", inline=False)
    embed.add_field(name="Last updated", value=f"<t:{int(now.timestamp())}:R>", inline=False)
    embed.timestamp = now
    return embed


class ServerStatus(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.message: discord.Message | None = None
        self.update_status.start()

    def cog_unload(self):
        self.update_status.cancel()

    def _save_message_id(self, message_id: int):
        with open(MESSAGE_ID_FILE, "w") as f:
            f.write(str(message_id))

    def _load_message_id(self) -> int | None:
        try:
            with open(MESSAGE_ID_FILE) as f:
                return int(f.read().strip())
        except (FileNotFoundError, ValueError):
            return None

    async def _get_or_create_message(self, embed: discord.Embed) -> discord.Message:
        channel = self.bot.get_channel(STATUS_CHANNEL_ID) or await self.bot.fetch_channel(STATUS_CHANNEL_ID)

        # 1. Message ID saved from a previous run
        message_id = self._load_message_id()
        if message_id:
            try:
                return await channel.fetch_message(message_id)
            except discord.NotFound:
                pass

        # 2. Our own status message somewhere in recent history (e.g. ID file lost)
        async for message in channel.history(limit=100):
            if message.author == self.bot.user and message.embeds and message.embeds[0].title == EMBED_TITLE:
                self._save_message_id(message.id)
                return message

        # 3. Nothing found: post a fresh one
        message = await channel.send(embed=embed)
        self._save_message_id(message.id)
        return message

    @tasks.loop(minutes=1)
    async def update_status(self):
        try:
            status = await ping_server(STATUS_HOST, STATUS_PORT)
        except Exception as e:
            print(f"Minecraft status ping failed ({type(e).__name__}): {e}")
            status = None

        weather = await fetch_weather() if status is not None else None
        embed = build_embed(status, weather)

        try:
            if self.message is None:
                self.message = await self._get_or_create_message(embed)
            await self.message.edit(content=None, embed=embed)
        except discord.NotFound:
            # Someone deleted the message: recreate it next loop
            self.message = None
        except Exception as e:
            print(f"Failed to update Minecraft status message: {e}")

    @update_status.before_loop
    async def before_update_status(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(ServerStatus(bot))
