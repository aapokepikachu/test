# Trust Me

Telegram reaction GIF bot (NSFW) for a single group. aiogram 3 + aiohttp, webhook mode, built for Render free plan.

## Env vars
| Name | Required | Notes |
|---|---|---|
| BOT_TOKEN | yes | from @BotFather |
| ALLOWED_CHAT_ID | yes | the one group the bot serves, e.g. -1001234567890 |
| BOT_NAME | no | default "Trust Me" |
| ANIMATED_ONLY | no | default true |
| SPOILER | no | default true |

## Commands
- `/react` lists live reactions
- `/react <name>` sends a GIF (reply to someone to aim it)
- `/react <name> @user` makes a sentence, e.g. `/react fuck @Zippo` -> "Zomm fucks Zippo"
- Quick commands: `/kiss`, `/pat`, `/fuck`, `/blowjob`... (every reaction name works as a command). Reply to someone, or add a name: `/pat @Zippo`
- `/react random`
- `/gender male|female|other|clear` saves your gender (icon in captions; female+female -> yuri, male+male -> yaoi). Add free Upstash Redis keys to keep it across restarts.
- `/truth`, `/dare` (add `@name` or reply to aim at someone)
- Every GIF and prompt has a "🔁 Another" button

## Deploy (Render)
Free Web Service, build `pip install -r requirements.txt`, start `python main.py`, health check `/health`.
Ping `/health` every 5 min (UptimeRobot) so the free plan does not sleep.

## Local test
```
pip install -r requirements.txt
BOT_TOKEN=... ALLOWED_CHAT_ID=... python main.py
```
Without a public URL the bot runs in polling mode.

## Sources
purrbot.site (curated), danbooru (tag-accurate anime gifs, underage-tag filter), redgifs.com (only for random `real` and `hentai`), nekobot.xyz.
Optional free API keys (see `.env.example`) add Gelbooru and Rule34 as extra anime sources.
Dead sources are dropped automatically by the health check. Watch the Render logs for `source DOWN` / `source REMOVED`.

## Gender and roles
`/gender male|female|other` is saved per person. With a male + female pair the text follows roles:
she sends `/creampie @him` -> "her gets creampied by him"; he sends it -> "him creampies her".
People without a @username: reply to their message, or tap their name from Telegram's @ list.
**Add Upstash Redis keys** (free) or saved genders are lost every time Render restarts the free instance.
