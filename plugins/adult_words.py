"""
/adultwords, /set_adultword, /remove_adultword  (admins only)

A search that finds no file and contains one of these words gets the "this bot is only
for movies, series, TV shows and anime" message with a button to the adult bot
(search.py and search_core.py). Works in groups and in the bot's DM; several words /
phrases are comma-separated. Same style as plugins/filter_words.py.
"""
import html

from pyrogram import Client, filters

from config import ADMINS
from database.settings_db import get_settings, update_settings
from filterwords import parse_word_list
from strings import (
    ADULTWORDS_LIST_TXT, ADULTWORDS_EMPTY_TXT,
    SET_ADULTWORD_USAGE, SET_ADULTWORD_OK,
    REMOVE_ADULTWORD_USAGE, REMOVE_ADULTWORD_OK,
)

_TEXT_LIMIT = 4000


def _fmt(words: list) -> str:
    return ", ".join(f"<code>{html.escape(w)}</code>" for w in words) or \
        "—"


@Client.on_message(filters.command("adultwords") & filters.user(ADMINS))
async def adultwords_cmd(_, message):
    settings = await get_settings()
    words = settings.get("adult_words") or []
    if not words:
        await message.reply_text(ADULTWORDS_EMPTY_TXT)
        return

    lines, size, shown = [], 0, 0
    for w in words:
        line = f"• <code>{html.escape(w)}</code>"
        if size + len(line) > _TEXT_LIMIT:
            break
        lines.append(line)
        size += len(line) + 1
        shown += 1
    text = ADULTWORDS_LIST_TXT.format(count=len(words), words="\n".join(lines))
    if shown < len(words):
        text += f"\n… and {len(words) - shown} more"
    await message.reply_text(text)


@Client.on_message(filters.command("set_adultword") & filters.user(ADMINS))
async def set_adultword_cmd(_, message):
    args = message.text.split(maxsplit=1)
    new_words = parse_word_list(args[1]) if len(args) > 1 else []
    if not new_words:
        await message.reply_text(SET_ADULTWORD_USAGE)
        return

    settings = await get_settings()
    current = list(settings.get("adult_words") or [])
    added = [w for w in new_words if w not in current]
    existing = [w for w in new_words if w in current]
    if added:
        settings = await update_settings({"adult_words": current + added})

    await message.reply_text(SET_ADULTWORD_OK.format(
        added=_fmt(added), existing=_fmt(existing), total=len(settings.get("adult_words") or []),
    ))


@Client.on_message(filters.command("remove_adultword") & filters.user(ADMINS))
async def remove_adultword_cmd(_, message):
    args = message.text.split(maxsplit=1)
    targets = parse_word_list(args[1]) if len(args) > 1 else []
    if not targets:
        await message.reply_text(REMOVE_ADULTWORD_USAGE)
        return

    settings = await get_settings()
    current = list(settings.get("adult_words") or [])
    removed = [w for w in targets if w in current]
    missing = [w for w in targets if w not in current]
    if removed:
        remaining = [w for w in current if w not in removed]
        settings = await update_settings({"adult_words": remaining})

    await message.reply_text(REMOVE_ADULTWORD_OK.format(
        removed=_fmt(removed), missing=_fmt(missing), total=len(settings.get("adult_words") or []),
    ))
