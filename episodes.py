"""
Season / episode structure of ONE file, read from its name or caption.

Written against your real captions (about 26,000 series files). The shapes it
understands, with how often they occur:

    S01 E01                   single episode            (most common)
    S02 Ep.11-20 / E01-04     combined episodes (a range)
    S03 E05-E08 / E01 - E04   combined episodes
    S01 E01 E08 COMBINED      combined: first and last episode given
    S01 E01 04                combined: caption cleaners drop the hyphen -> "E01 04"
    S07 [E01-04] COMBINED     combined, in brackets
    S01 (Complete Season)     complete-season pack
    S01 COMBINED / Complete   complete-season pack (no episode numbers)
    S01 / "Season 1"          a season file with no episode info -> treated as a season pack
    S01-S05                   several seasons in one pack

Pure functions, no I/O, no network: it runs inside the search and the filter
buttons, so it must stay fast (results are cached per text).
"""
import re
from collections import namedtuple
from functools import lru_cache

# season: int (0 = unknown) · seasons: tuple of every season a multi-season pack covers
# a, b: first / last episode (0 = no episode info; equal for a single episode)
# pack: "" | "complete" | "combined" | "season" (a season file with no episode info)
EpInfo = namedtuple("EpInfo", "season seasons a b pack")

_NONE = EpInfo(0, (), 0, 0, "")

_TAGS = re.compile(r"<[^>]+>")
_BRACKETS = re.compile(r"[\[\](){}]")
_DASHES = re.compile(r"[\u2013\u2014\u2212~]")

_EWORD = r"E(?:p(?:i(?:sodes?)?)?)?"          # E / Ep / Epi / Episode(s)

# S01 E01 — optionally followed by a second episode (range / pair / bare number)
_SE = re.compile(
    r"\bS(?:eason)?[\s._|-]*0*(?P<s>\d{1,2})"
    r"[\s._|-]*" + _EWORD + r"[\s._|-]*0*(?P<a>\d{1,4})(?![\dp])"
    r"(?:"
    r"\s*(?:-|to|&|\+|,)\s*(?:" + _EWORD + r"[\s._|-]*)?0*(?P<b>\d{1,4})(?!\d)(?!\.\d)(?!\s?p\b)(?!\s?bit)"
    r"|\s+" + _EWORD + r"[\s._|-]*0*(?P<b2>\d{1,4})(?![\dp])"
    r"|\s+0*(?P<b3>\d{1,3})(?![\w.])(?!\s+\d{1,2}(?!\w))(?!\s*(?:p|bit|kbps|mb|gb|ch)\b)"
    r")?",
    re.IGNORECASE,
)
_SEASON_RANGE = re.compile(r"\bS0*(?P<x>\d{1,2})\s*(?:-|to|&)\s*S0*(?P<y>\d{1,2})\b", re.IGNORECASE)
_S_DASH_N = re.compile(r"\bS0*(?P<s>\d{1,2})\s*-\s*0*(?P<n>\d{1,3})\b(?!\s*-)", re.IGNORECASE)
_SEASON = re.compile(r"\b(?:S|Season[\s._-]*)0*(?P<s>\d{1,2})\b|\b(?P<o>\d{1,2})(?:st|nd|rd|th)\s+Season\b", re.IGNORECASE)
_EP_RANGE = re.compile(
    r"\b" + _EWORD + r"[\s._|-]*0*(?P<a>\d{1,4})(?![\dp])"
    r"(?:\s*(?:-|to|&)\s*(?:" + _EWORD + r"[\s._|-]*)?0*(?P<b>\d{1,4})(?!\d)(?!\.\d)(?!\s?p\b)"
    r"|\s+" + _EWORD + r"[\s._|-]*0*(?P<b2>\d{1,4})(?![\dp])"
    r"|\s+0*(?P<b3>\d{1,3})(?![\w.])(?!\s+\d{1,2}(?!\w))(?!\s*(?:p|bit|kbps|mb|gb|ch)\b))",
    re.IGNORECASE,
)
_EP_SINGLE = re.compile(r"\b(?:Ep(?:isode)?\.?|E)[\s._-]*0*(?P<a>\d{1,4})(?![\dp])", re.IGNORECASE)
_COMPLETE = re.compile(r"\b(?:complete(?:d)?(?:\s+(?:season|series))?|all\s+(?:episodes?|seasons?)|full\s+(?:season|series))\b",
                       re.IGNORECASE)
_COMBINED = re.compile(r"\bcombined(?:\s+episodes?)?\b", re.IGNORECASE)


def _clean(text: str) -> str:
    t = _TAGS.sub(" ", text or "").replace("_", " ")
    if t.count(".") >= 3 and t.count(" ") < 3:   # "S01.Ep.01.TO.06.Hindi.mkv"
        t = t.replace(".", " ")
    t = _DASHES.sub("-", t)
    t = _BRACKETS.sub(" | ", t)
    return re.sub(r"\s+", " ", t)


@lru_cache(maxsize=60000)
def parse(text: str) -> EpInfo:
    """Season / episode structure of a file name or caption (see the module doc)."""
    t = _clean(text)

    m = _SE.search(t)
    if m:
        season, a = int(m.group("s")), int(m.group("a"))
        second = m.group("b") or m.group("b2") or m.group("b3")
        b = int(second) if second else a
        limit = 30 if m.group("b3") else 80
        if b < a or b - a > limit:   # "E05 - Some Title", a date, or a number that is not an episode
            b = a
        return EpInfo(season, (), a, b, "")

    sr = _SEASON_RANGE.search(t)
    if sr and int(sr.group("y")) > int(sr.group("x")):
        x, y = int(sr.group("x")), int(sr.group("y"))
        return EpInfo(x, tuple(range(x, min(y, 60) + 1)), 0, 0, "complete")

    er = _EP_RANGE.search(t)
    sm = _SEASON.search(t)
    season = 0
    if sm:
        season = int(sm.group("s") or sm.group("o"))

    sd = _S_DASH_N.search(t) if not er else None
    if sd and not er:                       # "S01-09": episodes 1-9 of season 1
        return EpInfo(int(sd.group("s")), (), 1, int(sd.group("n")), "")

    if er:
        a = int(er.group("a"))
        second = er.group("b") or er.group("b2") or er.group("b3")
        b = int(second) if second else a
        limit = 30 if er.group("b3") else 80
        if b < a or b - a > limit:
            b = a
        return EpInfo(season, (), a, b, "")

    # a loose single "E05" / "Episode 9": series files with no season in the caption
    # (Hindi serials, anime) are episode-only files
    es = _EP_SINGLE.search(t)
    if es and not (_COMPLETE.search(t) and season):
        a = int(es.group("a"))
        bare_e = es.group(0)[:2].lower() != "ep"   # "E3" (not "Ep 3" / "Episode 3")
        if a < (1000 if bare_e else 10000):
            return EpInfo(season, (), a, a, "")

    if _COMPLETE.search(t):
        return EpInfo(season, (), 0, 0, "complete")
    if _COMBINED.search(t):
        return EpInfo(season, (), 0, 0, "combined" if season else "combined")
    if season:
        return EpInfo(season, (), 0, 0, "season")
    return _NONE


def covers_season(info: EpInfo, season: int) -> bool:
    """Does this file belong to `season`? (A multi-season pack covers all of its seasons.)"""
    return info.season == season or season in info.seasons


def episode_rank(info: EpInfo, season: int, episode: int):
    """How well does this file serve a request for S<season> E<episode>?
        0  a single-episode file for exactly that episode
        1  a combined file whose range contains it
        2  a complete-season / combined pack of that season (it contains every episode)
           (a season file with no episode info counts too: single episodes always carry an E number)
        None  anything else
    `season` 0 means the request named no season."""
    if season and not covers_season(info, season):
        return None
    if info.a and info.a == info.b:
        return 0 if info.a == episode else None
    if info.a and info.a < info.b:
        return 1 if info.a <= episode <= info.b else None
    if info.pack in ("complete", "combined", "season"):   # a season file with no episode numbers = the whole season
        return 2
    return None


def kind(info: EpInfo) -> str:
    """'single' · 'range' · 'pack' · 'none'"""
    if info.a and info.a == info.b:
        return "single"
    if info.a and info.a < info.b:
        return "range"
    if info.pack:
        return "pack"
    return "none"
