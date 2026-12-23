import asyncio
import hmac
import os
import re
import uuid
import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

# /buzz - lets friends get Ben's attention at home. Crazy Neil POSTs the caller's name to a
# Home Assistant webhook, and every Echo announces "<name> on Discord is trying to get hold of you".
# Only the name is sent; the sentence is fixed in HA (packages/discord_buzz.yaml), so nobody can
# make the Echos say anything else. HA decides whether it plays (Ben home, guest mode, quiet hours,
# 1-minute limit) and POSTs the result back to a small LAN-only listener here, so the friend gets told.
WEBHOOK_URL = os.getenv("HA_BUZZ_WEBHOOK_URL", "")
CALLBACK_SECRET = os.getenv("HA_BUZZ_CALLBACK_SECRET", "")
CALLBACK_PORT = int(os.getenv("BUZZ_CALLBACK_PORT", "8095"))
TZ = ZoneInfo("Europe/London")
QUIET_START = dtime(23, 0)
QUIET_END = dtime(7, 0)
USER_COOLDOWN_S = 10 * 60   # each person can buzz once every 10 minutes
GLOBAL_COOLDOWN_S = 60      # and the house gets at most one buzz a minute
MAX_NAME_LEN = 32
RESULT_UNKNOWN = "unknown"

QUIET_MESSAGE = ("🌙 It's quiet hours at Ben's (11pm–7am), so I won't buzz him. "
                 "Drop him a message and he'll see it in the morning.")
# What the friend sees (only them) when HA decided not to play the buzz
NOT_PLAYED_MESSAGES = {
    "away": "🚪 Ben's not home right now, so I didn't buzz him - drop him a message instead.",
    "muted": "🔇 Ben's announcements are muted right now, so I didn't buzz him - drop him a message instead.",
    "disabled": "🔇 Ben's announcements are muted right now, so I didn't buzz him - drop him a message instead.",
    "quiet": QUIET_MESSAGE,
    "cooldown": "⏳ Someone just buzzed Ben - try again in a minute.",
}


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
        self.pending: dict[str, asyncio.Future] = {}
        self.runner: web.AppRunner | None = None

    # HA POSTs {"id", "result"} here once it has decided whether to play the buzz.
    async def cog_load(self):
        if not (WEBHOOK_URL and CALLBACK_SECRET):
            return
        app = web.Application()
        app.router.add_post("/buzz-result", self._on_result)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        try:
            await web.TCPSite(self.runner, "0.0.0.0", CALLBACK_PORT).start()
        except OSError as e:
            print(f"Buzz result listener couldn't start on :{CALLBACK_PORT}: {e}")

    async def cog_unload(self):
        if self.runner:
            await self.runner.cleanup()

    async def _on_result(self, request: web.Request) -> web.Response:
        if not hmac.compare_digest(request.headers.get("X-Buzz-Secret", ""), CALLBACK_SECRET):
            return web.Response(status=403)
        try:
            data = await request.json()
        except Exception:
            return web.Response(status=400)
        future = self.pending.pop(str(data.get("id", "")), None)
        if future and not future.done():
            future.set_result(str(data.get("result", "")))
        return web.Response(status=204)

    async def _send_buzz(self, name: str) -> str | None:
        """Returns HA's result ("played", "away", ...), RESULT_UNKNOWN if HA didn't report back
        in time, or None if HA couldn't be reached at all."""
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            # Slash commands must be answered within 3s, so keep the whole round trip under that.
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1.5)) as session:
                async with session.post(WEBHOOK_URL, json={"name": name, "id": request_id}) as resp:
                    if resp.status != 200:
                        return None
            try:
                return await asyncio.wait_for(future, timeout=1.2)
            except asyncio.TimeoutError:
                return RESULT_UNKNOWN
        except Exception as e:
            print(f"Buzz webhook failed ({type(e).__name__}): {e}")
            return None
        finally:
            self.pending.pop(request_id, None)

    @commands.hybrid_command(name="buzz", aliases=["ping", "oi"],
                             description="Get Ben's attention - announces your name on the Alexas at his house")
    async def buzz(self, ctx: commands.Context):
        if ctx.author.bot:
            return
        if not WEBHOOK_URL:
            await ctx.send("Buzzing isn't set up right now.", ephemeral=True)
            return
        if in_quiet_hours():
            await ctx.send(QUIET_MESSAGE, ephemeral=True)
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
        result = await self._send_buzz(name)
        announcement = f"**{name} on Discord is trying to get hold of you**"

        if result is None:
            await ctx.send("❌ Couldn't reach Ben's house right now - try messaging him instead.",
                           ephemeral=True)
        elif result == "played":
            self.last_by_user[ctx.author.id] = now
            self.last_global = now
            await ctx.send(f"📢 Buzzed Ben - his Alexas are saying {announcement}.")
        elif result == RESULT_UNKNOWN:
            # HA got it but didn't say what happened in time - it may well have played.
            self.last_by_user[ctx.author.id] = now
            self.last_global = now
            await ctx.send(f"📢 Buzz sent - if Ben's home, his Alexas will say {announcement}.")
        else:
            # Nothing played, so no cooldown - they can try again later.
            await ctx.send(NOT_PLAYED_MESSAGES.get(result, NOT_PLAYED_MESSAGES["disabled"]),
                           ephemeral=True)


async def setup(bot):
    await bot.add_cog(Buzz(bot))
