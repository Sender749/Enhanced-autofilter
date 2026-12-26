import hashlib
import os
import re

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

_id_pattern = re.compile(r'^-?\d+$')


def _bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on", "enable", "y")


def _int_list(name: str, default: str = "") -> list:
    raw = os.environ.get(name, default)
    out = []
    for item in raw.split():
        item = item.strip()
        if not item:
            continue
        out.append(int(item) if _id_pattern.match(item) else item)
    return out


# ── Telegram credentials ─────────────────────────────────────────────────────
API_ID = int(os.environ.get("API_ID", "29453152"))
API_HASH = os.environ.get("API_HASH", "2302adc174dbc954ae5081eda5131166")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMINS = _int_list("ADMINS", "6541030917 1052054451")
DATABASE_URI = os.environ.get("DATABASE_URI", "mongodb+srv://autofilter:filter@cluster0.iitbepl.mongodb.net/?appName=Cluster0")
DATABASE_NAME = os.environ.get("DATABASE_NAME", "Cluster0")
COLLECTION_NAME = os.environ.get("COLLECTION_NAME", "navex")
ENABLE_PM_SEARCH = _bool("ENABLE_PM_SEARCH", True)
RESULTS_PER_PAGE = int(os.environ.get("RESULTS_PER_PAGE", "8"))
MOVIE_GROUP_LINK = os.environ.get("MOVIE_GROUP_LINK", "https://t.me/Navex_Movies")
ADULT_BOT_URL = os.environ.get("ADULT_BOT_URL", "https://t.me/Reload_adultbot")  # where adult searches are sent
WELCOME_VIDEO = os.environ.get("WELCOME_VIDEO", "BAACAgUAAxkBAALem2rErmTjC-uPtJfuD-7q6np6lBWIAAJ1FQACyBhRVjH6nRmO9C86HgQ").strip()
RESTART_NOTIFY = _bool("RESTART_NOTIFY", True)
SUGGESTION_TIMEOUT = int(os.environ.get("SUGGESTION_TIMEOUT", "120"))  # seconds
MOVIE_UPDATE_NOTIFICATION = _bool("MOVIE_UPDATE_NOTIFICATION", True)  # Notification On/Off
OWNER_LINK = os.environ.get("OWNER_LINK", "https://t.me/Navex_69")

# ── Channels ─────────────────────────────────────────────────────
# database channel list (use space to seprate)
CHANNELS = _int_list("CHANNELS", "-1002066489726 -1002445793312 -1002407564854 -1002467109334 -1003941255241")
log_channel = os.environ.get("LOG_CHANNEL", "-1002262450769")
LOG_CHANNEL = int(log_channel) if log_channel and _id_pattern.match(log_channel) else None
request_channel = os.environ.get("REQUEST_CHANNEL", "-1002380553501")
REQUEST_CHANNEL = int(request_channel) if request_channel and _id_pattern.match(request_channel) else None
not_found_channel = os.environ.get("NOT_FOUND_FILE_CHANNEL", "-1002279624678")
NOT_FOUND_FILE_CHANNEL = int(not_found_channel) if not_found_channel and _id_pattern.match(not_found_channel) else None
movie_update_channel = os.environ.get("MOVIE_UPDATE_CHANNEL", "-1002333962739")
MOVIE_UPDATE_CHANNEL = int(movie_update_channel) if movie_update_channel and _id_pattern.match(movie_update_channel) else None
fetch_update_channels = os.environ.get("FETCH_MOVIE_UPDATE", "-1002028282135")  # Movie Update Fetch Channels (space-separated)
FETCH_MOVIE_UPDATE = _int_list("FETCH_MOVIE_UPDATE", "-1002028282135")  # List of channel IDs for auto-fetch
bin_channel = os.environ.get("BIN_CHANNEL", "-1002262450769") # for stream and download link
BIN_CHANNEL = int(bin_channel) if bin_channel and _id_pattern.match(bin_channel) else None

# ── Support group (AI "already uploaded" helper) ────────────────────────────
SUPPORT_GROUP_ENABLED = _bool("SUPPORT_GROUP_ENABLED", True)
# True = even messages the AI thinks are NOT about a movie/series are sent to the not-found channel.
SUPPORT_REPORT_ALL = _bool("SUPPORT_REPORT_ALL", False)
SUPPORT_GROUP_IDS = [i for i in _int_list("SUPPORT_GROUP_IDS", "-1002218070040") if isinstance(i, int)]
SUPPORT_GROUP_USERNAMES = [u.lstrip("@").lower() for u in os.environ.get("SUPPORT_GROUP_USERNAMES", "Navexdisscussion").split() if u.strip()]


def is_support_chat(chat) -> bool:
    """True if `chat` is one of the support groups."""
    if not SUPPORT_GROUP_ENABLED or chat is None:
        return False
    if chat.id in SUPPORT_GROUP_IDS:
        return True
    username = (getattr(chat, "username", None) or "").lower()
    return bool(username) and username in SUPPORT_GROUP_USERNAMES


START_BUTTONS = [
    [("⇆ ᴀᴅᴅ ᴍᴇ ᴛᴏ ʏᴏᴜʀ ɢʀᴏᴜᴘs ⇆", "url", "http://t.me/{bot}?startgroup=start")],
    [("• Movie Group", "url", "https://t.me/Navex_Movies"), ("• Pʀᴇᴍɪᴜᴍ", "callback", "premium")],
    [("• Support Group", "url", "https://t.me/Navexdisscussion")],
]

WELCOME_BUTTONS = [
    [("⇆ Support Group ⇆", "url", "https://t.me/Navexdisscussion")],
 #   [
 #       ("• Support Group", "url", "https://t.me/Navexdisscussion"),
 #       ("• Bot PM", "url", "http://t.me/{bot}?start=start"),
 #   ],
]

GROUP_WELCOME_TXT = (
    "<b>👋 ᴡᴇʟᴄᴏᴍᴇ {mention} ᴛᴏ {chat}!\n\n"
    "🎬 ᴊᴜsᴛ ᴛʏᴘᴇ ᴀ ᴍᴏᴠɪᴇ / sᴇʀɪᴇs ɴᴀᴍᴇ ʜᴇʀᴇ ᴀɴᴅ ɪ'ʟʟ ꜰɪɴᴅ ɪᴛ ꜰᴏʀ ʏᴏᴜ.\n"
    "📹 ᴡᴀᴛᴄʜ ᴛʜᴇ ᴠɪᴅᴇᴏ ᴀʙᴏᴠᴇ ᴛᴏ sᴇᴇ ʜᴏᴡ ɪ ᴡᴏʀᴋ.</b>"
)
WELCOME_DELETE_AFTER = int(os.environ.get("WELCOME_DELETE_AFTER", "120"))

# ── Support group welcome (used instead of the main-group welcome above) ─────
# Photo: set it from the bot with /setsupportphoto (reply to a photo) and remove it with
# /delsupportphoto. SUPPORT_WELCOME_PHOTO (a URL or file_id) is only the fallback when no photo
# was set that way. No photo at all -> the welcome is sent as text only.
SUPPORT_WELCOME_PHOTO = os.environ.get("SUPPORT_WELCOME_PHOTO", "").strip()
SUPPORT_WELCOME_TXT = (
    "<b>👋 ᴡᴇʟᴄᴏᴍᴇ {mention} ᴛᴏ {chat}!\n\n"
    "🛟 ᴄᴀɴ'ᴛ ꜰɪɴᴅ ᴀ ᴍᴏᴠɪᴇ / sᴇʀɪᴇs ᴏʀ ɴᴇᴇᴅ ʜᴇʟᴘ?\n"
    "✍️ ᴊᴜsᴛ ᴛʏᴘᴇ ɪᴛs ɴᴀᴍᴇ ʜᴇʀᴇ. ɪꜰ ɪᴛ's ᴀʟʀᴇᴀᴅʏ ᴜᴘʟᴏᴀᴅᴇᴅ ɪ'ʟʟ sʜᴏᴡ ɪᴛ ᴡɪᴛʜ ᴀ ɢᴇᴛ ꜰɪʟᴇs ʙᴜᴛᴛᴏɴ, "
    "ᴏᴛʜᴇʀᴡɪsᴇ ᴏᴜʀ ᴛᴇᴀᴍ ᴡɪʟʟ ʜᴇʟᴘ ʏᴏᴜ.\n\n"
    "🎬 ᴛᴏ sᴇᴀʀᴄʜ ʏᴏᴜʀsᴇʟꜰ, ᴜsᴇ ᴛʜᴇ ᴍᴀɪɴ ɢʀᴏᴜᴘ ʙᴇʟᴏᴡ.</b>"
)
SUPPORT_WELCOME_BUTTONS = [
    [("🎬 Main Group", "url", MOVIE_GROUP_LINK), ("👤 Owner", "url", OWNER_LINK)],
]

# ── Premium page ─────────────────────────────────────────────────────────────
PREMIUM_PHOTO = os.environ.get("PREMIUM_PHOTO", "").strip()
TELEGRAPH_PROVIDER = os.environ.get("TELEGRAPH_PROVIDER", "auto").strip().lower()

# ── Automatic poster fetch (TMDB primary, OMDb fallback) ───────────────────
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "e166a67b9b21ee3bd84bc189d567057b")
OMDB_API_KEY = os.environ.get("OMDB_API_KEY", "436aac9c")
POSTER_FETCH_TIMEOUT = int(os.environ.get("POSTER_FETCH_TIMEOUT", "6"))

# ── Typo-correction fallback (only runs when exact search finds nothing) ───
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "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")
GROQ_MODEL = os.environ.get("GROQ_MODEL", "llama-3.1-8b-instant")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "AQ.Ab8RN6IkIRyZr_PlKTFG8KLhxpArWz3yOFlJpCNqpc3fwlpuNg")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
AI_FETCH_TIMEOUT = int(os.environ.get("AI_FETCH_TIMEOUT", "6"))
FUZZY_MATCH_THRESHOLD = int(os.environ.get("FUZZY_MATCH_THRESHOLD", "82"))

# ── Movie Update Display Settings ─────────────────────────────────────────
LINK_PREVIEW = _bool("LINK_PREVIEW", False)  # Shows link preview instead of image
ABOVE_PREVIEW = _bool("ABOVE_PREVIEW", True)  # Shows link preview above text if True
TMDB_POSTER = _bool("TMDB_POSTER", True)  # Shows TMDB poster in notification
LANDSCAPE_POSTER = _bool("LANDSCAPE_POSTER", True)  # Shows landscape poster

# ── Web server (Koyeb requires the app to bind $PORT) ────────────────────────
PORT = int(os.environ.get("PORT", "8080"))

# ── Fast Download (optional — fully disabled until configured) ───────────────
STREAM_ONLY = _bool("STREAM_ONLY", False)  # True on the Oracle server (no bot, just streaming)
STREAM_SECRET = os.environ.get("STREAM_SECRET", "BQHBa2AAB2Gkf7fVzKe7laAj3-sVJdoVgs7kdqElm_ivE4bUGIML4SNioZOtM_oBIk-Gal_oszjfAT7QIumIVsCMXVuyD0Gh29p1204DwCQ03-H28cieNGmi7-q75p0LETReT3xm54yhXKu1lfcpwu5eNMs9YeI9uPD2yeplb1ma3HyEFnTgJLSGXSR6Ww2EcNvVvum25FElPQlQ___oEdfTMygfTOmILhxkk3ehTTg1a0TrbfdGooam7-1eggRmFHw4kOQbjWRIvvVegOwlt-PZEfHYBviqr0KQftEAjSJ2pS6kvVM5qioOyGbSK8iIKraNBRp6SWv9JZpkDxyRagtMhQbtaAAAAAHGKGRSAA").strip()   # must be identical on every host
HELPER_BOT_TOKENS = os.environ.get("HELPER_BOT_TOKENS", "").split()  # extra bots = more speed

# Public URL of THIS deployment (Koyeb/Render), e.g. https://my-bot.koyeb.app https://internal-raychel-filetokensender-50bf89aa.koyeb.app/
STREAM_BASE_URL = os.environ.get("STREAM_BASE_URL", "https://internal-raychel-filetokensender-50bf89aa.koyeb.app/").strip().rstrip("/")
STREAM_BANDWIDTH_LIMIT_GB = float(os.environ.get("STREAM_BANDWIDTH_LIMIT_GB", "100"))

# Oracle Always-Free stream server — leave ORACLE_STREAM_URL empty to keep it disabled.
ORACLE_STREAM_URL = os.environ.get("ORACLE_STREAM_URL", "").strip().rstrip("/")
ORACLE_BANDWIDTH_LIMIT_GB = float(os.environ.get("ORACLE_BANDWIDTH_LIMIT_GB", "10000"))

# Failover tuning — every one of these is optional.
STREAM_HEALTH_TIMEOUT = float(os.environ.get("STREAM_HEALTH_TIMEOUT", "2.5"))   # seconds for the Oracle /health probe
# Set on the ORACLE server only: when its own stream clients are down it 302-redirects /dl, /stream
# and /watch (same token) to this URL, e.g. your Koyeb app. Empty = redirect OFF.
STREAM_FALLBACK_URL = os.environ.get("STREAM_FALLBACK_URL", "").strip().rstrip("/")
# Oracle server only: where it saves its real monthly byte counter (it has no database).
STREAM_USAGE_FILE = os.environ.get("STREAM_USAGE_FILE", "stream_usage.json").strip()
# Bot/Koyeb only: GB already used this month before real counting began. Optional, set it once
# (e.g. from Koyeb's usage CSV) and remove it next month. 0 = off.
STREAM_LOCAL_BASELINE_GB = float(os.environ.get("STREAM_LOCAL_BASELINE_GB", "0") or 0)

# Move new links to the next host once a host passes this % of its monthly limit.
STREAM_SWITCH_PERCENT = int(os.environ.get("STREAM_SWITCH_PERCENT", "85"))
STREAM_LINK_TTL_HOURS = int(os.environ.get("STREAM_LINK_TTL_HOURS", "6"))
STREAM_DAILY_LIMIT = int(os.environ.get("STREAM_DAILY_LIMIT", "5"))
STREAM_PREMIUM_DAILY_LIMIT = int(os.environ.get("STREAM_PREMIUM_DAILY_LIMIT", "5"))
STREAM_PREFETCH = int(os.environ.get("STREAM_PREFETCH", "4"))            # chunks in flight per download
STREAM_MAX_CONNECTIONS = int(os.environ.get("STREAM_MAX_CONNECTIONS", "12"))
STREAM_MAX_PER_LINK = int(os.environ.get("STREAM_MAX_PER_LINK", "8"))    # download managers use several
FASTDL_ENABLED = bool(BIN_CHANNEL and STREAM_SECRET and (STREAM_BASE_URL or ORACLE_STREAM_URL))
FASTDL_SERVER_ENABLED = bool(BIN_CHANNEL and STREAM_SECRET)

# ── Web app (Telegram Mini App) ─────────────────────────────────────────────
WEBAPP_ENABLED = _bool("WEBAPP_ENABLED", True)
# Public https URL where /app is served. Defaults to the stream base URL (same Koyeb service).
WEBAPP_URL = (os.environ.get("WEBAPP_URL", "https://internal-raychel-filetokensender-50bf89aa.koyeb.app/").strip() or STREAM_BASE_URL).rstrip("/")
WEBAPP_SYNC_SECONDS = int(os.environ.get("WEBAPP_SYNC_SECONDS", "600"))  # how often new files are added to the catalog

# ── AdsGram rewarded-ad verification (webapp/adverify.py) ───────────────────
# ADSGRAM_BLOCK_ID = the Reward ad unit's id from partner.adsgram.ai ("<> Show code" -> Copy BlockID).
ADSGRAM_BLOCK_ID = os.environ.get("ADSGRAM_BLOCK_ID", "58841").strip().strip("\"'").strip()  # digits only, e.g. 12345
# Secret inside the Reward URL so only AdsGram can confirm a watched ad. Empty = made from BOT_TOKEN.
ADSGRAM_SECRET = os.environ.get("ADSGRAM_SECRET", "").strip() or hashlib.sha256(f"adsgram|{BOT_TOKEN}".encode()).hexdigest()[:24]
# True = a user is verified only after AdsGram's server also confirms the ad (needs the Reward URL set in
# AdsGram). Set false only while testing on an AdsGram *Test platform* (it sends no confirmation).
ADSGRAM_REQUIRE_REWARD = _bool("ADSGRAM_REQUIRE_REWARD", True)
# TEST ONLY: true = AdsGram returns a TEST ad even without moderation/fill, so you can check the setup works.
# AdsGram sends no confirmation for test ads, so verification skips that check while this is on. Turn it off for real use.
ADSGRAM_DEBUG_ADS = _bool("ADSGRAM_DEBUG_ADS", False)
# true = the page shows AdsGram's error reason under "No ad available" (useful while setting up; set false later).
ADSGRAM_SHOW_ERRORS = _bool("ADSGRAM_SHOW_ERRORS", True)
ADSGRAM_WAIT_SECONDS = int(os.environ.get("ADSGRAM_WAIT_SECONDS", "12"))  # how long to wait for that confirmation
ADSGRAM_ENABLED = bool(ADSGRAM_BLOCK_ID and WEBAPP_ENABLED and WEBAPP_URL and not STREAM_ONLY)
# Paste this into AdsGram -> ad unit -> "Reward URL" (also shown in /settings -> Verification).
ADSGRAM_REWARD_URL = f"{WEBAPP_URL}/adsgram/reward?userid=[userId]&key={ADSGRAM_SECRET}"

# ── Fail fast on missing essentials instead of crashing deep in pyrogram ────
_REQUIRED = {
    "API_ID": API_ID,
    "API_HASH": API_HASH,
    "DATABASE_URI": DATABASE_URI,
}
if not STREAM_ONLY:  # the Oracle stream server runs without the main bot token
    _REQUIRED["BOT_TOKEN"] = BOT_TOKEN
_missing = [k for k, v in _REQUIRED.items() if not v]
if _missing:
    raise SystemExit(
        f"Missing required environment variable(s): {', '.join(_missing)}. "
        f"Set them in your environment (see .env.sample)."
    )
