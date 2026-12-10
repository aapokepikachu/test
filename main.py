"""Trust Me: NSFW reaction GIF bot for ONE Telegram group.

Stack: aiogram 3 + aiohttp (async, webhook mode, keep-alive HTTP session).
Speed tricks: links are prefetched into a per-reaction cache, and Telegram
downloads the media from the URL itself (the bot never proxies bytes).
Reliability: every source is probed at startup and every 30 min; dead
sources are skipped, and reactions with no live source are hidden from /react.
"""
import asyncio
import hashlib
import html
import logging
import os
import random
from collections import deque
from dataclasses import dataclass
from urllib.parse import urlparse

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import ChatMemberUpdated, Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("reactbot")


def env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- config
TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = int(os.environ["ALLOWED_CHAT_ID"])  # the only group the bot serves
BASE_URL = (os.getenv("WEBHOOK_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
SECRET = os.getenv("WEBHOOK_SECRET") or hashlib.sha256(TOKEN.encode()).hexdigest()
PORT = int(os.getenv("PORT", "10000"))
BOT_NAME = os.getenv("BOT_NAME", "Trust Me")  # shown in bot messages; change via env
ANIMATED_ONLY = env_bool("ANIMATED_ONLY", True)
SPOILER = env_bool("SPOILER", True)
CACHE_SIZE = 3
HEALTH_EVERY = 1800  # seconds
ANIM_EXT = (".gif", ".mp4", ".webm")

# ------------------------------------------------------------- providers
# name -> (url builder, link extractor). Extractors may raise; that counts as a failure.
PROVIDERS = {
    "purrbot": (
        lambda t: f"https://api.purrbot.site/v2/img/nsfw/{t}/gif",
        lambda d: None if d.get("error") else d["link"],
    ),
    "nekos.life": (
        lambda t: f"https://nekos.life/api/v2/img/{t}",
        lambda d: d["url"],
    ),
    "nekobot": (
        lambda t: f"https://nekobot.xyz/api/image?type={t}",
        lambda d: d["message"] if d.get("success") else None,
    ),
}

# reaction -> [(provider, tag), ...]. Same reaction in several APIs = several sources.
# Dead sources (and ones that only return static images) are dropped by the health check.
# Removed: waifu.pics + waifu.im (domains no longer resolve).
REACTIONS = {
    "fuck": [("purrbot", "fuck")],
    "blowjob": [("purrbot", "blowjob"), ("nekos.life", "bj"), ("nekos.life", "blowjob")],
    "anal": [("purrbot", "anal"), ("nekos.life", "anal")],
    "cum": [("purrbot", "cum"), ("nekos.life", "cum")],
    "pussylick": [("purrbot", "pussylick"), ("nekos.life", "kuni")],
    "pussy": [("nekos.life", "pussy")],
    "spank": [("nekos.life", "spank")],
    "solo": [("purrbot", "solo"), ("nekos.life", "solog")],
    "solo_male": [("purrbot", "solo_male")],
    "threesome_fff": [("purrbot", "threesome_fff")],
    "threesome_ffm": [("purrbot", "threesome_ffm")],
    "threesome_mmf": [("purrbot", "threesome_mmf")],
    "yuri": [("purrbot", "yuri"), ("nekos.life", "les")],
    "yaoi": [("purrbot", "yaoi")],
    "neko": [("purrbot", "neko"), ("nekos.life", "nsfw_neko_gif")],
    "hentai": [("nekos.life", "Random_hentai_gif")],
    "porn": [("nekobot", "pgif")],
}
ALIASES = {
    "bj": "blowjob", "sex": "fuck", "lick": "pussylick", "creampie": "cum",
    "lesbian": "yuri", "gay": "yaoi", "3some": "threesome_ffm", "smack": "spank",
}

# Caption sentences for `/react <name> <target>`. {a} = sender, {b} = target.
VERBS = {
    "fuck": "{a} fucks {b}",
    "blowjob": "{a} gives {b} a blowjob",
    "anal": "{a} fucks {b} in the ass",
    "cum": "{a} cums on {b}",
    "pussylick": "{a} licks {b}'s pussy",
    "pussy": "{a} plays with {b}'s pussy",
    "spank": "{a} spanks {b}",
    "solo": "{a} gets off thinking about {b}",
    "solo_male": "{a} gets off thinking about {b}",
    "threesome_fff": "{a} pulls {b} into a threesome",
    "threesome_ffm": "{a} pulls {b} into a threesome",
    "threesome_mmf": "{a} pulls {b} into a threesome",
    "yuri": "{a} and {b} go yuri",
    "yaoi": "{a} and {b} go yaoi",
    "neko": "{a} brings a neko for {b}",
    "hentai": "{a} shows {b} some hentai",
    "porn": "{a} shows {b} some porn",
}


@dataclass
class Source:
    provider: str
    tag: str
    reaction: str
    ok: bool = True
    fails: int = 0


SOURCES: dict[str, list[Source]] = {
    r: [Source(p, t, r) for p, t in lst] for r, lst in REACTIONS.items()
}
CACHE: dict[str, deque] = {r: deque(maxlen=CACHE_SIZE) for r in REACTIONS}
FILLING: set[str] = set()
TASKS: set[asyncio.Task] = set()
http: aiohttp.ClientSession  # created on startup


def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)


def animated(url: str) -> bool:
    return urlparse(url).path.lower().endswith(ANIM_EXT)


def good(link: str) -> bool:
    return (not ANIMATED_ONLY) or animated(link)


# ------------------------------------------------------------ fetch logic
async def fetch(src: Source) -> str | None:
    url_fn, pick = PROVIDERS[src.provider]
    try:
        async with http.get(url_fn(src.tag)) as r:
            if r.status != 200:
                raise ValueError(f"HTTP {r.status}")
            data = await r.json(content_type=None)
        link = pick(data)
        if not isinstance(link, str) or not link.startswith("http"):
            raise ValueError("no link in response")
    except Exception as e:  # noqa: BLE001
        src.fails += 1
        if src.fails >= 3 and src.ok:
            src.ok = False
            log.warning("source DOWN %s/%s (%s)", src.provider, src.tag, e)
        return None
    src.fails = 0
    return link


async def probe(src: Source) -> None:
    """Health check: source must yield a usable link within 3 tries."""
    for _ in range(3):
        link = await fetch(src)
        if link and good(link):
            if not src.ok:
                log.info("source UP %s/%s", src.provider, src.tag)
            src.ok = True
            CACHE[src.reaction].append(link)
            return
    if src.ok:
        log.warning("source REMOVED %s/%s (no usable link)", src.provider, src.tag)
    src.ok = False


async def fresh(reaction: str) -> str | None:
    live = [s for s in SOURCES[reaction] if s.ok]
    random.shuffle(live)  # spread load / variety across APIs
    for s in live:
        for _ in range(2):
            link = await fetch(s)
            if link and good(link):
                return link
    return None


async def refill(reaction: str) -> None:
    if reaction in FILLING:
        return
    FILLING.add(reaction)
    try:
        while len(CACHE[reaction]) < CACHE_SIZE:
            link = await fresh(reaction)
            if not link:
                break
            CACHE[reaction].append(link)
    finally:
        FILLING.discard(reaction)


async def get_link(reaction: str) -> str | None:
    dq = CACHE[reaction]
    link = dq.popleft() if dq else None
    if len(dq) < CACHE_SIZE:
        spawn(refill(reaction))
    return link or await fresh(reaction)


def live_reactions() -> dict[str, int]:
    out = {}
    for name, srcs in SOURCES.items():
        n = sum(s.ok for s in srcs)
        if n:
            out[name] = n
    return out


async def health_loop() -> None:
    while True:
        await asyncio.gather(*(probe(s) for lst in SOURCES.values() for s in lst))
        live = live_reactions()
        log.info("health check: %d/%d reactions live", len(live), len(SOURCES))
        await asyncio.sleep(HEALTH_EVERY)


# --------------------------------------------------------------- handlers
router = Router()
router.message.filter(F.chat.id == CHAT_ID)  # all other chats are ignored silently
leave_router = Router()


@leave_router.my_chat_member(F.chat.id != CHAT_ID, F.chat.type.in_({"group", "supergroup", "channel"}))
async def leave_foreign_chat(e: ChatMemberUpdated, bot: Bot) -> None:
    try:
        await bot.leave_chat(e.chat.id)
    except TelegramAPIError:
        pass


def reaction_list() -> str:
    live = live_reactions()
    if not live:
        return "No reaction sources are up right now. Try again in a few minutes."
    lines = [f"• <code>{n}</code>" + (f" ({c} sources)" if c > 1 else "") for n, c in sorted(live.items())]
    return (
        f"🔞 <b>{html.escape(BOT_NAME)}</b> · Reactions\n" + "\n".join(lines)
        + "\n\nUse: <code>/react &lt;name&gt;</code> (reply to someone to aim it at them)"
        + "\nOr: <code>/react random</code>"
    )


@router.message(Command("react"))
async def react(m: Message, command: CommandObject) -> None:
    raw = (command.args or "").split()
    if not raw:
        await m.reply(reaction_list())
        return

    live = live_reactions()
    name = ALIASES.get(raw[0].lower(), raw[0].lower())
    if name == "random" and live:
        name = random.choice(list(live))
    if name not in live:
        await m.reply("Unknown or offline reaction. Send /react to see the list.")
        return

    target = m.reply_to_message
    me = html.escape(m.from_user.full_name) if m.from_user else "Someone"
    typed = " ".join(raw[1:]).strip().lstrip("@").strip()  # /react fuck @Zippo -> "Zippo"

    anchor = target or m
    if typed:
        caption = VERBS.get(name, "{a} " + name + "s {b}").format(a=me, b=html.escape(typed))
        anchor = m
    elif target and target.from_user:
        caption = f"{me} → {name} → {html.escape(target.from_user.full_name)}"
    else:
        caption = f"{me} · {name}"

    for _ in range(3):  # a URL Telegram can't fetch -> try another link
        link = await get_link(name)
        if not link:
            break
        try:
            send = anchor.reply_animation if animated(link) else anchor.reply_photo
            kw = {"animation": link} if animated(link) else {"photo": link}
            await send(**kw, caption=caption, has_spoiler=SPOILER)
            return
        except TelegramAPIError as e:
            log.warning("telegram rejected %s: %s", link, e)
    await m.reply("Couldn't fetch that one right now. Try again.")


# ---------------------------------------------------------------- startup
async def on_startup(bot: Bot) -> None:
    global http
    http = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=6),
        connector=aiohttp.TCPConnector(limit=50, ttl_dns_cache=300),
        headers={"User-Agent": "reactbot/1.0"},
    )
    spawn(health_loop())  # first probe runs in background so the port binds fast
    if BASE_URL:
        await bot.set_webhook(
            f"{BASE_URL}/webhook",
            secret_token=SECRET,
            allowed_updates=["message", "my_chat_member"],
        )
        log.info("webhook set: %s/webhook", BASE_URL)
    else:
        await bot.delete_webhook()
        log.info("no base URL, running in polling mode")


async def on_shutdown(bot: Bot) -> None:
    await http.close()


def main() -> None:
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(leave_router)
    dp.include_router(router)
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    if BASE_URL:
        app = web.Application()

        async def health(_: web.Request) -> web.Response:
            return web.json_response({"ok": True, "live_reactions": len(live_reactions())})

        app.router.add_get("/", health)
        app.router.add_get("/health", health)
        SimpleRequestHandler(dp, bot, secret_token=SECRET).register(app, path="/webhook")
        setup_application(app, dp, bot=bot)
        web.run_app(app, host="0.0.0.0", port=PORT)
    else:
        asyncio.run(dp.start_polling(bot, allowed_updates=["message", "my_chat_member"]))


if __name__ == "__main__":
    main()
