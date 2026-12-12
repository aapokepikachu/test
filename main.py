"""Trust Me: NSFW reaction GIF bot for ONE Telegram group.

Stack: aiogram 3 + aiohttp (async, webhook mode, keep-alive HTTP session).
Speed tricks: links are prefetched into a per-reaction cache, and Telegram
downloads the media from the URL itself (the bot only proxies hotlink-protected hosts).
Reliability: every source is probed at startup and every 30 min; dead
sources are skipped, and reactions with no live source are hidden from /react.
"""
import asyncio
import contextlib
import hashlib
import html
import json
import logging
import os
import random
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from urllib.parse import urlparse

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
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
CACHE_TTL = 900  # seconds; signed links (redgifs) expire, so drop old prefetches
HEALTH_EVERY = 1800  # seconds
ANIM_EXT = (".gif", ".mp4", ".webm")
DANBOORU_LOGIN = os.getenv("DANBOORU_LOGIN", "")
DANBOORU_API_KEY = os.getenv("DANBOORU_API_KEY", "")
GELBOORU_USER_ID = os.getenv("GELBOORU_USER_ID", "")
GELBOORU_API_KEY = os.getenv("GELBOORU_API_KEY", "")
RULE34_USER_ID = os.getenv("RULE34_USER_ID", "")
RULE34_API_KEY = os.getenv("RULE34_API_KEY", "")
UPSTASH_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").rstrip("/")  # optional: keeps genders across restarts
UPSTASH_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "")
DATA_FILE = os.getenv("DATA_FILE", "data.json")  # fallback storage (wiped on Render free restarts)
DISABLED = {p.strip().lower() for p in os.getenv("DISABLED_PROVIDERS", "").split(",") if p.strip()}
DANBOORU_MP4 = env_bool("DANBOORU_MP4", True)  # extra pool: Danbooru .mp4 animations (Telegram can't play webm)
PROXY_HOSTS = ("redgifs.com",)  # signed / hotlink-protected: bot downloads, then uploads
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"

# ------------------------------------------------------------- providers
# Simple JSON providers: name -> (url builder, link extractor).
# Removed (dead): waifu.pics, waifu.im, nekos.life (HTTP 500), hmtai (DNS gone).
# "redgifs" is special-cased below (temporary token + search); tag = search text, "" = trending.
# Danbooru is tag-accurate (human-tagged), so it drives the categorized anime reactions.
# Posts tagged with anything in BLOCKED_TAGS are always skipped (best-effort underage filter).
BLOCKED_TAGS = {
    "loli", "shota", "lolicon", "shotacon", "child", "toddler", "infant", "baby", "underage",
    "aged_down", "age_regression", "young", "young_girl", "little_girl", "little_boy",
    "elementary_school_student", "kindergarten", "preschooler", "child_on_child",
}


def booru_pick(posts, exts: tuple | None = None) -> str | None:
    """Pick a usable media link from a booru response (list of posts)."""
    if isinstance(posts, dict):  # gelbooru wraps posts in {"post": [...]}; errors are dicts too
        if "post" not in posts:
            raise ValueError(f"unexpected reply: {str(posts)[:100]}")
        posts = posts["post"] or []
    if not posts:
        raise ValueError("0 posts returned")
    ok, why = [], {"no_url": 0, "too_big": 0, "static": 0, "blocked": 0}
    for p in posts:
        link = p.get("file_url")
        if not link:
            why["no_url"] += 1
        elif (p.get("file_size") or 0) > 15_000_000:
            why["too_big"] += 1
        elif exts and not urlparse(link).path.lower().endswith(exts):
            why["static"] += 1
        elif not exts and ANIMATED_ONLY and not animated(link):
            why["static"] += 1
        elif BLOCKED_TAGS & set((p.get("tag_string") or p.get("tags") or "").split()):
            why["blocked"] += 1
        else:
            ok.append(link)
    if not ok:
        raise ValueError(f"{len(posts)} posts, none usable {why}")
    return random.choice(ok)


_NEG = "+-loli+-shota+-child+-toddler+-underage+-young"
PROVIDERS = {
    "purrbot": (
        lambda t: f"https://api.purrbot.site/v2/img/nsfw/{t}/gif",
        lambda d: None if d.get("error") else d["link"],
    ),
    "purrbot_sfw": (
        lambda t: f"https://api.purrbot.site/v2/img/sfw/{t}/gif",
        lambda d: None if d.get("error") else d["link"],
    ),
    "nekosbest": (
        lambda t: f"https://nekos.best/api/v2/{t}",
        lambda d: d["results"][0]["url"],
    ),
    "otakugifs": (
        lambda t: f"https://api.otakugifs.xyz/gif?reaction={t}",
        lambda d: d["url"],
    ),
    "nekobot": (
        lambda t: f"https://nekobot.xyz/api/image?type={t}",
        lambda d: d["message"] if d.get("success") else None,
    ),
    "danbooru": (  # anonymous = max 2 tags (random=true counts as a 3rd!), so random page instead
        lambda t, page=None: (
            f"https://danbooru.donmai.us/posts.json?tags=animated_gif+{t}&limit=20"
            f"&page={page or random.randint(1, 10)}"
        ),
        booru_pick,
    ),
    "danbooru_mp4": (  # same site + same rate limit, but the .mp4 animations
        lambda t, page=None: (
            f"https://danbooru.donmai.us/posts.json?tags=animated+{t}&limit=20"
            f"&page={page or random.randint(1, 10)}"
        ),
        lambda d: booru_pick(d, (".mp4",)),
    ),
    "gelbooru": (  # needs free API key (GELBOORU_*)
        lambda t: (
            "https://gelbooru.com/index.php?page=dapi&s=post&q=index&json=1&limit=50"
            f"&tags=animated_gif+{t}{_NEG}&api_key={GELBOORU_API_KEY}&user_id={GELBOORU_USER_ID}"
        ),
        booru_pick,
    ),
    "rule34": (  # needs free API key (RULE34_*)
        lambda t: (
            "https://api.rule34.xxx/index.php?page=dapi&s=post&q=index&json=1&limit=50"
            f"&tags=animated+{t}{_NEG}+-3d&api_key={RULE34_API_KEY}&user_id={RULE34_USER_ID}"
        ),
        booru_pick,
    ),
}
AUTH = {}
if DANBOORU_LOGIN and DANBOORU_API_KEY:  # also used for danbooru_mp4  # optional: avoids shared-IP rate limits
    AUTH["danbooru"] = aiohttp.BasicAuth(DANBOORU_LOGIN, DANBOORU_API_KEY)
LIMITS = {"redgifs": 4, "danbooru": 1, "gelbooru": 1, "rule34": 1}  # parallel requests per provider
SPACING = {"danbooru": 0.5, "gelbooru": 1.2, "rule34": 1.0}  # pause after each request (rate limits)
SEMS: dict[str, asyncio.Semaphore] = {}
SHARED = {"danbooru_mp4": "danbooru"}  # providers that share one site's limits / login
COOLDOWN: dict[str, float] = {}  # provider -> monotonic time until which we leave it alone (after 429)

# reaction -> [(provider, tag), ...]. Same reaction in several APIs = several sources.
# Dead sources (and ones that only return static images) are dropped by the health check.
REACTIONS = {
    # ---- sweet / SFW (couples & friends): purrbot + nekos.best + otakugifs
    "kiss": [("purrbot_sfw", "kiss"), ("nekosbest", "kiss"), ("otakugifs", "kiss")],
    "peck": [("nekosbest", "peck")],
    "hug": [("purrbot_sfw", "hug"), ("nekosbest", "hug"), ("otakugifs", "hug")],
    "cuddle": [("purrbot_sfw", "cuddle"), ("nekosbest", "cuddle"), ("otakugifs", "cuddle")],
    "pat": [("purrbot_sfw", "pat"), ("nekosbest", "pat"), ("otakugifs", "pat")],
    "handhold": [("nekosbest", "handhold"), ("otakugifs", "handhold")],
    "bite": [("purrbot_sfw", "bite"), ("nekosbest", "bite"), ("otakugifs", "bite")],
    "lick": [("purrbot_sfw", "lick"), ("otakugifs", "lick")],
    "nom": [("nekosbest", "nom"), ("otakugifs", "nom")],
    "slap": [("purrbot_sfw", "slap"), ("nekosbest", "slap"), ("otakugifs", "slap")],
    "poke": [("purrbot_sfw", "poke"), ("nekosbest", "poke"), ("otakugifs", "poke")],
    "tickle": [("purrbot_sfw", "tickle"), ("nekosbest", "tickle"), ("otakugifs", "tickle")],
    "feed": [("nekosbest", "feed")],
    "nuzzle": [("otakugifs", "nuzzle")],
    "blush": [("purrbot_sfw", "blush"), ("nekosbest", "blush"), ("otakugifs", "blush")],
    "wink": [("nekosbest", "wink"), ("otakugifs", "wink")],
    "dance": [("purrbot_sfw", "dance"), ("nekosbest", "dance"), ("otakugifs", "dance")],
    "cry": [("purrbot_sfw", "cry"), ("nekosbest", "cry"), ("otakugifs", "cry")],
    # ---- anime / hentai (categorized: purrbot curated + danbooru tags)
    "fuck": [("purrbot", "fuck"), ("danbooru", "sex")],
    "blowjob": [("purrbot", "blowjob"), ("danbooru", "fellatio")],
    "deepthroat": [("danbooru", "deepthroat")],
    "handjob": [("danbooru", "handjob")],
    "footjob": [("danbooru", "footjob")],
    "paizuri": [("danbooru", "paizuri")],
    "anal": [("purrbot", "anal"), ("danbooru", "anal")],
    "cum": [("purrbot", "cum"), ("danbooru", "cum")],
    "creampie": [("danbooru", "cum_in_pussy")],
    "facial": [("danbooru", "facial")],
    "pussylick": [("purrbot", "pussylick"), ("danbooru", "cunnilingus")],
    "solo": [("purrbot", "solo"), ("danbooru", "masturbation")],
    "solo_male": [("purrbot", "solo_male")],
    "doggy": [("danbooru", "doggystyle")],
    "cowgirl": [("danbooru", "cowgirl_position")],
    "threesome_fff": [("purrbot", "threesome_fff")],
    "threesome_ffm": [("purrbot", "threesome_ffm"), ("danbooru", "threesome")],
    "threesome_mmf": [("purrbot", "threesome_mmf")],
    "yuri": [("purrbot", "yuri"), ("danbooru", "yuri")],
    "yaoi": [("purrbot", "yaoi"), ("danbooru", "yaoi")],
    "futa": [("danbooru", "futanari")],
    "tentacle": [("danbooru", "tentacles")],
    "spank": [("danbooru", "spanking")],
    "neko": [("purrbot", "neko")],
    # ---- random pools (RedGifs search is loose, so `real` is NOT categorized)
    "hentai": [  # anime only (random): danbooru tags + purrbot
        ("danbooru", "sex"), ("danbooru", "fellatio"), ("danbooru", "yuri"), ("danbooru", "anal"),
        ("danbooru", "cum"), ("danbooru", "cunnilingus"), ("danbooru", "futanari"), ("danbooru", "paizuri"),
        ("purrbot", "fuck"), ("purrbot", "blowjob"), ("purrbot", "anal"), ("purrbot", "cum"),
        ("purrbot", "pussylick"),
    ],
    "real": [  # couples only
        ("redgifs", "sex"), ("redgifs", "blowjob"), ("redgifs", "anal"), ("redgifs", "cumshot"), ("redgifs", "cum"),
        ("redgifs", "handjob"), ("redgifs", "doggystyle"), ("redgifs", "cowgirl"),
        ("redgifs", "creampie"), ("redgifs", "facial"), ("redgifs", "pov"),
        ("redgifs", "deepthroat"), ("redgifs", "missionary"),
    ],
}
# With free API keys, Gelbooru / Rule34 are added as extra sources for every Danbooru-tagged reaction.
for _name, _lst in REACTIONS.items():
    for _prov, _tag in list(_lst):
        if _prov != "danbooru":
            continue
        if DANBOORU_MP4:
            _lst.append(("danbooru_mp4", _tag))
        if GELBOORU_API_KEY and GELBOORU_USER_ID:
            _lst.append(("gelbooru", _tag))
        if RULE34_API_KEY and RULE34_USER_ID:
            _lst.append(("rule34", _tag))

SFW_REACTIONS = {
    "kiss", "peck", "hug", "cuddle", "pat", "handhold", "bite", "lick", "nom", "slap", "poke",
    "tickle", "feed", "nuzzle", "blush", "wink", "dance", "cry",
}  # these are sent without the spoiler blur

ALIASES = {
    "bj": "blowjob", "sex": "fuck", "headpat": "pat", "smooch": "kiss", "hold": "handhold", "holdhands": "handhold", "boop": "poke", "snuggle": "cuddle", "eat": "nom", "3some": "threesome_ffm",
    "lesbian": "yuri", "gay": "yaoi", "smack": "spank", "titfuck": "paizuri",
    "tentacles": "tentacle", "irl": "real", "porn": "real", "doggystyle": "doggy",
}

# Caption sentences for `/react <name> <target>`. {a} = sender, {b} = target.
# Names not listed fall back to the same name without "real_", then to "{a} <name>s {b}".
VERBS = {
    "fuck": "{a} fucks {b}",
    "blowjob": "{a} gives {b} a blowjob",
    "deepthroat": "{a} deepthroats {b}",
    "handjob": "{a} gives {b} a handjob",
    "anal": "{a} fucks {b} in the ass",
    "cum": "{a} cums on {b}",
    "creampie": "{a} creampies {b}",
    "facial": "{a} cums on {b}'s face",
    "pussylick": "{a} licks {b}'s pussy",
    "squirt": "{a} makes {b} squirt",
    "solo": "{a} gets off thinking about {b}",
    "solo_male": "{a} gets off thinking about {b}",
    "threesome": "{a} pulls {b} into a threesome",
    "threesome_fff": "{a} pulls {b} into a threesome",
    "threesome_ffm": "{a} pulls {b} into a threesome",
    "threesome_mmf": "{a} pulls {b} into a threesome",
    "yuri": "{a} and {b} go yuri",
    "lesbian": "{a} and {b} go lesbian",
    "yaoi": "{a} and {b} go yaoi",
    "gay": "{a} and {b} go gay",
    "doggy": "{a} takes {b} doggystyle",
    "cowgirl": "{a} rides {b}",
    "spank": "{a} spanks {b}",
    "boobs": "{a} grabs {b}'s tits",
    "ass": "{a} slaps {b}'s ass",
    "paizuri": "{a} gives {b} a titfuck",
    "futa": "{a} and {b} go futa",
    "tentacle": "{a} ties {b} up with tentacles",
    "neko": "{a} brings a neko for {b}",
    "hentai": "{a} shows {b} some hentai",
    "footjob": "{a} gives {b} a footjob",
    "kiss": "{a} kisses {b}",
    "peck": "{a} gives {b} a peck",
    "hug": "{a} hugs {b}",
    "cuddle": "{a} cuddles {b}",
    "pat": "{a} pats {b}",
    "handhold": "{a} holds {b}'s hand",
    "bite": "{a} bites {b}",
    "lick": "{a} licks {b}",
    "nom": "{a} noms on {b}",
    "slap": "{a} slaps {b}",
    "poke": "{a} pokes {b}",
    "tickle": "{a} tickles {b}",
    "feed": "{a} feeds {b}",
    "nuzzle": "{a} nuzzles {b}",
    "blush": "{a} blushes at {b}",
    "wink": "{a} winks at {b}",
    "dance": "{a} dances with {b}",
    "cry": "{a} cries on {b}'s shoulder",
    "real": "{a} shows {b} something real",
}

# Who does what, by gender. ("doer", "m") = the doer is male. Used only for a male + female pair:
# if the sender is the receiver, the PASSIVE sentence is used, e.g. she sends
# `/react creampie @him` -> "her gets creampied by him".
ROLES = {
    "fuck": ("doer", "m"), "anal": ("doer", "m"), "creampie": ("doer", "m"), "cum": ("doer", "m"),
    "facial": ("doer", "m"), "doggy": ("doer", "m"),
    "blowjob": ("doer", "f"), "deepthroat": ("doer", "f"), "handjob": ("doer", "f"),
    "footjob": ("doer", "f"), "paizuri": ("doer", "f"), "cowgirl": ("doer", "f"),
    "pussylick": ("receiver", "f"),
}
PASSIVE = {
    "fuck": "{a} gets fucked by {b}",
    "anal": "{a} gets fucked in the ass by {b}",
    "creampie": "{a} gets creampied by {b}",
    "cum": "{a} gets cummed on by {b}",
    "facial": "{a} gets a facial from {b}",
    "doggy": "{a} gets taken doggystyle by {b}",
    "blowjob": "{a} gets a blowjob from {b}",
    "deepthroat": "{a} gets deepthroated by {b}",
    "handjob": "{a} gets a handjob from {b}",
    "footjob": "{a} gets a footjob from {b}",
    "paizuri": "{a} gets a titfuck from {b}",
    "cowgirl": "{a} gets ridden by {b}",
    "pussylick": "{a} gets licked by {b}",
}

TRUTHS = [
    "What's the most embarrassing thing that's happened to you on a date?",
    "Who in this group would you most want to kiss?",
    "What's your biggest turn-on?",
    "Have you ever sent a spicy text to the wrong person? What happened?",
    "What's the wildest place you've hooked up, or wanted to?",
    "What's a fantasy you've never told anyone?",
    "Which celebrity could you not say no to?",
    "What's the best kiss you've ever had, and what made it so good?",
    "What's something you want to try in bed but haven't yet?",
    "Who in this chat has the sexiest voice?",
    "What's your most awkward moment during intimacy?",
    "What's your go-to flirting move, and does it actually work?",
    "What do you usually wear to bed?",
    "What's the first thing you notice about someone attractive?",
    "Have you ever had a crush on a friend? Did they find out?",
    "What's the longest you've gone without a kiss?",
    "Rate your flirting skills from 1 to 10 and defend the number.",
    "What's your guiltiest pleasure that isn't food?",
    "If you could spend one night with anyone in this group, who and why?",
    "What's the dirtiest thing you've ever searched for or watched? Keep it PG-13 in detail.",
    "Which part of your body are you most confident about?",
    "What's the boldest thing you've ever done to get someone's attention?",
]
DARES = [
    "Send a flirty voice note to the group.",
    "Write a 4-line dirty poem about the person who messaged last.",
    "Change your display name to something spicy for the next hour.",
    "Describe your type using only emojis.",
    "Send your best seductive 'hello' as a voice message.",
    "Give the last person who messaged an honest 1 to 10 rating, with a reason.",
    "Read your last sent text out loud in a sexy voice.",
    "Send a selfie with your most smoldering face (fully clothed).",
    "Compliment the next 3 people who message in the flirtiest way you can.",
    "Use only innuendos for your next 5 messages.",
    "Pick someone here and describe your dream date with them.",
    "Share the song you'd put on for a romantic night.",
    "Confess a harmless secret turn-on.",
    "Do your best pick-up line on the person above you.",
    "Describe your perfect kiss in exactly 10 words.",
    "Send a voice note moaning 'Trust Me' in the most dramatic way possible.",
    "Tell the group your most over-the-top fantasy date, with zero shame.",
    "Let the group pick your next profile picture for an hour.",
    "Text the group an apology in the form of a love letter.",
    "Pick two people here and say who you'd rather be stuck in a lift with.",
]


@dataclass
class Source:
    provider: str
    tag: str
    reaction: str
    ok: bool = True
    fails: int = 0
    last_error: str = ""


SOURCES: dict[str, list[Source]] = {
    r: [Source(p, t, r) for p, t in lst if p not in DISABLED] for r, lst in REACTIONS.items()
}
CACHE: dict[str, deque] = {r: deque(maxlen=CACHE_SIZE) for r in REACTIONS}  # (link, timestamp)
FILLING: set[str] = set()
TASKS: set[asyncio.Task] = set()
CTX: "OrderedDict[str, dict]" = OrderedDict()  # data behind "Another" buttons
CTX_MAX = 1000
http: aiohttp.ClientSession  # created on startup
RG = {"token": None}


def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)


def animated(url: str) -> bool:
    return urlparse(url).path.lower().endswith(ANIM_EXT)


def good(link: str) -> bool:
    return (not ANIMATED_ONLY) or animated(link)


def needs_proxy(link: str) -> bool:
    host = urlparse(link).hostname or ""
    return host.endswith(PROXY_HOSTS)


# ------------------------------------------------------------ fetch logic
async def rg_token(force: bool = False) -> str:
    if RG["token"] and not force:
        return RG["token"]
    async with http.get("https://api.redgifs.com/v2/auth/temporary", headers={"User-Agent": UA}) as r:
        if r.status != 200:
            raise ValueError(f"redgifs auth HTTP {r.status}")
        RG["token"] = (await r.json(content_type=None))["token"]
    return RG["token"]


REAL_STRICT = env_bool("REAL_STRICT", True)  # require a "partner" tag, not just "no solo tag"
PARTNER_TAGS = {
    "couple", "couples", "amateur couple", "sex", "fuck", "fucking", "fucked", "blowjob", "blowjobs", "bj",
    "anal", "anal sex", "doggystyle", "doggy style", "cowgirl", "reverse cowgirl", "riding", "creampie",
    "facial", "pov", "pov sex", "missionary", "deepthroat", "handjob", "cumshot", "cum", "hardcore",
    "threesome", "rough sex", "sucking", "hotwife", "cuckold", "pussy fucking",
}
SOLO_TAGS = {
    "solo", "solo female", "solo girl", "solo male", "masturbation", "masturbating", "selfie",
    "striptease", "tease", "teasing", "vibrator", "dildo", "toy", "toys", "webcam", "cam", "onlyfans",
}


async def rg_pick(tag: str) -> str | None:
    page = random.randint(1, 8)  # deep pages = more variety than only the top results
    for attempt in range(4):
        tok = await rg_token(force=attempt == 1)
        params = {"order": random.choice(["trending", "latest"]), "count": 40, "page": page}
        if tag:
            params["search_text"] = tag
        headers = {"User-Agent": UA, "Authorization": f"Bearer {tok}"}
        async with http.get("https://api.redgifs.com/v2/gifs/search", params=params, headers=headers) as r:
            if r.status in (401, 403) and attempt == 0:
                continue  # token expired -> refresh once
            if r.status != 200:
                raise ValueError(f"redgifs HTTP {r.status}")
            data = await r.json(content_type=None)
        urls = []
        for g in data.get("gifs") or []:
            gtags = {str(t).lower() for t in (g.get("tags") or [])}
            if SOLO_TAGS & gtags:
                continue  # couples only
            if REAL_STRICT and not (PARTNER_TAGS & gtags):
                continue
            u = g.get("urls") or {}
            link = u.get("sd") or u.get("hd")
            if link:
                urls.append(link)
        if urls:
            return random.choice(urls)
        page = 1  # page past the end -> fall back to the first page
    return None


async def fetch(src: Source) -> str | None:
    key = SHARED.get(src.provider, src.provider)
    if time.monotonic() < COOLDOWN.get(key, 0):
        return None  # provider told us to slow down; leave it alone for a while
    try:
        async with SEMS.get(key) or contextlib.nullcontext():
            if time.monotonic() < COOLDOWN.get(key, 0):
                return None  # cooldown started while we waited in the queue
            if src.provider == "redgifs":
                link = await rg_pick(src.tag)
            else:
                url_fn, pick = PROVIDERS[src.provider]
                first_page = False
                for attempt in range(2):
                    url = url_fn(src.tag, 1) if first_page else url_fn(src.tag)
                    async with http.get(url, auth=AUTH.get(key)) as r:
                        if r.status == 429 and attempt == 0:  # rate limited: wait once, retry
                            wait = float(r.headers.get("Retry-After", 2) or 2)
                            await asyncio.sleep(min(wait, 5))
                            continue
                        if r.status == 429:
                            COOLDOWN[key] = time.monotonic() + 120
                        if r.status != 200:
                            body = (await r.text())[:100].replace("\n", " ")
                            raise ValueError(f"HTTP {r.status} {body}")
                        try:
                            link = pick(await r.json(content_type=None))
                        except ValueError as e:
                            if "0 posts" in str(e) and attempt == 0 and src.provider == "danbooru":
                                first_page = True  # random page was past the end -> use page 1
                                continue
                            raise
                    break
            await asyncio.sleep(SPACING.get(key, 0))
        if not isinstance(link, str) or not link.startswith("http"):
            raise ValueError("no link in response")
    except Exception as e:  # noqa: BLE001
        src.fails += 1
        src.last_error = f"{type(e).__name__}: {e}"[:150]
        if src.fails >= 3 and src.ok:
            src.ok = False
            log.warning("source DOWN %s/%s (%s)", src.provider, src.tag, e)
        return None
    src.fails = 0
    return link


def cache_put(reaction: str, link: str) -> None:
    CACHE[reaction].append((link, time.monotonic()))


async def probe(src: Source) -> None:
    """Health check: source must yield a usable link within 3 tries."""
    key = SHARED.get(src.provider, src.provider)
    for _ in range(1 if SPACING.get(key, 0) >= 1 else 2):
        link = await fetch(src)
        if link and good(link):
            if not src.ok:
                log.info("source UP %s/%s", src.provider, src.tag)
            src.ok = True
            cache_put(src.reaction, link)
            return
    if time.monotonic() < COOLDOWN.get(key, 0):
        return  # rate limited, not broken: keep the source, try again next health check
    if src.ok:
        log.warning("source REMOVED %s/%s (%s)", src.provider, src.tag, src.last_error or "no usable link")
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
            cache_put(reaction, link)
    finally:
        FILLING.discard(reaction)


async def get_link(reaction: str) -> str | None:
    dq = CACHE[reaction]
    link = None
    now = time.monotonic()
    while dq:
        cand, ts = dq.popleft()
        if now - ts < CACHE_TTL:
            link = cand
            break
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


async def download(link: str) -> bytes:
    headers = {"User-Agent": UA, "Referer": "https://www.redgifs.com/"}
    async with http.get(link, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as r:
        if r.status != 200:
            raise ValueError(f"download HTTP {r.status}")
        if int(r.headers.get("Content-Length", 0)) > 20_000_000:
            raise ValueError("file too large")
        return await r.read()


# ----------------------------------------------------------------- gender
GENDERS: dict[int, str] = {}  # telegram user id -> "m" / "f" / "o"
USERNAMES: dict[str, int] = {}  # lowercase @username -> user id (so "@Zippo" can be matched)
G_ICON = {"m": "♂️", "f": "♀️", "o": "⚧️"}
G_WORDS = {
    "male": "m", "m": "m", "boy": "m", "man": "m",
    "female": "f", "f": "f", "girl": "f", "woman": "f",
    "other": "o", "o": "o", "nb": "o", "nonbinary": "o",
}


async def upstash(*cmd):
    headers = {"Authorization": f"Bearer {UPSTASH_TOKEN}"}
    async with http.post(UPSTASH_URL, json=list(cmd), headers=headers) as r:
        return (await r.json(content_type=None)).get("result")


async def store_load() -> None:
    try:
        if UPSTASH_URL and UPSTASH_TOKEN:
            g = await upstash("HGETALL", "genders") or []
            u = await upstash("HGETALL", "usernames") or []
            GENDERS.update({int(k): v for k, v in zip(g[::2], g[1::2])})
            USERNAMES.update({k: int(v) for k, v in zip(u[::2], u[1::2])})
        elif os.path.exists(DATA_FILE):
            with open(DATA_FILE) as f:
                d = json.load(f)
            GENDERS.update({int(k): v for k, v in d.get("genders", {}).items()})
            USERNAMES.update({k: int(v) for k, v in d.get("usernames", {}).items()})
        log.info("loaded %d saved genders", len(GENDERS))
    except Exception as e:  # noqa: BLE001
        log.warning("could not load genders: %s", e)


async def store_save(uid: int, g: str | None, user) -> None:
    keys = user_keys(user)
    if g:
        GENDERS[uid] = g
        for k in keys:
            USERNAMES[k] = uid
    else:
        GENDERS.pop(uid, None)
    try:
        if UPSTASH_URL and UPSTASH_TOKEN:
            if g:
                await upstash("HSET", "genders", str(uid), g)
                for k in keys:
                    await upstash("HSET", "usernames", k, str(uid))
            else:
                await upstash("HDEL", "genders", str(uid))
        else:
            with open(DATA_FILE, "w") as f:
                json.dump({"genders": GENDERS, "usernames": USERNAMES}, f)
    except Exception as e:  # noqa: BLE001
        log.warning("could not save gender: %s", e)


def user_keys(u) -> list[str]:
    """Lookup keys for a user: @username, full name, first name (all lowercase)."""
    keys = [u.username, u.full_name, u.first_name]
    return [k.strip().lower() for k in keys if k and k.strip()]


def learn_user(u) -> None:
    if u:
        for k in user_keys(u):
            USERNAMES.setdefault(k, u.id)


def typed_gender(typed: str | None) -> str | None:
    if not typed:
        return None
    t = typed.lstrip("@").strip().lower()
    for key in (t, t.split()[0] if t else ""):
        uid = USERNAMES.get(key)
        if uid:
            return GENDERS.get(uid)
    return None


def variant(name: str, ga: str | None, gb: str | None) -> str:
    """Pick a GIF pool that matches the genders, when we know them."""
    v = name
    if name == "fuck" and ga and gb:
        if ga == gb == "f":
            v = "yuri"
        elif ga == gb == "m":
            v = "yaoi"
    elif name == "solo" and ga == "m":
        v = "solo_male"
    return v if v in live_reactions() else name


# --------------------------------------------------------------- handlers
router = Router()
router.message.filter(F.chat.id == CHAT_ID)  # all other chats are ignored silently
router.callback_query.filter(F.message.chat.id == CHAT_ID)
leave_router = Router()


@leave_router.my_chat_member(F.chat.id != CHAT_ID, F.chat.type.in_({"group", "supergroup", "channel"}))
async def leave_foreign_chat(e: ChatMemberUpdated, bot: Bot) -> None:
    try:
        await bot.leave_chat(e.chat.id)
    except TelegramAPIError:
        pass


def new_ctx(data: dict) -> str:
    cid = f"{int(time.time() * 1000):x}{random.randrange(16**3):03x}"
    CTX[cid] = data
    while len(CTX) > CTX_MAX:
        CTX.popitem(last=False)
    return cid


def another_kb(cid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔁 Another", callback_data=f"again:{cid}")]]
    )


def sentence(name: str) -> str:
    return VERBS.get(name) or VERBS.get(name.removeprefix("real_")) or ("{a} " + name + "s {b}")


def template_for(name: str, ga: str | None, gb: str | None) -> str:
    t = sentence(name)
    if {ga, gb} == {"m", "f"} and name in ROLES and name in PASSIVE:
        role, g = ROLES[name]
        sender_is_doer = (ga == g) if role == "doer" else (ga != g)
        if not sender_is_doer:
            t = PASSIVE[name]
    return t


def build_caption(name: str, sender: str, other: str | None,
                  ga: str | None = None, gb: str | None = None) -> str:
    def tag(g, text):
        return f"{G_ICON[g]} {html.escape(text)}" if g in G_ICON else html.escape(text)

    a = tag(ga, sender)
    if other:
        return template_for(name, ga, gb).format(a=a, b=tag(gb, other))
    return f"{a} · {name}"


def reaction_list() -> str:
    live = live_reactions()
    if not live:
        return "No reaction sources are up right now. Try again in a few minutes."
    sfw = sorted(n for n in live if n in SFW_REACTIONS)
    anime = sorted(n for n in live if n not in SFW_REACTIONS and n != "real")
    fmt = lambda names: ", ".join(f"<code>{n}</code>" for n in names)  # noqa: E731
    out = f"🔞 <b>{html.escape(BOT_NAME)}</b> · Reactions\n"
    if sfw:
        out += f"\n<b>Sweet / SFW</b>\n{fmt(sfw)}\n"
    if anime:
        out += f"\n<b>Anime / hentai (NSFW)</b>\n{fmt(anime)}\n"
    if "real" in live:
        out += "\n<b>Real (random, couples)</b>\n<code>real</code>\n"
    off = sorted(n for n in REACTIONS if n not in live)
    if off:
        out += f"\n<b>Offline right now</b>\n{fmt(off)}\n"
    out += (
        "\nShortcuts: " + ", ".join(f"<code>{a}</code>" for a in ALIASES) + "\n"
        "Use: <code>/react &lt;name&gt;</code> or just <code>/&lt;name&gt;</code> (e.g. /kiss)"
        "\nAim it: <code>/react fuck @user</code> or reply to someone"
        "\nRandom: <code>/react random</code>"
        "\nGender: <code>/gender male|female|other</code>"
        "\nGames: /truth /dare"
    )
    return out


async def send_media(anchor: Message, link: str, caption: str, kb: InlineKeyboardMarkup, spoiler: bool) -> None:
    media = link
    if needs_proxy(link):
        media = BufferedInputFile(await download(link), filename="reaction.mp4")
    kw = {"caption": caption, "has_spoiler": spoiler, "reply_markup": kb}
    if animated(link):
        await anchor.reply_animation(media, **kw)
    else:
        await anchor.reply_photo(media, **kw)


async def deliver(anchor: Message, name: str, caption: str, ctx: dict) -> bool:
    kb = another_kb(new_ctx(ctx))
    for _ in range(3):  # a link Telegram can't use -> try another one
        link = await get_link(name)
        if not link:
            break
        try:
            await send_media(anchor, link, caption, kb, SPOILER and name not in SFW_REACTIONS)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("send failed for %s: %s", link, e)
    return False


@router.message(Command("gender"))
async def gender_cmd(m: Message, command: CommandObject) -> None:
    if not m.from_user:
        return
    uid, arg = m.from_user.id, (command.args or "").strip().lower()
    if not arg:
        cur = G_ICON.get(GENDERS.get(uid), "not set")
        await m.reply(f"Your gender: {cur}\nSet it: <code>/gender male</code>, <code>female</code>, <code>other</code> or <code>clear</code>")
    elif arg == "clear":
        await store_save(uid, None, m.from_user)
        await m.reply("Cleared.")
    elif arg in G_WORDS:
        g = G_WORDS[arg]
        await store_save(uid, g, m.from_user)
        await m.reply(
            f"Saved {G_ICON[g]}. It shows next to your name in reactions, and picks matching GIFs "
            "(female + female gives yuri, male + male gives yaoi)."
        )
    else:
        await m.reply("Use: <code>/gender male</code>, <code>female</code>, <code>other</code> or <code>clear</code>")


def command_groups() -> tuple[list[str], list[str], list[str]]:
    sfw = [n for n in REACTIONS if n in SFW_REACTIONS]
    pools = [n for n in ("hentai", "real") if n in REACTIONS]
    nsfw = [n for n in REACTIONS if n not in SFW_REACTIONS and n not in pools]
    return sfw, nsfw, pools


@router.message(Command("help", "start"))
async def help_cmd(m: Message) -> None:
    live = live_reactions()
    sfw, nsfw, pools = command_groups()
    fmt = lambda names: " ".join(f"/{n}" + ("" if n in live else "✗") for n in names)  # noqa: E731
    aliases = ", ".join(f"/{a} = {b}" for a, b in ALIASES.items())
    await m.reply(
        f"🔞 <b>{html.escape(BOT_NAME)}</b> · All commands\n"
        "\n<b>How to react</b>\n"
        "/react → pretty list of reactions\n"
        "/react &lt;name&gt; or just /&lt;name&gt; → send a GIF, e.g. /kiss\n"
        "/random → any random reaction\n"
        "• Reply to someone, then send e.g. /pat\n"
        "• Or add a name: <code>/pat @user</code>\n"
        "• No username? Reply to them, or pick their name from Telegram's @ list\n"
        "• Tap 🔁 Another under any GIF for a new one\n"
        f"\n<b>Sweet / SFW</b>\n{fmt(sfw)}\n"
        f"\n<b>NSFW anime</b>\n{fmt(nsfw)}\n"
        f"\n<b>Random pools</b>\n{fmt(pools)}  (/hentai = anime, /real = real couples)\n"
        f"\n<b>Shortcuts</b>\n{aliases}\n"
        "\n<b>Gender</b>\n"
        "/gender male | female | other | clear\n"
        "Adds an icon to your name, picks matching GIFs and fixes who-does-what in the text\n"
        "\n<b>Games</b>\n"
        "/truth /dare (add @name or reply to aim it)\n"
        "\n<b>Other</b>\n"
        "/sources → which GIF sources are up\n"
        "/help → this message\n"
        "\n✗ = temporarily offline"
    )


@router.message(Command("sources"))
async def sources_status(m: Message) -> None:
    down = [s for lst in SOURCES.values() for s in lst if not s.ok]
    total = sum(len(v) for v in SOURCES.values())
    lines = [f"<b>Sources</b>: {total - len(down)}/{total} up, {len(live_reactions())}/{len(SOURCES)} reactions live"]
    for s in down:
        lines.append(f"✗ <code>{html.escape(s.provider)}/{html.escape(s.tag)}</code> ({s.reaction}): {html.escape(s.last_error or 'no usable link')}")
    await m.reply("\n".join(lines)[:3900])


async def run_reaction(m: Message, name_in: str, rest: list[str]) -> None:
    live = live_reactions()
    name = ALIASES.get(name_in, name_in)
    if name == "random" and live:
        name = random.choice(list(live))
    if name not in live:
        if name_in in REACTIONS or name_in in ALIASES:
            await m.reply("That one is offline right now. Try another, or /react for the list.")
        else:
            await m.reply("Unknown reaction. Send /react to see the list.")
        return

    target = m.reply_to_message
    sender = m.from_user.full_name if m.from_user else "Someone"
    typed = " ".join(rest).strip().lstrip("@").strip() or None  # "/fuck @Zippo" -> "Zippo"

    learn_user(m.from_user)
    learn_user(target.from_user if target else None)
    ga = GENDERS.get(m.from_user.id) if m.from_user else None

    # who is the other person? 1) tapped mention (works without a username)
    # 2) typed name / @username  3) the message being replied to
    mention = next((e.user for e in (m.entities or []) if e.type == "text_mention" and e.user), None)
    other, gb = None, None
    if mention:
        learn_user(mention)
        other, gb = mention.full_name, GENDERS.get(mention.id)
    elif typed:
        other, gb = typed, typed_gender(typed)
    elif target and target.from_user:
        other, gb = target.from_user.full_name, GENDERS.get(target.from_user.id)

    anchor = m if (typed or mention) else (target or m)
    caption = build_caption(name, sender, other, ga, gb)
    ctx = {"kind": "react", "name": name, "other": other, "gb": gb}
    if not await deliver(anchor, variant(name, ga, gb), caption, ctx):
        await m.reply("Couldn't fetch that one right now. Try again.")


@router.message(Command("react"))
async def react(m: Message, command: CommandObject) -> None:
    raw = (command.args or "").split()
    if not raw:
        await m.reply(reaction_list())
        return
    await run_reaction(m, raw[0].lower(), raw[1:])


# Quick commands: /kiss /pat /fuck ... (same as /react <name>), reply to someone or add a name.
QUICK = [*REACTIONS, *ALIASES, "random"]


@router.message(Command(*QUICK))
async def quick(m: Message, command: CommandObject) -> None:
    await run_reaction(m, command.command.lower(), (command.args or "").split())


def pick_prompt(kind: str, last: str | None = None) -> str:
    pool = TRUTHS if kind == "truth" else DARES
    choices = [p for p in pool if p != last] or pool
    return random.choice(choices)


def prompt_text(kind: str, who: str, prompt: str) -> str:
    icon = "🫣" if kind == "truth" else "😈"
    return f"{icon} <b>{kind.capitalize()}</b> for <b>{html.escape(who)}</b>\n\n{prompt}"


@router.message(Command("truth", "dare"))
async def truth_dare(m: Message, command: CommandObject) -> None:
    kind = command.command.lower()
    typed = (command.args or "").strip().lstrip("@").strip()
    target = m.reply_to_message
    if typed:
        who = typed
    elif target and target.from_user:
        who = target.from_user.full_name
    else:
        who = m.from_user.full_name if m.from_user else "Someone"
    prompt = pick_prompt(kind)
    cid = new_ctx({"kind": kind, "who": who, "last": prompt})
    await m.answer(prompt_text(kind, who, prompt), reply_markup=another_kb(cid))


@router.callback_query(F.data.startswith("again:"))
async def again(cb: CallbackQuery) -> None:
    ctx = CTX.get(cb.data.split(":", 1)[1])
    anchor = cb.message
    if not ctx or not isinstance(anchor, Message):
        await cb.answer("That one expired. Send the command again.", show_alert=False)
        return
    await cb.answer()
    try:  # only the newest message keeps its button
        await anchor.edit_reply_markup(reply_markup=None)
    except TelegramAPIError:
        pass

    if ctx["kind"] == "react":
        sender = cb.from_user.full_name
        ga, gb = GENDERS.get(cb.from_user.id), ctx.get("gb")
        caption = build_caption(ctx["name"], sender, ctx["other"], ga, gb)
        if not await deliver(anchor, variant(ctx["name"], ga, gb), caption, dict(ctx)):
            await anchor.answer("Couldn't fetch another one right now.")
    else:
        prompt = pick_prompt(ctx["kind"], ctx.get("last"))
        cid = new_ctx({**ctx, "last": prompt})
        await anchor.answer(prompt_text(ctx["kind"], ctx["who"], prompt), reply_markup=another_kb(cid))


# ---------------------------------------------------------------- startup
ALLOWED_UPDATES = ["message", "callback_query", "my_chat_member"]


async def on_startup(bot: Bot) -> None:
    global http
    http = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=8),
        connector=aiohttp.TCPConnector(limit=50, ttl_dns_cache=300),
        headers={"User-Agent": "reactbot/1.0"},
    )
    SEMS.update({p: asyncio.Semaphore(n) for p, n in LIMITS.items()})
    spawn(store_load())
    try:
        sfw, nsfw, pools = command_groups()
        menu = [("help", "all commands"), ("react", "list every reaction"), ("random", "random reaction"),
                ("gender", "save your gender"), ("truth", "truth question"), ("dare", "dare"),
                ("sources", "which GIF sources are up")]
        menu += [(n, "SFW gif") for n in sfw]
        menu += [(n, "NSFW gif") for n in nsfw]
        menu += [("hentai", "random anime NSFW gif"), ("real", "random real couple gif")]
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in menu[:100]],
                                  scope=BotCommandScopeChat(chat_id=CHAT_ID))
    except TelegramAPIError as e:
        log.warning("could not set command menu: %s", e)
    spawn(health_loop())  # first probe runs in background so the port binds fast
    if BASE_URL:
        await bot.set_webhook(f"{BASE_URL}/webhook", secret_token=SECRET, allowed_updates=ALLOWED_UPDATES)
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
        asyncio.run(dp.start_polling(bot, allowed_updates=ALLOWED_UPDATES))


if __name__ == "__main__":
    main()
