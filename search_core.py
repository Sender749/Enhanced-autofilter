"""
One search pipeline for the bot AND the web app.

`resolve(query)` runs exactly the stages the bot's search runs (plugins/search.py, handle_search),
in the same order, and returns WHAT WAS FOUND as plain data, with no Telegram code in it:

  1. the words as typed, then without admin filter words, then without filler words
  2. exact / ranked title search (season, episode, language, year, quality tags)  -> mode "files"
     - the words also match other titles                                           -> mode "titles"
  3. the title exists but the extra tag matches nothing                            -> mode "relaxed"
  4. admin aliases, then phrase search over every title in the database            -> "files" / "titles"
  5. typo fixer (fuzzy match over every title)                                     -> mode "fuzzy"
  6. a whole title inside the query plus extra words                               -> mode "titles"
  7. related titles from the database, else TMDB / OMDb / AI suggestions           -> "related" / "suggestions"
  8. nothing                                                                       -> mode "none"

Result dict keys: mode, typed, query (what was actually searched / the corrected title),
files (file docs, best first), buttons (title groups), more_buttons (other titles when `files`
holds the exact one), alternatives (other close titles after a typo fix), suggestions (titles to try),
note (short human text, or None).

The helpers it relies on (ranked_search, buttons_for, fuzzy_correct, suggest_titles, ...) are the bot's own,
so improving any of them improves bot and web app together. Pipeline changes belong HERE.
"""
import logging

from database.alias_db import alias_query
from database.filters_db import (
    is_language_year_query, normalize_query, ranked_search, related_titles, relaxed_search,
    search_files, search_title,
)
from database.settings_db import get_settings
from filterwords import apply_filter_words, find_words
from strings import ADULT_WEB_NOTE
from spellcheck import fuzzy_alternatives, fuzzy_correct, suggest_titles
from titleindex import buttons_for, files_for_button, inside_buttons

logger = logging.getLogger(__name__)


def _result(typed: str) -> dict:
    return {"mode": "none", "typed": typed, "query": typed, "files": [], "buttons": [], "more_buttons": [],
            "alternatives": [], "suggestions": [], "note": None}


async def resolve(query: str, settings: dict | None = None) -> dict:
    # These small helpers live in the bot's search plugin (single source of truth).
    from plugins.search import _has_tags, _narrow_by_query_tags, _strip_filler, _title_choice

    settings = settings or await get_settings()
    typed = normalize_query(query or "")
    out = _result(typed)
    if not typed:
        out["mode"] = "empty"
        return out

    # What to try, in order: as typed; without the admin's filter words; without filler words.
    variants = [typed]
    emptied = False
    if settings.get("filter_words"):
        filtered = apply_filter_words(typed, settings["filter_words"])
        if filtered != typed:
            if filtered:
                variants.append(filtered)
            else:
                emptied = True
    bare = _strip_filler(variants[-1])
    if bare and bare.lower() != variants[-1].lower() and bare not in variants:
        variants.append(bare)

    # Stage 1: exact / ranked search
    results, query, ranked = [], variants[-1], None
    for candidate in variants:
        if not is_language_year_query(candidate):
            ranked = await ranked_search(candidate) or await search_title(candidate)
            if ranked:
                results, query = ranked["results"], candidate
                break
        results = await search_files(candidate)
        if results:
            query = candidate
            break
    lang_year_only = is_language_year_query(query)

    if not results and emptied:
        out["mode"] = "empty"
        return out

    # Same rule as the bot: nothing found + an adult word -> "movies/series/anime only".
    if not results and find_words(typed, settings.get("adult_words")):
        out.update(mode="adult", note=ADULT_WEB_NOTE)
        return out

    if results:
        choice = None
        if not lang_year_only and not _has_tags(query):
            choice = await _title_choice(query)
        if choice and choice["mode"] == "buttons":
            out.update(mode="titles", query=query, buttons=choice["buttons"], note="Which one do you mean?")
            return out
        more = [b for b in choice["buttons"] if b["tier"] != 0] if choice else []
        out.update(mode="files", query=query, files=results, more_buttons=more)
        return out

    # The title exists but the extra tag matches nothing: show what does exist.
    if not lang_year_only:
        relaxed = await relaxed_search(query)
        if relaxed:
            dropped = ", ".join(relaxed.get("dropped") or []) or "that"
            out.update(mode="relaxed", query=relaxed["title"], files=relaxed["results"],
                       note=f"{dropped.capitalize()} isn't available. Showing what we have for {relaxed['title']}.")
            return out

    # Admin-approved aliases steer every later stage (alias version first).
    alias_variants, seen = [], {v.lower() for v in variants}
    for v in variants:
        aliased = await alias_query(v)
        if aliased and aliased.lower() not in seen:
            seen.add(aliased.lower())
            alias_variants.append(aliased)
    variants = alias_variants + variants

    # Phrase search: titles that are / start with / contain the words (spelling-proof).
    if not lang_year_only:
        buttons, used = [], query
        for candidate in variants:
            buttons = await buttons_for(candidate)
            if buttons:
                used = candidate
                break
        if buttons:
            if len(buttons) == 1 and buttons[0]["tier"] <= 3:
                found = _narrow_by_query_tags(await files_for_button(buttons[0]), used)
                if found:
                    out.update(mode="files", query=buttons[0]["title"], files=found)
                    return out
            else:
                out.update(mode="titles", query=used, buttons=buttons, note="Which one do you mean?")
                return out

    # Typo fixer: fuzzy match against every title in the database.
    hit, used = None, query
    for candidate in variants:
        hit = await fuzzy_correct(candidate)
        if hit:
            used = candidate
            break
    if hit:
        resolved_query, found = hit
        alternatives = await fuzzy_alternatives(used, resolved_query)
        out.update(mode="fuzzy", query=resolved_query, files=found, alternatives=alternatives,
                   note=f"Showing results for “{resolved_query}”.")
        return out

    # A whole title sits inside the query plus extra words (cast name, channel name...).
    if not lang_year_only:
        inside, used = [], query
        for candidate in variants:
            inside = await inside_buttons(candidate)
            if inside:
                used = candidate
                break
        if inside:
            out.update(mode="titles", query=used, buttons=inside, note="Which one do you mean?")
            return out

    # Related titles from our own database, else TMDB / OMDb / AI suggestions.
    related = []
    for candidate in variants:
        related = await related_titles(candidate)
        if related:
            break
    if related:
        out.update(mode="related", query=query, suggestions=related, note="Not found. Related titles:")
        return out
    suggestions = []
    for candidate in variants:
        suggestions = await suggest_titles(candidate)
        if suggestions:
            break
    if suggestions:
        out.update(mode="suggestions", query=query, suggestions=suggestions, note="Not found. Did you mean:")
        return out

    out.update(mode="none", query=query, note="Not found.")
    return out
