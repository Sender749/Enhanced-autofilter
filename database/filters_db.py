import asyncio
import logging
import re
import time
import unicodedata
from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError
import episodes as _eps
from config import COLLECTION_NAME
from database.client import db

logger = logging.getLogger(__name__)

files = db[COLLECTION_NAME]

_RESULT_FIELDS = {
    "file_name": 1, "caption": 1, "file_size": 1, "file_id": 1, "file_unique_id": 1,
}


async def ensure_indexes():
    """Call once at startup. Safe to call repeatedly — Mongo no-ops if present."""
    # `words` backs the primary search path (see search_files below) — a
    # plain multikey index Mongo builds automatically for an array field,
    # giving indexed, exact, stopword-free word lookups.
    await files.create_index([("words", ASCENDING)], name="words_idx")
    await files.create_index([("tkeys", ASCENDING)], name="tkeys_idx")
    await files.create_index([("file_unique_id", ASCENDING)], unique=True, name="uniq_file_idx")
    await files.create_index([("channel_id", ASCENDING)], name="channel_idx")
    logger.info("Database indexes ready.")


def display_name(doc: dict) -> str:
    """Captions carry the readable title/quality/language info admins write
    by hand; prefer that everywhere a file is shown, falling back to the
    raw filename only when there's no caption."""
    return (doc.get("caption") or "").strip() or doc.get("file_name", "Unnamed file")


async def export_all_captions(path: str) -> int:
    """Write every indexed file's display caption to a local text file, one
    per line — lets an admin see exactly what's really in the database
    (real formatting, real spelling) before tuning search behaviour.
    Streams via cursor so it stays memory-safe no matter the collection
    size. Returns the number of lines written."""
    count = 0
    with open(path, "w", encoding="utf-8") as f:
        cursor = files.find({}, {"file_name": 1, "caption": 1})
        async for doc in cursor:
            f.write(display_name(doc) + "\n")
            count += 1
    return count


# ══════════════════════════════════════════════════════════════════════════════
# WORD TOKENISING — shared by indexing (save_file) and searching (search_files)
# so the two sides always agree on what counts as "the same word". Splitting
# on any non-alphanumeric character makes it completely punctuation-agnostic
# (dots, underscores, brackets, hyphens all count as a separator) without
# ever altering the letters/numbers themselves — nothing is stemmed,
# corrected, or dropped the way MongoDB's own $text/English-stopword system
# would (that system was quietly discarding words like "and"/"from"
# entirely, which is what let "Vishwanath and Son" degrade into a
# bare "son" search).
# ══════════════════════════════════════════════════════════════════════════════

_WORD_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> list:
    return _WORD_RE.findall(text.lower())


# ══════════════════════════════════════════════════════════════════════════════
# INDEXING (auto + manual share this single entrypoint)
# ══════════════════════════════════════════════════════════════════════════════

async def save_file(media, channel_id: int | None = None) -> str:
    """
    Save one media item. `media` is a pyrogram Document/Video object with
    `.caption` and `.file_type` attached by the caller.

    Returns one of: 'saved', 'updated', 'duplicate', 'skipped', 'error'
    """
    file_name = getattr(media, "file_name", None)
    if not file_name:
        # No filename means nothing useful to search on — skip it.
        return "skipped"

    file_unique_id = getattr(media, "file_unique_id", None)
    if not file_unique_id:
        return "skipped"

    caption = getattr(media, "caption", "") or ""
    words = sorted(set(_tokenize(f"{file_name} {caption}")))
    tkeys = doc_title_keys(file_name, caption)

    doc = {
        "file_id": media.file_id,
        "file_unique_id": file_unique_id,
        "file_name": file_name,
        "file_size": getattr(media, "file_size", 0) or 0,
        "caption": caption,
        "words": words,
        "tkeys": tkeys,
        "tkv": KEY_VERSION,
        "file_type": getattr(media, "file_type", "document"),
        "mime_type": getattr(media, "mime_type", "") or "",
        "channel_id": channel_id,
        "indexed_at": time.time(),
    }

    try:
        await files.insert_one(doc)
        return "saved"
    except DuplicateKeyError:
        # Same file re-posted or re-indexed. If the caption changed, keep it
        # fresh — captions are edited more often than files are re-uploaded.
        existing = await files.find_one(
            {"file_unique_id": file_unique_id},
            {"caption": 1, "file_name": 1, "file_id": 1, "file_size": 1, "channel_id": 1, "tkv": 1},
        )
        if existing is None:
            return "duplicate"
        # Anything an admin can change by editing the post and re-indexing it: the caption, the
        # file name, and the file_id / size / channel the file is delivered from. (A stale
        # file_id would make the file undeliverable.) Title keys are rebuilt with the caption.
        fresh = {
            "caption": caption, "file_name": file_name, "file_id": doc["file_id"],
            "file_size": doc["file_size"], "channel_id": channel_id,
        }
        if all(existing.get(k) == v for k, v in fresh.items()) and existing.get("tkv") == KEY_VERSION:
            return "duplicate"
        await files.update_one(
            {"file_unique_id": file_unique_id},
            {"$set": {**fresh, "words": words, "tkeys": tkeys, "tkv": KEY_VERSION, "indexed_at": time.time()}},
        )
        return "updated"
    except Exception:
        logger.exception("save_file failed for %s", file_name)
        return "error"


async def total_files() -> int:
    return await files.estimated_document_count()


async def count_by_channel(channel_id: int) -> int:
    return await files.count_documents({"channel_id": channel_id})


async def backfill_word_index(batch_size: int = 500) -> int:
    """
    Migration for files indexed before the `words` / `tkeys` fields existed
    (tkeys = the spacing/symbol-proof title keys Stage 1 matches on).
    Safe to run repeatedly (idempotent) and safe to run while the bot is
    live — updates stream in small batches so it never holds a large chunk
    of the collection in memory or blocks the DB for long. The bot also runs
    this once in the background at startup.
    Returns the number of documents updated.
    """
    from pymongo import UpdateOne

    updated = 0
    batch = []
    cursor = files.find(
        {"$or": [{"words": {"$exists": False}}, {"tkeys": {"$exists": False}},
              {"tkv": {"$ne": KEY_VERSION}}]},
        {"file_name": 1, "caption": 1},
    )
    async for doc in cursor:
        file_name = doc.get("file_name", "") or ""
        caption = doc.get("caption", "") or ""
        words = sorted(set(_tokenize(f"{file_name} {caption}")))
        tkeys = doc_title_keys(file_name, caption)
        batch.append(UpdateOne({"_id": doc["_id"]}, {"$set": {"words": words, "tkeys": tkeys, "tkv": KEY_VERSION}}))
        if len(batch) >= batch_size:
            await files.bulk_write(batch, ordered=False)
            updated += len(batch)
            batch = []
            await asyncio.sleep(0.05)  # let live searches breathe
    if batch:
        await files.bulk_write(batch, ordered=False)
        updated += len(batch)
    return updated


# ══════════════════════════════════════════════════════════════════════════════
# RESULT FILTERING — season / language / year / quality / episode
# Extracted straight from file_name + caption text. Used two ways:
#   1. Post-search, to power the Season/Language/Year/Quality/Episode
#      filter buttons on a result page.
#   2. Up front, by parse_query() below, to pull the same kind of tag out
#      of the user's own typed query so it narrows Stage 1 search results
#      instead of being searched as if it were part of the title.
# ══════════════════════════════════════════════════════════════════════════════

# S01E05, "S02 E04", S01E05T08 (= episodes 5 to 8), and long-running shows (S68E1952).
_SE_PATTERN = re.compile(r"\bS(\d{1,2})\s?E(\d{1,4})(?:\s?T(\d{1,4}))?\b", re.IGNORECASE)
# S01, "Season 1", "Season.1", "1st Season".
_SEASON_PATTERN = re.compile(
    r"\bS(\d{1,2})\b|\bSeason[\s._-]*(\d{1,2})\b|\b(\d{1,2})(?:st|nd|rd|th)\s+Season\b", re.IGNORECASE)
# E05, Ep5, "Ep.05", "Episode 5", "Episode.5".
_EPISODE_PATTERN = re.compile(r"\bE(?:p(?:isode)?)?\.?\s*(\d{1,4})\b", re.IGNORECASE)
# Combined episodes: S01E05T08, E01-04, "Ep.01-05", "Episodes 1 to 5".
_RANGE_PATTERNS = (
    re.compile(r"\bS\d{1,2}\s?E(\d{1,4})\s?T\s?(\d{1,4})\b", re.IGNORECASE),
    re.compile(r"\bE(\d{1,4})\s?[-\u2013]\s?E?(\d{1,4})\b", re.IGNORECASE),
    re.compile(r"\bEp(?:isodes?)?\.?\s*(\d{1,4})\s?(?:[-\u2013]|to)\s?(?:E|Ep\.?)?\s?(\d{1,4})\b", re.IGNORECASE),
)
_COMPLETE_PATTERN = re.compile(r"\b(?:complete|comp|full\s+season|all\s+episodes)\b", re.IGNORECASE)
_YEAR_PATTERN = re.compile(r"\b(19[5-9]\d|20[0-3]\d)\b")

# canonical language -> every spelling/abbreviation seen in real captions
# that should count as that language. Keep this evidence-based: only add an
# abbreviation here once you've actually seen it used, since a short
# abbreviation can coincide with an unrelated real word (e.g. "pun" is also
# an English word) — the full names carry no such risk.
_LANGUAGE_ALIASES = {
    "hindi": ["hindi", "hin"],
    "english": ["english", "eng"],
    "tamil": ["tamil", "tam", "taml"],
    "telugu": ["telugu", "tel"],
    "kannada": ["kannada"],
    "malayalam": ["malayalam"],
    "bengali": ["bengali"],
    "punjabi": ["punjabi"],
    "marathi": ["marathi"],
    "gujarati": ["gujarati"],
    "urdu": ["urdu"],
    "korean": ["korean"],
    "japanese": ["japanese"],
    "chinese": ["chinese"],
    "spanish": ["spanish"],
    "french": ["french"],
    "german": ["german"],
    "dual audio": ["dual audio", "dual"],
    "multi audio": ["multi audio", "multi"],
}
_LANG_ALIAS_PATTERNS = {
    canonical: re.compile(r"\b(?:" + "|".join(re.escape(a) for a in aliases) + r")\b", re.IGNORECASE)
    for canonical, aliases in _LANGUAGE_ALIASES.items()
}

# (regex, code, label) — first match wins, ordered best quality first
_QUALITY_RULES = [
    (re.compile(r"\b(2160p|4k|uhd)\b", re.IGNORECASE), "2160p", "4K / 2160p"),
    (re.compile(r"\b1080p\b", re.IGNORECASE), "1080p", "1080p"),
    (re.compile(r"\b720p\b", re.IGNORECASE), "720p", "720p"),
    (re.compile(r"\b480p\b", re.IGNORECASE), "480p", "480p"),
    (re.compile(r"\b360p\b", re.IGNORECASE), "360p", "360p"),
    (re.compile(r"\bblu-?ray|bdrip\b", re.IGNORECASE), "bluray", "BluRay"),
    (re.compile(r"\bweb-?dl\b", re.IGNORECASE), "webdl", "WEB-DL"),
    (re.compile(r"\bwebrip\b", re.IGNORECASE), "webrip", "WEBRip"),
    (re.compile(r"\bhdrip\b", re.IGNORECASE), "hdrip", "HDRip"),
    (re.compile(r"\bhdtv\b", re.IGNORECASE), "hdtv", "HDTV"),
    (re.compile(r"\bdvdrip\b", re.IGNORECASE), "dvdrip", "DVDRip"),
    (re.compile(r"\b(cam|hdts|ts)\b", re.IGNORECASE), "cam", "CAM/TS"),
]
_QUALITY_RANK = {code: len(_QUALITY_RULES) - i for i, (_pat, code, _label) in enumerate(_QUALITY_RULES)}


def _doc_text(doc: dict) -> str:
    return f"{doc.get('file_name', '')} {doc.get('caption', '') or ''}"


def _season_of(text: str) -> int:
    return _eps.parse(text).season


def _episode_range_of(text: str):
    """(first, last) for a combined-episodes file (E01-04, E01 04, E01-E04, S01E05T08 ...), else None."""
    info = _eps.parse(text)
    if info.a and info.b > info.a:
        return info.a, info.b
    return None


def _episode_of(text: str) -> int:
    """The episode number of a SINGLE-episode file; for a combined file its first episode; else 0."""
    return _eps.parse(text).a


def _year_of(text: str) -> str:
    m = _YEAR_PATTERN.search(text)
    return m.group(0) if m else ""


def _languages_of(text: str) -> list:
    return [canonical for canonical, pat in _LANG_ALIAS_PATTERNS.items() if pat.search(text)]


def _language_matches(text: str, canonical: str) -> bool:
    pat = _LANG_ALIAS_PATTERNS.get(canonical)
    return bool(pat and pat.search(text))


def _quality_of(text: str) -> tuple:
    for pat, code, label in _QUALITY_RULES:
        if pat.search(text):
            return code, label
    return "", ""


def _quality_rank(text: str) -> int:
    code, _label = _quality_of(text)
    return _QUALITY_RANK.get(code, 0)


_RES_VALUE_RE = re.compile(r"\b(2160|1440|1080|720|576|540|480|360|240)p\b|\b(4k|uhd)\b", re.IGNORECASE)


def _resolution_value(text: str) -> int:
    m = _RES_VALUE_RE.search(text)
    if not m:
        return 0
    return int(m.group(1)) if m.group(1) else 2160


def _source_rank(text: str) -> int:
    """BluRay > WEB-DL > WEBRip > HDRip ... (the source part of _QUALITY_RULES)."""
    for pat, code, _label in _QUALITY_RULES[5:]:
        if pat.search(text):
            return _QUALITY_RANK.get(code, 0)
    return 0


def _order_key(doc: dict) -> tuple:
    """Series: newest season first; inside a season the single episodes from the last to the
    first, then the combined-episode files (E01-05, E01-03 ...), then the complete-season
    files. Every episode keeps its qualities together, best first (1080p, 720p, 480p).
    Movies: newest year first, qualities together, best first. Movies come before series."""
    text = _doc_text(doc)
    info = _eps.parse(text)
    season, episode, rng = info.season, info.a, _episode_range_of(text)
    res, src = _resolution_value(text), _source_rank(text)
    if season or episode or rng:
        if rng:
            kind, a, b = 1, -rng[1], -rng[0]
        elif episode:
            kind, a, b = 0, -episode, 0
        else:
            kind, a, b = 2, 0, 0
        return (1, -season, kind, a, b, -res, -src)
    year = _year_of(text)
    return (0, -(int(year) if year else 0), 0, 0, 0, -res, -src)


def order_results(results: list) -> list:
    """The display order of a result list (see _order_key). Stable for equal keys."""
    return sorted(results, key=_order_key)


# ══════════════════════════════════════════════════════════════════════════════
# RESOLUTION / SOURCE TAGS used by SEARCH (480p, 720p, 1080p ... and WEB-DL,
# HDRip, HDTC, HD ...). They are two separate, independent tags, so
# "1080p WEB-DL" means "1080p AND WEB-DL" — a file named "... 1080p WEB-DL"
# matches both. (The single Quality filter button above is unchanged.)
# Every pattern accepts each separator seen in real file names:
# "web dl", "web-dl", "web.dl", "web_dl", "webdl".
# ══════════════════════════════════════════════════════════════════════════════

_SEP = r"[\s\-._]?"

# (code, regex)
_RESOLUTION_RULES = [
    ("2160p", r"2160p|4k|uhd"),
    ("1440p", r"1440p"),
    ("1080p", r"1080p"),
    ("720p", r"720p"),
    ("576p", r"576p"),
    ("480p", r"480p"),
    ("360p", r"360p"),
    ("240p", r"240p"),
]

# (code, regex, word-index token alternatives). Specific tags come first and
# plain "hd" last, so "hd rip" is read as HDRip and never as "hd" + "rip".
_SOURCE_RULES = [
    ("webdl", rf"web{_SEP}dl", [["webdl"], ["web", "dl"]]),
    ("webrip", rf"web{_SEP}rip", [["webrip"], ["web", "rip"]]),
    ("bluray", rf"blu{_SEP}ray|bd{_SEP}rip|br{_SEP}rip",
     [["bluray"], ["blu", "ray"], ["bdrip"], ["bd", "rip"], ["brrip"], ["br", "rip"]]),
    ("hdrip", rf"hd{_SEP}rip", [["hdrip"], ["hd", "rip"]]),
    ("hdtv", r"hdtv", [["hdtv"]]),
    ("hdtc", rf"hd{_SEP}tc", [["hdtc"], ["hd", "tc"]]),
    ("hdcam", rf"hd{_SEP}cam", [["hdcam"], ["hd", "cam"]]),
    ("dvdrip", rf"dvd{_SEP}rip", [["dvdrip"], ["dvd", "rip"]]),
    ("dvdscr", rf"dvd{_SEP}scr", [["dvdscr"], ["dvd", "scr"]]),
    ("predvd", rf"pre{_SEP}dvd", [["predvd"], ["pre", "dvd"]]),
    ("ts", rf"hd{_SEP}ts|ts|telesync", [["hdts"], ["hd", "ts"], ["ts"], ["telesync"]]),
    ("cam", rf"cam(?:{_SEP}rip)?", [["cam"], ["camrip"], ["cam", "rip"]]),
    ("hd", rf"hd(?!{_SEP}(?:rip|tc|cam|ts)\b)", [["hd"]]),
]

_RES_TEXT_PATTERNS = {
    code: re.compile(rf"\b(?:{pat})\b", re.IGNORECASE) for code, pat in _RESOLUTION_RULES
}
_RES_FULL_PATTERNS = {
    code: re.compile(pat, re.IGNORECASE) for code, pat in _RESOLUTION_RULES
}
_SOURCE_TEXT_PATTERNS = {
    code: re.compile(rf"\b(?:{pat})\b", re.IGNORECASE) for code, pat, _t in _SOURCE_RULES
}
_SOURCE_FULL_PATTERNS = {
    code: re.compile(pat, re.IGNORECASE) for code, pat, _t in _SOURCE_RULES
}
_SOURCE_TOKENS = {code: tokens for code, _pat, tokens in _SOURCE_RULES}


def _resolution_code_of(tag: str):
    tag = tag.strip()
    for code, _pat in _RESOLUTION_RULES:
        if _RES_FULL_PATTERNS[code].fullmatch(tag):
            return code
    return None


def _source_code_of(tag: str):
    tag = tag.strip()
    for code, _pat, _tokens in _SOURCE_RULES:
        if _SOURCE_FULL_PATTERNS[code].fullmatch(tag):
            return code
    return None


def _resolution_matches(text: str, codes) -> bool:
    """True if the text carries ANY of the given resolution(s)."""
    codes = [codes] if isinstance(codes, str) else list(codes)
    return any(_RES_TEXT_PATTERNS[c].search(text) for c in codes if c in _RES_TEXT_PATTERNS)


def _source_matches(text: str, codes) -> bool:
    """True if the text carries EVERY given source tag."""
    codes = [codes] if isinstance(codes, str) else list(codes)
    return all(_SOURCE_TEXT_PATTERNS[c].search(text) for c in codes if c in _SOURCE_TEXT_PATTERNS)


# ══════════════════════════════════════════════════════════════════════════════
# CLEAN TITLE — cuts everything from the first season/episode/year/quality/
# language/technical-junk marker onward, since in real captions those tags
# always come after the title, never before or in the middle. This is the
# single canonical way both a query and a database caption get reduced to
# "just the title" before Stage 1 compares them for an exact match.
# ══════════════════════════════════════════════════════════════════════════════

# ── emoji / symbol / empty-bracket removal ──────────────────────────────────
# Used for everything shown to users (result page, trending list) and inside
# clean_title(), so a caption like "🎬 Movie ✦ 2024 ★ [ ]" is understood as
# plain "Movie 2024". Letters, digits, punctuation and every language's
# script are never touched. Removed: emojis (flags, skin tones, joined
# emojis, keycaps), decorative symbols (★ ✦ ➤ ● ◆ ♥ © ® ™ → | ~ • « » ...)
# and empty brackets ([] () {}). The zero-width joiner is only removed when
# it glues emojis together, so Indic scripts that use it stay intact.

def _build_decor_class() -> str:
    keep = set("°´")
    spans = []

    # every "Symbol, other/modifier" code point outside the letter scripts
    # (Greek ... Indic ... Tibetan, U+0370-U+1FFF, are skipped entirely)
    for cp in list(range(0x80, 0x370)) + list(range(0x2000, 0x20000)):
        ch = chr(cp)
        if ch not in keep and unicodedata.category(ch) in ("So", "Sk"):
            spans.append((cp, cp))
    # wholesale emoji / symbol blocks (also covers emojis newer than this
    # Python's Unicode database)
    spans.extend([
        (0x1F000, 0x1FAFF), (0x2600, 0x27BF), (0x2B00, 0x2BFF),
        (0x2190, 0x21FF), (0x27F0, 0x27FF), (0x2900, 0x297F),
        (0xFE0E, 0xFE0F), (0x20E3, 0x20E3), (0xE0020, 0xE007F),
        (0x203C, 0x203C), (0x2049, 0x2049), (0x2139, 0x2139),
        (0x3030, 0x3030), (0x303D, 0x303D),
    ])
    for ch in "|~•‣⁃∙·«»‹›※¦":
        spans.append((ord(ch), ord(ch)))

    spans.sort()
    merged = []
    for lo, hi in spans:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])

    def esc(cp):
        return "\\u%04X" % cp if cp <= 0xFFFF else "\\U%08X" % cp

    return "[" + "".join(
        esc(lo) if lo == hi else f"{esc(lo)}-{esc(hi)}" for lo, hi in merged
    ) + "]"


_DECOR_CLASS = _build_decor_class()
_KEYCAP_RE = re.compile(r"[0-9#*]\uFE0F?\u20E3")
_DECOR_RUN_RE = re.compile(_DECOR_CLASS + r"(?:\u200D?" + _DECOR_CLASS + r")*\u200D?")
_EMPTY_BRACKETS_RE = re.compile(r"\[\s*\]|\(\s*\)|\{\s*\}")
_EDGE_JUNK = " \t-–—:,;"


def clean_display_text(text: str) -> str:
    """Remove emojis, decorative symbols and empty brackets; keep the rest of
    the text exactly as it is (only the gaps left behind are tidied)."""
    if not text:
        return ""
    cleaned, n1 = _KEYCAP_RE.subn(" ", text)
    cleaned, n2 = _DECOR_RUN_RE.subn(" ", cleaned)
    n3 = 0
    while True:  # nested leftovers such as "([ ])" collapse step by step
        cleaned, n = _EMPTY_BRACKETS_RE.subn(" ", cleaned)
        if not n:
            break
        n3 += n
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if n1 or n2 or n3:
        cleaned = cleaned.strip(_EDGE_JUNK)
    return cleaned


_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*(?:\s[^>]*)?>")
_LANG_ALTS = "|".join(re.escape(a) for aliases in _LANGUAGE_ALIASES.values() for a in aliases)
_JUNK_ALTS = (
    r"s\d{1,2}e?\d{0,4}|e\d{2,4}|season[\s._-]*\d+|\d{1,2}(?:st|nd|rd|th)[\s._-]*season|combined\s+episodes?|complete\s+season|ep(?:isode)?[\s._-]*\d+|\d{3,4}p|4k|uhd|hdr\d*|"
    r"bluray|bdrip|remux|web-?dl|webrip|hdrip|dvdrip|hdtv|cam|hdts|ts|"
    r"hevc|x264|x265|avc|av1|aac|ddp\d?\.?\d?|dts|flac|mp3|ac3|mp4|mkv|avi|mov|webm|m4v|m2ts|"
    r"esubs?|subs?|subbed|dubbed|dual\s*audio|multi\s*audio|dual|multi|"
    + "|".join(pat for _code, pat, _tokens in _SOURCE_RULES) + "|"
    + _LANG_ALTS
)
_JUNK_RE = re.compile(r"\b(" + _JUNK_ALTS + r")\b.*", re.IGNORECASE)  # (used by plugins/learn.py)
_TAG_RE = re.compile(r"\b(" + _JUNK_ALTS + r")\b", re.IGNORECASE)

# "Soft" tags are ordinary words that are ALSO tags: a language name, Dual/Multi,
# Sub/Dubbed, Cam, TS. "Hindi" in "Pushpa Hindi 1080p" is a tag; "English" in
# "Johnny English Reborn" or "Cam" in "Video Cam Scam" is part of the title. So a
# soft tag only starts the tag zone when what follows it is ALSO tag-like (more
# tags, a number, a symbol, "Movie"/"Full"…, or the end of the text). Every
# other tag (720p, WEB-DL, x264, S01E02, Netflix…) always starts it.
_SOFT_RE = re.compile(
    r"(?:" + _LANG_ALTS + r"|dual\s*audio|multi\s*audio|dual|multi|esubs?|subs?|subbed|dubbed|cam|hdts|ts)",
    re.IGNORECASE,
)
_TAG_FILLER = frozenset({
    "movie", "movies", "film", "films", "full", "complete", "series", "show", "shows", "uncut",
    "unrated", "extended", "org", "original", "hq", "new", "latest", "web", "bollywood", "hollywood",
    "south", "audio", "version", "print", "quality", "episode", "episodes", "part", "dd", "and",
    "dub", "dubs", "kbps", "tsrip", "rip", "scr", "line", "hc", "bit", "atmos", "dolby", "digital",
    "sci", "fi", "combined", "completed", "season", "seasons", "all", "opus", "clear", "nf",
})
_NEXT_TOKEN_RE = re.compile(r"[\W_]*([^\W_]+)?")
_WORD_TOKEN_RE = re.compile(r"[^\W_]+")
_MIXED_TAG_RE = re.compile(r"[A-Za-z]{1,6}\d[\w]*|\d+[A-Za-z]+\d*")  # AAC5, DD5, 224Kbps, H264, 10bit


def _is_tag_token(tok: str) -> bool:
    if tok.isdigit() or tok.lower() in _TAG_FILLER or _MIXED_TAG_RE.fullmatch(tok):
        return True
    m = _TAG_RE.match(tok)
    return bool(m and m.end() == len(tok))


def _continues_title(t: str, soft_match):
    """If a soft tag (a language name, Cam, Dual…) is really a word of the
    title — "Johnny English Reborn", "Video Cam Scam", "A Korean Odyssey" —
    return where that title part ends: the start of the tag-like word that
    follows (or len(t)). Otherwise None.
    It is a title word when 1-3 plain words follow it, then tags or the end,
    the words are plain Latin text (a description in another script is not a
    title), and the tag word is written like the words around it (a lone
    lower-case "hindi" in "Ugly Aur Pagli hindi Ranvir Shorey …" is a tag)."""
    run, end = [], len(t)
    for m in _WORD_TOKEN_RE.finditer(t, soft_match.end()):
        if _is_tag_token(m.group(0)):
            end = m.start()
            break
        run.append(m.group(0))
        if len(run) > 3:
            return None
    if not run or not all(tok.isascii() for tok in run):
        return None
    if soft_match.group(1)[0].isupper() or t.islower():
        return end
    return None


def _tag_cut_position(t: str, start: int = 0) -> int:
    """Where the tag zone (language / quality / source / S01E01 …) starts in
    `t`, looking from `start`; len(t) when there is none."""
    ends = []  # where a title that kept a soft tag stops (at the next tag-like word)
    for m in _TAG_RE.finditer(t, start):
        if _SOFT_RE.fullmatch(m.group(1)):
            end = _continues_title(t, m)
            if end is not None:
                ends.append(end)
                continue
        return min([m.start()] + ends)
    return min(ends) if ends else len(t)


_FIRST_WORD_RE = re.compile(r"^[\W_]*\w+")
_TITLE_PUNCT_RE = re.compile(r"[._\-+\[\]()'\"~]+")
_TITLE_SPACE_RE = re.compile(r"\s{2,}")


# Characters that are invisible or blank but still count as "word" characters
# (Hangul filler U+3164 is the common one in real captions: 1,300+ captions
# start with it) — they must never become the "first word" of a title.
_INVISIBLE_RE = re.compile("[\u200b-\u200f\u2060\ufeff\u3164\u115f\u1160\u2800\u00a0]")
# "[TurabSSH] Beyblade S01E19" — a release-group tag in front of the title.
_LEADING_TAG_RE = re.compile(r"^\s*\[[^\]\n]{1,40}\]\s*")
# "720p • Jawan 2023" — a quality tag in front of the title.
_LEADING_RES_RE = re.compile(r"^[\W_]*(?:\d{3,4}p|4k|uhd)\b[\W_]*", re.IGNORECASE)
_HAS_LETTER_RE = re.compile(r"[^\W\d_]{2,}")  # a real word (2+ letters), not the "p" of 720p

# Words an admin approved as "not part of the title" (uploader / channel names
# such as "ToonWorld4All" at the front of captions). Loaded from the database at
# start-up and changed from the AI-learning review messages; only ever removed
# from the START of a title, and never when nothing else would be left.
_NOISE_WORDS: frozenset = frozenset()
_LEADING_WORD_RE = re.compile(r"^[\W_]*(\w+)")


def set_noise_words(words) -> None:
    global _NOISE_WORDS
    _NOISE_WORDS = frozenset(w.lower() for w in words if w)


def get_noise_words() -> frozenset:
    return _NOISE_WORDS
# "Action Movie  Rifle Ganj | Om Puri, ..." — a genre/language label plus the
# word Movie/Film in front of the title. Only the label+Movie pair is removed,
# never a bare "Crime" or "Family" (Crime Patrol, Family Guy are real titles).
# "S01 E08 Mastram", "S01 • E11 • Medusa", "E01-04 S01 • Farzi 2023", "S1 EP23 Fireworks of My
# Heart", "Episode 08 The Enormous Black Hole", "S03 Complete • Kota Factory": season / episode
# markers IN FRONT of the title. Without this the "title" of these files was the marker itself
# (S1, E01 04, S01 E08 Mastram) and no search for the real title could find them.
_LEADING_SE_RE = re.compile(
    r"^[\W_]*(?:"
    r"S\d{1,2}\s?E\d{1,4}(?:\s?[-T]\s?E?\d{1,4})?"
    r"|S\d{1,2}\s?[-\u2013\u2022]\s?\d{1,4}"
    r"|S\d{1,2}(?=[\s\W_])|Season[\s._-]*\d{1,2}"
    r"|E\d{1,4}(?:\s?[-\u2013]?\s?E?\d{1,4})?"
    r"|Ep(?:isodes?)?[\s._-]*\d{1,4}(?:\s?[-\u2013]\s?\d{1,4})?"
    r")(?![^\W_])[\W_]*",
    re.IGNORECASE,
)
# "Complete" / "Combined" are only markers right AFTER an S/E marker ("S03 Complete • Kota
# Factory"); at the very start they can be a real title word ("Complete Unknown").
_LEADING_SE_WORD_RE = re.compile(r"^[\W_]*(?:Complete|Comp|Combined)(?![^\W_])[\W_]*", re.IGNORECASE)


def _strip_leading_se(t: str) -> str:
    """Remove leading season/episode markers — but only when a real title follows them."""
    cur, stripped_any = t, False
    for _ in range(5):
        m = _LEADING_SE_RE.match(cur) or (stripped_any and _LEADING_SE_WORD_RE.match(cur))
        if not m:
            break
        rest = cur[m.end():]
        if not rest or not re.match(r"[^\W\d_]", rest):   # a title starts with a letter
            break
        cur, stripped_any = rest, True
    if cur is not t and _HAS_LETTER_RE.search(cur):
        first = re.match(r"[\W_]*([^\W_]+)", cur)
        cut = _tag_cut_position(cur, 0)
        # the first word must not itself be a tag ("S02 E04 Web Series 720p" has no title)
        if cut >= 2 and first and first.group(1).lower() not in _TAG_FILLER:
            return cur
    return t


_LEADING_LABEL_RE = re.compile(
    r"^\s*(?:action|drama|comedy|romantic|romance|thriller|horror|crime|family|adventure|"
    r"animation|animated|sci[\s-]?fi|south|bollywood|hollywood|punjabi|hindi|tamil|telugu|"
    r"malayalam|kannada|bhojpuri|bengali|marathi)\s+(?:movies?|films?)\s+", re.IGNORECASE,
)


def clean_title(text: str) -> str:
    # Captions are stored via Telegram's HTML rendering (message.caption.html),
    # so a bold/italic-formatted title arrives as literal "<b>Title</b>" —
    # strip that first, or a formatted caption's title never matches an
    # unformatted query, which used to make Stage 1 miss almost everything.
    t = _HTML_TAG_RE.sub(" ", text)
    # "Title | cast, cast, cast": everything after a pipe is description. Done
    # before clean_display_text, which would turn the pipe into a plain space.
    if "|" in t:
        left = t.split("|", 1)[0]
        if _HAS_LETTER_RE.search(left):
            t = left
    t = clean_display_text(t)
    # Underscore-separated file names ("Avengers_Infinity_War_2018_BluRay…"):
    # "_" counts as a word character, so without this no year / quality tag in
    # them is ever recognised and the whole file name becomes the "title".
    t = _INVISIBLE_RE.sub(" ", t.replace("_", " ")).strip()

    # Junk IN FRONT of the title: a [Group] tag, then a leading 720p/1080p.
    stripped = _LEADING_TAG_RE.sub("", t, count=1)
    if _HAS_LETTER_RE.search(stripped):
        t = stripped
    for _ in range(2):
        stripped = _LEADING_RES_RE.sub("", t, count=1)
        if stripped == t or not _HAS_LETTER_RE.search(stripped):
            break
        t = stripped
    stripped = _LEADING_LABEL_RE.sub("", t, count=1)
    if _HAS_LETTER_RE.search(stripped):
        t = stripped
    t = _strip_leading_se(t)
    if _NOISE_WORDS:
        for _ in range(4):
            m = _LEADING_WORD_RE.match(t)
            if not m or m.group(1).lower() not in _NOISE_WORDS:
                break
            rest = t[m.end():]
            if not _HAS_LETTER_RE.search(rest):
                break
            t = rest

    # A title can legitimately START with a language/tag word ("Hindi Medium",
    # "English Vinglish", "Sub Zero"). Keep the first word untouched and only
    # cut junk markers that come after it.
    head_match = _FIRST_WORD_RE.match(t)
    split = head_match.end() if head_match else 0
    stop = _tag_cut_position(t, split)

    # The release year is the most reliable end-of-title marker: in
    # "Jawan (2023) Extended Cut Bollywood Hindi ..." everything after it is
    # description, not title. Use the LAST year before the first quality /
    # language tag (so "Blade Runner 2049 (2017)" keeps "2049"), and only if
    # a real word stands in front of it (so "1917" and "2012" stay titles).
    cut = None
    for ym in _YEAR_PATTERN.finditer(t, 0, stop):
        if _HAS_LETTER_RE.search(t[:ym.start()]):
            cut = ym.start()
    if cut is not None:
        t = t[:cut]
    else:
        t = _YEAR_PATTERN.sub(" ", t)

    head_match = _FIRST_WORD_RE.match(t)
    if head_match:
        head, tail = t[:head_match.end()], t[head_match.end():]
        t = head + tail[:_tag_cut_position(tail)]
    else:
        t = t[:_tag_cut_position(t)]
    t = _TITLE_PUNCT_RE.sub(" ", t)
    return _TITLE_SPACE_RE.sub(" ", t).strip(" \t•|:,;/\\")


# ── Matching key ────────────────────────────────────────────────────────────
# One normalised form of a title that is identical for every harmless way of
# writing it, so "Spider-Man", "Spiderman" and "Spider Man" — or "The Vvaan:
# Force of the Forrest" and "The Vvaan Force of Forrest" — all give the SAME
# key. Built the same way for stored files (save_file) and typed queries
# (search_files), so Stage 1 can match on one indexed equality instead of
# comparing text. What it ignores:
#   * spacing           spider man = spiderman = spider-man
#   * every symbol      : - – — , ! ? & / ' " . _ ( ) [ ] ...
#   * words listed in _KEY_STOPWORDS (empty on purpose: "the/a/an" count)
# What it never ignores: digits and every other word — "Weak Hero Class 2"
# never matches "Weak Hero Class 1", and "You" never matches "You Love Me".
# Bump this whenever the rules that build a title key change (clean_title /
# title_key). Files stored with an older number are re-keyed automatically by
# the startup backfill, so a rule change never leaves old files behind.
KEY_VERSION = 5   # 5: season/episode markers in front of / after a title are cut (clean_title)
_KEY_STOPWORDS = frozenset()  # articles (the/a/an) are NOT dropped: "The Flash" and "Flash" are different titles
_KEY_WORD_RE = re.compile(r"[^\W_]+")
_KEY_APOSTROPHE_RE = re.compile(r"['\u2019\u2018`\u00b4]")
_KEY_POSSESSIVE_RE = re.compile(r"['\u2019\u2018`\u00b4]s\b", re.IGNORECASE)


def _key_of(text: str) -> str:
    t = clean_title(text).lower()
    return "".join(w for w in _KEY_WORD_RE.findall(t) if w not in _KEY_STOPWORDS)


def title_key_variants(text: str) -> list:
    """The key(s) a title can be found by. Usually one. A title with a
    possessive ("Mr. Bean's Holiday", "Schindler's List") gets two, because
    people type it both ways: "Beans" (apostrophe just removed) and "Bean"
    (the 's dropped)."""
    if not text:
        return []
    base = text.replace("&", " and ")
    keys = [_key_of(_KEY_APOSTROPHE_RE.sub("", base))]
    if _KEY_POSSESSIVE_RE.search(base):
        keys.append(_key_of(_KEY_APOSTROPHE_RE.sub("", _KEY_POSSESSIVE_RE.sub("", base))))
    return [k for k in dict.fromkeys(keys) if k]


def title_key(text: str) -> str:
    variants = title_key_variants(text)
    return variants[0] if variants else ""


def doc_title_keys(file_name: str, caption: str) -> list:
    """Every title key a stored file can be found by: from its caption (whole,
    and its first line when the caption has several) and from its file name."""
    caption = (caption or "").strip()
    sources = [caption, file_name or ""]
    if "\n" in caption:
        sources.insert(1, caption.split("\n", 1)[0])
    return sorted({k for src in sources for k in title_key_variants(src)})


def extract_meta(results: list) -> dict:
    """One pass over the full (unfiltered) result set. Returns the distinct
    filter values available, so filter buttons never offer an empty choice."""
    seasons, episodes, years = set(), set(), set()
    languages = set()
    qualities: dict = {}  # code -> label
    by_season: dict = {}  # season -> {"singles": set, "ranges": set, "pack": bool}

    for doc in results:
        text = _doc_text(doc)
        info = _eps.parse(text)
        season = info.season
        if season:
            seasons.add(season)
        for covered in info.seasons:
            seasons.add(covered)
        kind = _eps.kind(info)
        slot = by_season.setdefault(season, {"singles": set(), "ranges": set(), "pack": False})
        if kind == "single":
            episodes.add(info.a)
            slot["singles"].add(info.a)
        elif kind == "range":
            slot["ranges"].add((info.a, info.b))
        elif info.pack in ("complete", "combined", "season"):
            slot["pack"] = True
            for covered in info.seasons:
                by_season.setdefault(covered, {"singles": set(), "ranges": set(), "pack": False})["pack"] = True
        year = _year_of(text)
        if year:
            years.add(year)
        languages.update(_languages_of(text))
        code, label = _quality_of(text)
        if code:
            qualities[code] = label

    quality_order = [code for _pat, code, _label in _QUALITY_RULES]
    ordered_qualities = [(c, qualities[c]) for c in quality_order if c in qualities]

    return {
        "seasons": sorted(seasons),
        "episodes": sorted(episodes),
        # per season: {"singles": [1, 2, 3], "ranges": [(1, 4), (5, 8)], "pack": True when a
        # complete-season / combined pack exists} — the Episode menu is built from this
        "by_season": {sn: {"singles": sorted(v["singles"]), "ranges": sorted(v["ranges"]), "pack": v["pack"]}
                      for sn, v in by_season.items()},
        "years": sorted(years, reverse=True),
        "languages": sorted(languages),
        "qualities": ordered_qualities,
    }


def _episode_filter_ok(info, season, episode) -> bool:
    """Episode filter values:  "3"      episode 3 — its single files, the combined files that
                                        contain it and the complete-season packs
                               "r1-4"   exactly the combined files E01-E04
                               "c"      the complete-season / combined packs"""
    e = str(episode)
    if e == "c":
        return info.pack in ("complete", "combined", "season") and (not season or _eps.covers_season(info, int(season)))
    if e.startswith("r"):
        a, _, b = e[1:].partition("-")
        return info.a == int(a) and info.b == int(b)
    return _eps.episode_rank(info, int(season or 0), int(e)) is not None


def apply_filters(results: list, filters: dict) -> list:
    """AND-combine every active filter over the full result set."""
    if not filters:
        return results

    season = filters.get("season")
    episode = filters.get("episode")
    year = filters.get("year")
    quality = filters.get("quality")
    language = filters.get("language")
    resolution = filters.get("resolution")
    source = filters.get("source")

    out = []
    for doc in results:
        text = _doc_text(doc)
        info = _eps.parse(text) if (season or episode) else None
        if season and not _eps.covers_season(info, int(season)):
            continue
        if episode and not _episode_filter_ok(info, season, episode):
            continue
        if year and _year_of(text) != str(year):
            continue
        if quality and _quality_of(text)[0] != quality:
            continue
        if language and not _language_matches(text, language):
            continue
        if resolution and not _resolution_matches(text, resolution):
            continue
        if source and not _source_matches(text, source):
            continue
        out.append(doc)
    return out


# ══════════════════════════════════════════════════════════════════════════════
# RANKING — what the user asked for first, everything else below it
# ══════════════════════════════════════════════════════════════════════════════

_COMPLETE_WORDS_RE = re.compile(r"\b(?:complete[d]?|full\s+(?:season|series)|all\s+episodes?|combined)\b", re.IGNORECASE)


def want_of(tags: dict, query: str = "") -> dict:
    """The tags a search asked for. "complete season" / "all episodes" / "combined" in the
    query without an episode number means the complete-season packs."""
    want = {k: v for k, v in tags.items() if v}
    if not want.get("episode") and want.get("season") and _COMPLETE_WORDS_RE.search(query or ""):
        want["episode"] = "c"
    return want


def _doc_flags(doc: dict, want: dict) -> tuple:
    text = _doc_text(doc)
    info = _eps.parse(text)
    season, episode = want.get("season"), want.get("episode")
    s_ok = not season or _eps.covers_season(info, int(season))
    e_rank = 0
    if episode:
        if not s_ok:
            e_rank = None
        elif str(episode) == "c" or str(episode).startswith("r"):
            e_rank = 0 if _episode_filter_ok(info, season, episode) else None
        else:
            e_rank = _eps.episode_rank(info, int(season or 0), int(episode))
    l_ok = not want.get("language") or _language_matches(text, want["language"])
    r_ok = not want.get("resolution") or _resolution_matches(text, want["resolution"])
    src_ok = not want.get("source") or _source_matches(text, want["source"])
    y_ok = not want.get("year") or _year_of(text) == str(want["year"])
    return s_ok, e_rank, l_ok, r_ok, src_ok, y_ok


def rank_by_want(results: list, want: dict) -> tuple:
    """(ordered results, how many match EVERYTHING that was asked). The matching files come
    first — single-episode files, then combined files that contain the episode, then complete
    packs. Below them: the rest of the same season, then other seasons, each in the normal
    display order. With nothing asked, the order is untouched."""
    if not want:
        return list(results), len(results)
    scored = []
    for doc in results:
        s_ok, e_rank, l_ok, r_ok, src_ok, y_ok = _doc_flags(doc, want)
        full = s_ok and e_rank is not None and l_ok and r_ok and src_ok and y_ok
        penalty = (0 if full else 1, 0 if s_ok else 1, 3 if e_rank is None else e_rank,
                   0 if l_ok else 1, 0 if r_ok else 1, 0 if src_ok else 1, 0 if y_ok else 1)
        scored.append((penalty, _order_key(doc), doc, full))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in scored], sum(1 for t in scored if t[3])


def explain_gap(results: list, want: dict) -> dict | None:
    """Why part of a request cannot be met, in a form search.py turns into a short message.
         {"kind": "combined_only"}   the episode only exists inside combined / complete files
         {"kind": "episode_missing"} no file for that season + episode at all
         {"kind": "missing", "dims": [...], "available": {...}}  e.g. no Hindi for that episode
         {"kind": "combo_missing"}   each tag exists, never together
       None when everything asked for is available as asked."""
    flags = [(_doc_flags(d, want), d) for d in results]
    full = [(f, d) for f, d in flags if f[0] and f[1] is not None and f[2] and f[3] and f[4] and f[5]]
    if full:
        if want.get("episode") and str(want["episode"]).isdigit() and not any(f[1] == 0 for f, _ in full):
            ranges = sorted({(i.a, i.b) for i in (_eps.parse(_doc_text(d)) for _, d in full) if i.a and i.b > i.a})
            return {"kind": "combined_only", "ranges": ranges[:4],
                    "pack": any(f[1] == 2 for f, _ in full)}
        return None
    base = [(f, d) for f, d in flags if f[0] and f[1] is not None]
    if not base:
        return {"kind": "episode_missing"}
    dims, available = [], {}
    texts = [_doc_text(d) for _, d in base]
    checks = (("language", 2, lambda t: _languages_of(t)), ("resolution", 3, None), ("source", 4, None), ("year", 5, None))
    for dim, idx, lister in checks:
        if not want.get(dim):
            continue
        if not any(f[idx] for f, _ in base):
            dims.append(dim)
            if dim == "language":
                available["language"] = sorted({l for t in texts for l in _languages_of(t)})
            elif dim == "year":
                available["year"] = sorted({_year_of(t) for t in texts if _year_of(t)})
            else:
                available[dim] = sorted({label for t in texts for label in [_quality_of(t)[1]] if label})
    if dims:
        return {"kind": "missing", "dims": dims, "available": available}
    return {"kind": "combo_missing"}


# ══════════════════════════════════════════════════════════════════════════════
# SEARCH
# ══════════════════════════════════════════════════════════════════════════════

_MAX_FETCH = 500          # hard ceiling on results kept per query (menus are built from ALL files)
_CANDIDATE_FETCH = 3000   # how many word-index matches to pull before the
                           # exact-title re-check narrows them down — the
                           # final check is a cheap string compare, so this
                           # can afford to be generous

# Tag-extraction patterns match ONLY at the very end of the (remaining)
# query, one tag at a time, never touching the start/middle — this is what
# keeps a title that legitimately contains a language/quality-sounding word
# ("Hindi Medium", "1917") intact, while still pulling out tags a user
# actually appended ("... 1080p Hindi"). "Season 1"/"Season1"/"episode 3"/
# "ep3" are all recognised regardless of spacing (\s* matches zero spaces).
_TRAILING_SE_RE = re.compile(
    r"^(?P<title>.*\S)\s+S(?P<season>\d{1,2})E(?P<episode>\d{1,3})\s*$", re.IGNORECASE,
)
# "s01 e03", "s1 ep3", "s01-e03", "season 1 episode 3", "season 1 ep 03" — the way people really type it
_TRAILING_SE2_RE = re.compile(
    r"^(?P<title>.*\S)\s+S(?:eason)?[\s._-]*(?P<season>\d{1,2})[\s._,-]*(?:Episode|Ep|E)[\s._-]*(?P<episode>\d{1,3})\s*$",
    re.IGNORECASE,
)
_TRAILING_X_RE = re.compile(r"^(?P<title>.*\S)\s+(?P<season>\d{1,2})x(?P<episode>\d{1,3})\s*$", re.IGNORECASE)
_TRAILING_EP_SEASON_RE = re.compile(
    r"^(?P<title>.*\S)\s+(?:Episode|Ep)\.?\s*(?P<episode>\d{1,3})[\s,._-]+(?:of\s+)?S(?:eason)?[\s._-]*(?P<season>\d{1,2})\s*$",
    re.IGNORECASE,
)
# "ep 1 to 10", "episodes 1-10": a range request — dropped (the season is read next)
_TRAILING_EPRANGE_RE = re.compile(
    r"^(?P<title>.*\S)\s+(?:Episodes?|Eps?)\.?\s*\d{1,3}\s*(?:to|-|&)\s*\d{1,3}\s*$", re.IGNORECASE,
)
_SMALL_CAPS = {"ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ꜰ": "f", "ɢ": "g", "ʜ": "h", "ɪ": "i",
               "ᴊ": "j", "ᴋ": "k", "ʟ": "l", "ᴍ": "m", "ɴ": "n", "ᴏ": "o", "ᴘ": "p", "ǫ": "q", "ʀ": "r",
               "ꜱ": "s", "ᴛ": "t", "ᴜ": "u", "ᴠ": "v", "ᴡ": "w", "ʏ": "y", "ᴢ": "z"}


def normalize_query(text: str) -> str:
    """Fancy-font letters become plain ones: "𝓖𝓪𝓶𝓮 𝓸𝓯 𝓽𝓱𝓻𝓸𝓷𝓮𝓼" and small-caps "ɢᴀᴍᴇ ᴏꜰ ᴛʜʀᴏɴᴇꜱ"
    both search as "Game of thrones". (Fullwidth letters and ligatures too.)"""
    t = unicodedata.normalize("NFKC", text or "")
    return "".join(_SMALL_CAPS.get(c, c) for c in t).strip()


_TRAILING_SEASON_SPACED_RE = re.compile(r"^(?P<title>.*\S)\s+S\s+(?P<season1>\d{1,2})\s*$", re.IGNORECASE)  # "bloodhounds s 02"
_TRAILING_SEASON_RE = re.compile(
    r"^(?P<title>.*\S)\s+(?:S(?P<season1>\d{1,2})|Season[\s._-]*(?P<season2>\d{1,2}))\s*$", re.IGNORECASE,
)
# "1st season", "2nd season", "first season", "season one" — how people really write it.
_ORDINAL_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
                  "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10}
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                 "eight": 8, "nine": 9, "ten": 10}
_TRAILING_SEASON_WORD_RE = re.compile(
    r"^(?P<title>.*\S)\s+(?:"
    r"(?:(?P<ord_n>\d{1,2})(?:st|nd|rd|th)?|(?P<ord_w>" + "|".join(_ORDINAL_WORDS) + r"))[\s._-]*Season"
    r"|Season[\s._-]*(?P<num_w>" + "|".join(_NUMBER_WORDS) + r")"
    r")\s*$", re.IGNORECASE,
)
# Words people add after the title that are not part of it ("... season 2 full episodes").
_TRAILING_FILLER_RE = re.compile(
    r"^(?P<title>.*?\S)\s+(?:(?:full|complete|all)\s+(?:episodes?|seasons?|series)|episodes|"
    r"complete[d]?|\d{1,3}\s+episodes?)\s*$", re.IGNORECASE,
)
# "in" left over after the language was peeled: "... season 1 in hindi"
_TRAILING_IN_RE = re.compile(r"^(?P<title>.*\S)\s+in\s*$", re.IGNORECASE)
_TRAILING_EPISODE_RE = re.compile(
    r"^(?P<title>.*\S)\s+(?:Episode|Ep)\.?\s*(?P<episode>\d{1,3})\s*$", re.IGNORECASE,
)
_TRAILING_YEAR_RE = re.compile(r"^(?P<title>.*\S)\s+(?P<year>19[5-9]\d|20[0-3]\d)\s*$")
_TRAILING_RESOLUTION_RE = re.compile(
    r"^(?P<title>.*\S)\s+(?P<resolution>"
    + "|".join(pat for _code, pat in _RESOLUTION_RULES) + r")\s*$",
    re.IGNORECASE,
)
_TRAILING_SOURCE_RE = re.compile(
    r"^(?P<title>.*\S)\s+(?P<source>"
    + "|".join(pat for _code, pat, _tokens in _SOURCE_RULES) + r")\s*$",
    re.IGNORECASE,
)
_ALL_LANG_ALIASES = sorted(
    {alias for aliases in _LANGUAGE_ALIASES.values() for alias in aliases},
    key=len, reverse=True,
)
_TRAILING_LANG_RE = re.compile(    # "... in hindi", "... hindi dubbed"
    r"^(?P<title>.*\S)\s+(?:in\s+)?(?P<lang>" + "|".join(re.escape(a) for a in _ALL_LANG_ALIASES)
    + r")(?:\s+(?:dubbed|dub|audio|language))?\s*$",
    re.IGNORECASE,
)

_TRAILING_PATTERNS = [
    ("filler", _TRAILING_FILLER_RE),
    ("se", _TRAILING_SE_RE),
    ("se2", _TRAILING_SE2_RE),
    ("se2", _TRAILING_X_RE),
    ("se2", _TRAILING_EP_SEASON_RE),
    ("eprange", _TRAILING_EPRANGE_RE),
    ("season", _TRAILING_SEASON_RE),
    ("season", _TRAILING_SEASON_SPACED_RE),
    ("season_word", _TRAILING_SEASON_WORD_RE),
    ("episode", _TRAILING_EPISODE_RE),
    ("year", _TRAILING_YEAR_RE),
    ("resolution", _TRAILING_RESOLUTION_RE),
    ("source", _TRAILING_SOURCE_RE),
    ("language", _TRAILING_LANG_RE),
    ("in_tail", _TRAILING_IN_RE),
]


def parse_query(query: str) -> tuple:
    """
    Split a raw user query into (title, tags) by repeatedly peeling a
    recognised tag off the END of the query only. Returns the untouched
    title (same words, same order, same spelling the user typed) plus
    whichever of season/episode/year/quality/language were found trailing
    it. Never strips a query down to nothing — a query that IS just "1917"
    stays a title, not a year.
    `resolution` (480p/720p/1080p/...) and `source` (WEB-DL/HDRip/HDTC/HD/...)
    come back as lists of codes (or None).
    """
    title = re.sub(r"\s+", " ", query.strip())
    tags = {"season": None, "episode": None, "year": None, "language": None,
            "resolution": None, "source": None}
    if not title:
        return title, tags

    progress = True
    peeled = False
    while progress:
        progress = False
        for kind, pattern in _TRAILING_PATTERNS:
            m = pattern.match(title)
            if not m:
                continue
            if kind == "in_tail" and not peeled:
                continue  # a title that merely ends with "in" stays whole
            candidate = m.group("title").strip()
            if not candidate:
                continue  # would empty the title out — refuse and try nothing else this round

            if kind in ("filler", "eprange", "in_tail"):
                pass
            elif kind == "season_word":
                num = (int(m.group("ord_n")) if m.group("ord_n")
                       else _ORDINAL_WORDS.get((m.group("ord_w") or "").lower())
                       or _NUMBER_WORDS.get((m.group("num_w") or "").lower()))
                tags["season"] = tags["season"] if tags["season"] is not None else num
            elif kind in ("se", "se2"):
                tags["season"] = tags["season"] if tags["season"] is not None else int(m.group("season"))
                tags["episode"] = tags["episode"] if tags["episode"] is not None else int(m.group("episode"))
            elif kind == "season":
                num = m.group("season1") or m.group("season2")
                tags["season"] = tags["season"] if tags["season"] is not None else int(num)
            elif kind == "episode":
                tags["episode"] = tags["episode"] if tags["episode"] is not None else int(m.group("episode"))
            elif kind == "year":
                tags["year"] = tags["year"] or m.group("year")
            elif kind == "resolution":
                code = _resolution_code_of(m.group("resolution"))
                if code and code not in (tags["resolution"] or []):
                    tags["resolution"] = (tags["resolution"] or []) + [code]
            elif kind == "source":
                code = _source_code_of(m.group("source"))
                if code and code not in (tags["source"] or []):
                    tags["source"] = (tags["source"] or []) + [code]
            elif kind == "language":
                langs = _languages_of(m.group("lang"))
                if langs and not tags["language"]:
                    tags["language"] = langs[0]

            title = candidate
            peeled = True
            progress = True
            break  # restart the pattern list against the now-shorter title

    return title, tags


# ══════════════════════════════════════════════════════════════════════════════
# TAG-ONLY QUERIES — e.g. "Hindi", "2024", "Hindi 2024", "1080p", "Hindi 2024
# 720p WEB-DL". There is no title in such a query, so the exact-title search
# below has nothing to compare and used to return nothing. Here the tags ARE
# the search: every file whose name/caption carries all of them is returned.
# Only queries made up purely of language / year / resolution / source tags
# are treated this way — anything else goes through the normal title search
# exactly as before.
# ══════════════════════════════════════════════════════════════════════════════

def parse_tag_only_query(query: str):
    """Return {"languages", "year", "resolution", "source"} if the query
    consists ONLY of tags, else None. languages/resolution/source are lists
    of codes (maybe empty), year is a string or None."""
    text = re.sub(r"\s+", " ", (query or "").lower()).strip()
    if not text:
        return None

    sources, resolutions, languages = [], [], []
    for code, _pat, _tokens in _SOURCE_RULES:
        text, n = _SOURCE_TEXT_PATTERNS[code].subn(" ", text)
        if n:
            sources.append(code)
    for code, _pat in _RESOLUTION_RULES:
        text, n = _RES_TEXT_PATTERNS[code].subn(" ", text)
        if n:
            resolutions.append(code)
    for canonical, pat in _LANG_ALIAS_PATTERNS.items():
        text, n = pat.subn(" ", text)
        if n:
            languages.append(canonical)
    years = set(_YEAR_PATTERN.findall(text))
    text = _YEAR_PATTERN.sub(" ", text)

    if _tokenize(text):
        return None  # a real title word is present — not a tag-only query
    if len(years) > 1:
        return None  # two different years — ambiguous, leave to normal flow
    year = next(iter(years), None)
    if not (sources or resolutions or languages or year):
        return None
    return {"languages": languages, "year": year, "resolution": resolutions, "source": sources}


def is_language_year_query(query: str) -> bool:
    """True for a query that is only language / year / resolution / quality tags."""
    return parse_tag_only_query(query) is not None


async def _search_by_tags(query: str) -> list:
    parsed = parse_tag_only_query(query)
    if not parsed:
        return []
    languages, year = parsed["languages"], parsed["year"]
    resolutions, sources = parsed["resolution"], parsed["source"]

    # The `words` index narrows the candidates; the same regex helpers the
    # filter buttons use then make the final decision, so results here always
    # agree with them.
    conditions = []
    if year:
        conditions.append({"words": year})
    for language in languages:
        tokens = [a for a in _LANGUAGE_ALIASES[language] if " " not in a]
        conditions.append({"words": {"$in": tokens}})
    if resolutions:
        tokens = []
        for code, pat in _RESOLUTION_RULES:
            if code in resolutions:
                tokens.extend(_tokenize(pat.replace("|", " ")))
        conditions.append({"words": {"$in": sorted(set(tokens))}})
    for code in sources:
        alternatives = [
            {"words": alt[0]} if len(alt) == 1 else {"words": {"$all": alt}}
            for alt in _SOURCE_TOKENS[code]
        ]
        conditions.append(alternatives[0] if len(alternatives) == 1 else {"$or": alternatives})
    mongo_query = conditions[0] if len(conditions) == 1 else {"$and": conditions}

    cursor = files.find(mongo_query, _RESULT_FIELDS).limit(_CANDIDATE_FETCH)
    candidates = await cursor.to_list(length=_CANDIDATE_FETCH)

    results = []
    for doc in candidates:
        text = _doc_text(doc)
        if year and _year_of(text) != year:
            continue
        if not all(_language_matches(text, language) for language in languages):
            continue
        if resolutions and not _resolution_matches(text, resolutions):
            continue
        if sources and not _source_matches(text, sources):
            continue
        results.append(doc)

    results.sort(key=lambda d: -_quality_rank(_doc_text(d)))
    return results[:_MAX_FETCH]


async def rekey_docs_with_word(word: str, batch_size: int = 500) -> int:
    """Recompute the search keys of every file whose name/caption contains
    `word` — run after an admin adds/removes a noise word, so existing files
    follow the new rule immediately instead of waiting for a full rebuild."""
    from pymongo import UpdateOne

    updated, batch = 0, []
    async for doc in files.find({"words": word.lower()}, {"file_name": 1, "caption": 1}):
        tkeys = doc_title_keys(doc.get("file_name", "") or "", doc.get("caption", "") or "")
        batch.append(UpdateOne({"_id": doc["_id"]}, {"$set": {"tkeys": tkeys, "tkv": KEY_VERSION}}))
        if len(batch) >= batch_size:
            await files.bulk_write(batch, ordered=False)
            updated += len(batch)
            batch = []
            await asyncio.sleep(0.05)
    if batch:
        await files.bulk_write(batch, ordered=False)
        updated += len(batch)
    return updated


async def related_titles(query: str, limit: int = 8) -> list:
    """
    Titles in the database related to a query that has no exact match. Used
    only after the normal search failed, to offer buttons:
      * titles that START with the query   ("pushpa" -> "Pushpa The Rise")
      * titles that CONTAIN it as whole words, shown after those
                                            ("rifle ganj" -> "Chhota Rifle Ganj Part 2")
    Matching is on whole words ("jawan" never offers "Jawani ..."), ignores
    spacing/symbols like the normal search ("spiderman" offers "Spider Man No
    Way Home"), and only returns titles LONGER than the query. The "contains"
    kind is only used for queries of 2+ words or 5+ letters, so a short word
    like "you" can't pull in half the database. Returns clean display titles.
    """
    title = parse_query(query)[0]
    qkeys = title_key_variants(title)
    if not qkeys or min(len(k) for k in qkeys) < 2:
        return []

    docs = {}
    # Starts-with candidates: tkeys is indexed, an anchored prefix regex uses it.
    cond = [{"tkeys": {"$regex": "^" + re.escape(k)}} for k in qkeys]
    cursor = files.find({"$or": cond}, {"file_name": 1, "caption": 1}).limit(_CANDIDATE_FETCH)
    for doc in await cursor.to_list(length=_CANDIDATE_FETCH):
        docs[doc["_id"]] = doc

    # Contains candidates: the word index narrows it; whole-word position is
    # verified below.
    qwords = _tokenize(clean_title(title))
    if qwords and (len(qwords) >= 2 or min(len(k) for k in qkeys) >= 5):
        cursor = files.find({"words": {"$all": qwords}}, {"file_name": 1, "caption": 1}).limit(_CANDIDATE_FETCH)
        for doc in await cursor.to_list(length=_CANDIDATE_FETCH):
            docs.setdefault(doc["_id"], doc)

    longest = max(len(k) for k in qkeys)
    allow_contains = bool(qwords) and (len(qwords) >= 2 or min(len(k) for k in qkeys) >= 5)
    groups: dict = {}  # normalised title -> {"count", "shown", "contains"}
    for doc in docs.values():
        seen = set()
        for src in {display_name(doc), doc.get("file_name", "") or ""}:
            shown = clean_title(src)
            tokens = _KEY_WORD_RE.findall(_KEY_APOSTROPHE_RE.sub("", shown).lower())
            hit = None  # (start index, end index) of the query inside the title
            for start in range(len(tokens)):
                if start > 0 and not allow_contains:
                    break
                acc = ""
                for end in range(start, len(tokens)):
                    acc += tokens[end]
                    if acc in qkeys:
                        hit = (start, end)
                        break
                    if len(acc) >= longest:
                        break
                if hit:
                    break
            if not hit or (hit[0] == 0 and hit[1] == len(tokens) - 1):
                continue  # no match, or the title IS the query (normal search's job)
            norm = " ".join(tokens)
            if norm in seen:
                continue
            seen.add(norm)
            g = groups.setdefault(norm, {"count": 0, "shown": {}, "contains": hit[0] > 0})
            g["count"] += 1
            g["shown"][shown] = g["shown"].get(shown, 0) + 1

    ranked = sorted(groups.items(), key=lambda kv: (kv[1]["contains"], -kv[1]["count"], len(kv[0])))
    return [max(g["shown"].items(), key=lambda kv: kv[1])[0] for _norm, g in ranked[:limit]]


async def _search_core(query: str, use_alias: bool = True):
    """Every file whose title IS the query's title — before any tag filter and before any cap.
    Returns (files, tags, title), or None when no title is left (the query was only tags)."""
    title, tags = parse_query(query)
    query_key = clean_title(title).lower()
    if not query_key:
        return None  # no title left: the query is just tags

    key_source = title  # raw title text (keeps apostrophes for the key variants)
    if use_alias:
        # Admin-approved alias ("hindi madium" -> "hindi medium"). Only the
        # title is swapped; tags from the query are still applied below.
        # Imported here because alias_db itself imports this module.
        from database.alias_db import get_alias
        aliased = await get_alias(query_key)
        if aliased:
            # The alias may itself carry a tag ("last kingdom s01"): split it like a typed
            # query. Tags the user typed win; the alias only fills in the missing ones.
            alias_title, alias_tags = parse_query(aliased)
            query_key = key_source = alias_title
            for name, value in alias_tags.items():
                if tags.get(name) is None:
                    tags[name] = value

    # Primary path: one indexed lookup on the spacing/symbol-proof title key
    # ("spiderman" = "spider man" = "Spider-Man", "force of the forrest" =
    # "force of forrest"). Files not yet migrated to tkeys fall through to the
    # original word-index + exact clean-title path below.
    results = []
    qkeys = title_key_variants(key_source)
    if qkeys:
        cursor = files.find({"tkeys": {"$in": qkeys}}, _RESULT_FIELDS).limit(_CANDIDATE_FETCH)
        results = await cursor.to_list(length=_CANDIDATE_FETCH)

    if not results:
        words = _tokenize(query_key)
        if not words:
            return [], tags, title
        cursor = files.find({"words": {"$all": words}}, _RESULT_FIELDS).limit(_CANDIDATE_FETCH)
        candidates = await cursor.to_list(length=_CANDIDATE_FETCH)
        results = [doc for doc in candidates if clean_title(display_name(doc)).lower() == query_key]

    return results, tags, title


async def search_files(query: str, use_alias: bool = True) -> list:
    """
    Stage 1 search. Deliberately simple and strict:
      1. Pull any trailing season/episode/year/quality/language tag off the
         query (never touching the title itself).
      2. Reduce the remaining title to its clean form (same cut used on
         database captions) and require an EXACT match — not "contains
         these words", a full match — so a short query like "You" only
         ever matches a file whose title genuinely IS "You", never "You
         Love Me"; and "Weak Hero Class 2" never matches a file that's
         actually "Weak Hero Class 1". A word-index lookup narrows the
         candidates first purely for speed; the exact-title check is what
         actually decides the result, so the narrowing step can never let
         a wrong file through on its own.
      3. Hard-filter by whatever tags were pulled out in step 1.
    Callers paginate the returned list in memory — one DB round trip per
    query, not one per page.
    """
    query = query.strip()
    if not query:
        return []

    # A query made only of tags (language / year / resolution / quality) is a
    # tag search, decided before any title cleaning so a language word at the
    # start of a title can never be mistaken for it (or vice versa).
    if parse_tag_only_query(query) is not None:
        return await _search_by_tags(query)

    core = await _search_core(query, use_alias)
    if core is None:
        # No title left to match — if the query is just tags (language, year,
        # resolution, quality), search by those instead of returning nothing.
        return await _search_by_tags(query)
    results, tags, _title = core

    active_tags = {k: v for k, v in tags.items() if v is not None}
    if active_tags:
        results = apply_filters(results, active_tags)

    return order_results(results)[:_MAX_FETCH]


async def title_candidates(title: str, use_alias: bool = True) -> list:
    """Every file of a title, uncapped (up to the candidate limit), in no particular order."""
    core = await _search_core(title, use_alias)
    return core[0] if core else []


async def search_title(query: str) -> dict | None:
    """A plain title search with no tags. The results page keeps up to _MAX_FETCH files, but its
    Season / Episode / Language … menus are built from ALL the title's files, so a 315-file series
    still lists every season. None when the title is not found or the query carries tags."""
    core = await _search_core(query)
    if core is None:
        return None
    results, tags, title = core
    if not results or any(v is not None for v in tags.values()):
        return None
    ordered = order_results(results)
    return {
        "title": clean_title(display_name(results[0])) or title, "title_query": title,
        "results": ordered[:_MAX_FETCH], "meta": extract_meta(results), "filters": {}, "want": {},
        "gap": None, "full": len(ordered), "truncated": len(ordered) > _MAX_FETCH,
    }


async def ranked_search(query: str) -> dict | None:
    """
    A search that carries tags (season / episode / language / quality / year…) for a title that
    exists. The results page shows only the requested season / episode (they come back as
    pre-selected `filters`), but ALL the title's files stay in the cache, so the Season and Episode
    menus list every season and episode. Language, resolution, source and year are soft: files
    that match come first, the rest follow (see rank_by_want), and when part of the request cannot
    be met `gap` explains what is missing (see explain_gap).

    Returns None when the query has no tags, the title is not found, or the requested SEASON
    does not exist at all — the season-menu flow (relaxed_search) handles that last case.
    """
    title, tags = parse_query(query)
    want = want_of(tags, query)
    if not want:
        return None
    core = await _search_core(title)  # title only: every file of the title, no tag filtering
    if core is None or not core[0]:
        return None
    everything = core[0]
    season = want.get("season")
    if season and not any(_eps.covers_season(_eps.parse(_doc_text(d)), int(season)) for d in everything):
        return None
    filters = {}
    if season:
        filters["season"] = str(season)
    if want.get("episode"):
        filters["episode"] = str(want["episode"])
        if not apply_filters(everything, filters):   # that episode has no file at all: show its season
            filters.pop("episode")
    ordered, full = rank_by_want(everything, want)
    return {
        "title": clean_title(display_name(everything[0])) or title,
        "title_query": title,
        "results": ordered[:_MAX_FETCH],
        "meta": extract_meta(everything),
        "filters": filters,
        "want": want,
        "full": full,
        "gap": explain_gap(everything, want),
        "truncated": len(ordered) > _MAX_FETCH,
    }


async def search_by_title_keys(keys: list) -> list:
    """Every file stored under any of these title keys (a title with several
    spellings has several), best quality first — the same ordering search_files uses."""
    if not keys:
        return []
    cursor = files.find({"tkeys": {"$in": list(keys)}}, _RESULT_FIELDS).limit(_CANDIDATE_FETCH)
    results = await cursor.to_list(length=_CANDIDATE_FETCH)
    return order_results(results)[:_MAX_FETCH]


async def relaxed_search(query: str) -> dict | None:
    """
    For a query whose TITLE exists but whose extra tag (season / episode / year
    / language / quality) matches no file — "loki s05", "jawan 2024". Called
    only after search_files() came back empty.

    Returns None when the title itself isn't found (so the normal fuzzy /
    suggestion stages carry on). Otherwise:
      title    clean display title of the matched files
      all      every file of that title
      results  the files that still fit the tags which DO exist (or all of
               them if no combination fits)
      dropped  names of the requested tags nothing matched ("season", "year"…)
      tags     the tags the user asked for
      meta     extract_meta(all) — available seasons / years / languages…
    """
    query = query.strip()
    if not query or parse_tag_only_query(query) is not None:
        return None
    title, tags = parse_query(query)
    active = {k: v for k, v in tags.items() if v is not None}
    if not active:
        return None

    everything = await search_files(title)  # title only: no tag filtering
    if not everything:
        return None

    kept, dropped = {}, []
    for name, value in active.items():
        probe = {name: value}
        if name == "episode" and active.get("season") is not None:
            probe["season"] = active["season"]  # "episode 9" only counts inside that season
        if apply_filters(everything, probe):
            kept[name] = value
        else:
            dropped.append(name)

    partial = apply_filters(everything, kept) if kept else everything
    if not partial:  # each tag exists alone, but never together
        dropped, partial = list(active), everything

    return {
        "title": clean_title(display_name(everything[0])) or title,
        "all": everything,
        "results": partial,
        "dropped": dropped,
        "tags": active,
        "meta": extract_meta(everything),
    }


async def get_file_by_id(object_id: str) -> dict | None:
    from bson import ObjectId
    from bson.errors import InvalidId
    try:
        oid = ObjectId(object_id)
    except InvalidId:
        return None
    return await files.find_one({"_id": oid})
