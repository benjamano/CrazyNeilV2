import os
import re
import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

# /buzz - lets friends get Ben's attention at home. Crazy Neil POSTs the caller's name to a
# Home Assistant webhook, and every Echo announces "<name> on Discord is trying to get hold of you".
# Only the name is sent; the sentence is fixed in HA (packages/discord_buzz.yaml), so nobody can
# make the Echos say anything else. HA also enforces quiet hours, guest mode, Ben being home and a 1-minute limit.
WEBHOOK_URL = os.getenv("HA_BUZZ_WEBHOOK_URL", "")
TZ = ZoneInfo("Europe/London")
QUIET_START = dtime(23, 0)
QUIET_END = dtime(7, 0)
USER_COOLDOWN_S = 10 * 60   # each person can buzz once every 10 minutes
GLOBAL_COOLDOWN_S = 60      # and the house gets at most one buzz a minute
MAX_NAME_LEN = 32


def in_quiet_hours(now: datetime | None = None) -> bool:
    t = (now or datetime.now(TZ)).time()
    return t >= QUIET_START or t < QUIET_END


def spoken_name(member: discord.abc.User) -> str:
    """Display name cut down to something safe and sensible for Alexa to read out."""
    for candidate in (member.display_name, member.name):
        clean = re.sub(r"[^A-Za-z0-9 '._-]", "", candidate or "").strip()
        clean = re.sub(r"[\s_.]+", " ", clean)[:MAX_NAME_LEN].strip()  # "jack_w" -> "jack w" when spoken
        if clean:
            return clean
    return "Someone"


def wait_text(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes} min" if minutes else f"{int(seconds) + 1}s"


class Buzz(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.last_by_user: dict[int, float] = {}
        self.last_global = 0.0

    @commands.hybrid_command(name="buzz", aliases=["ping", "oi"],
                             description="Get Ben's attention - announces your name on the Alexas at his house")
    async def buzz(self, ctx: commands.Context):
        if ctx.author.bot:
            return
        if not WEBHOOK_URL:
            await ctx.send("Buzzing isn't set up right now.", ephemeral=True)
            return
        if in_quiet_hours():
            await ctx.send("🌙 It's quiet hours at Ben's (11pm–7am), so I won't buzz him. "
                           "Drop him a message and he'll see it in the morning.", ephemeral=True)
            return

        now = time.monotonic()
        user_wait = USER_COOLDOWN_S - (now - self.last_by_user.get(ctx.author.id, -1e9))
        if user_wait > 0:
            await ctx.send(f"⏳ You buzzed Ben recently - try again in {wait_text(user_wait)}.",
                           ephemeral=True)
            return
        global_wait = GLOBAL_COOLDOWN_S - (now - self.last_global)
        if global_wait > 0:
            await ctx.send(f"⏳ Someone just buzzed Ben - try again in {wait_text(global_wait)}.",
                           ephemeral=True)
            return

        name = spoken_name(ctx.author)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(WEBHOOK_URL, json={"name": name}) as resp:
                    ok = resp.status == 200
        except Exception as e:
            print(f"Buzz webhook failed ({type(e).__name__}): {e}")
            ok = False

        if not ok:
            await ctx.send("❌ Couldn't reach Ben's house right now - try messaging him instead.",
                           ephemeral=True)
            return

        self.last_by_user[ctx.author.id] = now
        self.last_global = now
        # HA only announces when Ben's home (and not in guest mode). The bot can't see that, and
        # shouldn't tell people whether he's in, so the reply stays neutral.
        await ctx.send(f"📢 Buzz sent - if Ben's home, his Alexas will say "
                       f"**{name} on Discord is trying to get hold of you**.")


async def setup(bot):
    await bot.add_cog(Buzz(bot))
