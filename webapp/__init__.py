"""Netflix-style Telegram Mini App on top of the bot's file database."""
import asyncio
import logging

from config import WEBAPP_ENABLED, WEBAPP_URL, WEBAPP_SYNC_SECONDS, STREAM_ONLY, ADSGRAM_ENABLED

logger = logging.getLogger(__name__)
_task = None
_started = False


async def _on_startup(app):
    """Runs when the web server starts, so the catalog sync works even if bot.py never calls start()."""
    await _start_loops()
    asyncio.create_task(_menu_button())


async def _start_loops():
    global _task, _started
    if _started or not WEBAPP_ENABLED or STREAM_ONLY:
        return
    _started = True
    from webapp.catalog import ensure_indexes, background_loop
    from webapp.api import warm_loop
    await ensure_indexes()
    _task = asyncio.create_task(background_loop(min(WEBAPP_SYNC_SECONDS, 120)))  # new files show up within ~2 minutes
    asyncio.create_task(warm_loop())  # keeps the home page cached so the app opens instantly
    logger.info("Web app catalog sync started.")


async def _menu_button():
    """Sets the "Movies" menu button once the bot client is up."""
    if not (WEBAPP_ENABLED and WEBAPP_URL) or STREAM_ONLY:
        return
    from utils import temp
    for _ in range(60):
        if getattr(temp, "BOT", None):
            break
        await asyncio.sleep(2)
    else:
        return
    try:
        from pyrogram.types import MenuButtonWebApp, WebAppInfo
        await temp.BOT.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Movies", web_app=WebAppInfo(url=f"{WEBAPP_URL}/app")))
    except Exception:
        logger.info("Couldn't set the web app menu button (the /app command still works).", exc_info=True)


def register_routes(app):
    if WEBAPP_ENABLED and not STREAM_ONLY:  # the stream-only host has no bot to deliver files
        from webapp.api import register_routes as _reg
        _reg(app)
        app.on_startup.append(_on_startup)
    if ADSGRAM_ENABLED:  # rewarded-ad verification page + AdsGram's reward callback
        from webapp.adverify import register_routes as _reg_ads
        _reg_ads(app)


async def start(bot):
    """Optional: older bot.py versions call this. Everything it did now also happens on web startup."""
    await _start_loops()
