"""
Web app catalog. Two extra collections, the main files collection is only read:

  webapp_items   one doc per file  (_id = the file's own _id): parsed season /
                 episode range / pack / quality / languages, linked to a title.
  webapp_titles  one doc per title (_id = stable title key): name, kind, poster
                 and metadata from TMDB, counters and sort timestamps.

`sync()` is incremental (only files newer than the last run) and idempotent, so
it is safe to run on a timer. `enrich_loop()` fills in posters in the
background at a polite rate; titles without a confident TMDB match keep
meta_status="none" and the app renders a styled fallback card for them.
"""
import asyncio
import logging
import re
import time

import aiohttp
from pymongo import ASCENDING, DESCENDING, ReplaceOne, UpdateOne
from rapidfuzz import fuzz

from config import TMDB_API_KEY, OMDB_API_KEY
from database.client import db
from database.filters_db import files, display_name
from webapp.parser import parse, key as title_key, category

logger = logging.getLogger(__name__)

items = db["webapp_items"]
titles = db["webapp_titles"]
state = db["webapp_state"]
lists = db["webapp_lists"]

_WORD = re.compile(r"[^\W_]+")  # letters/digits of any script
_GENRES = {
    28: "Action", 12: "Adventure", 16: "Animation", 35: "Comedy", 80: "Crime", 99: "Documentary",
    18: "Drama", 10751: "Family", 14: "Fantasy", 36: "History", 27: "Horror", 10402: "Music",
    9648: "Mystery", 10749: "Romance", 878: "Sci-Fi", 10770: "TV Movie", 53: "Thriller",
    10752: "War", 37: "Western", 10759: "Action & Adventure", 10762: "Kids", 10763: "News",
    10764: "Reality", 10765: "Sci-Fi & Fantasy", 10766: "Soap", 10767: "Talk", 10768: "War & Politics",
}

_sync_lock = asyncio.Lock()
changed: list = []  # callbacks run after a sync that added/updated files (the API uses it to refresh its cache)
_OVERLAP = 120  # seconds re-read on every sync, so a file saved at the same moment as a sync is never missed


def tokens(text: str) -> list:
    return _WORD.findall((text or "").lower())


async def ensure_indexes():
    await items.create_index([("tkey", ASCENDING), ("season", ASCENDING)], name="item_title_idx")
    await titles.create_index([("last_indexed_at", DESCENDING)], name="t_recent_idx")
    await titles.create_index([("release_ts", DESCENDING)], name="t_release_idx")
    await titles.create_index([("words", ASCENDING)], name="t_words_idx")
    await titles.create_index([("kind", ASCENDING), ("last_indexed_at", DESCENDING)], name="t_kind_idx")
    await titles.create_index([("meta_status", ASCENDING), ("last_indexed_at", DESCENDING)], name="t_meta_idx")
    await titles.create_index([("lead_lang", ASCENDING), ("last_indexed_at", DESCENDING)], name="t_lead_idx")


# ── sync: files -> items + titles ───────────────────────────────────────────

def _year_ts(year) -> float | None:
    try:
        return time.mktime((int(year), 1, 1, 0, 0, 0, 0, 0, 0))
    except Exception:
        return None


async def _refresh_titles(tkeys: list):
    """Recompute counters for the given titles from their items."""
    pipeline = [
        {"$match": {"tkey": {"$in": tkeys}}},
        {"$group": {
            "_id": "$tkey", "n": {"$sum": 1}, "name": {"$first": "$name"}, "year": {"$max": "$year"},
            "series": {"$sum": {"$cond": ["$is_series", 1, 0]}}, "anime": {"$max": "$anime"},
            "seasons": {"$addToSet": "$season"}, "q": {"$addToSet": "$quality"},
            "langs": {"$push": "$langs"}, "leads": {"$push": "$lead"},
            "first": {"$min": "$indexed_at"}, "last": {"$max": "$indexed_at"},
        }},
    ]
    ops = []
    anime_meta = {t["_id"] async for t in titles.find({"_id": {"$in": tkeys}, "anime_meta": True}, {"_id": 1})}
    async for g in items.aggregate(pipeline):
        langs = sorted({l for ls in g["langs"] for l in (ls or [])})
        is_series = g["series"] * 2 > g["n"]
        kind = "anime" if ((g.get("anime") or g["_id"] in anime_meta) and is_series) else ("series" if is_series else "movie")
        qs = sorted({q for q in g["q"] if q}, key=lambda x: -int(x[:-1]))
        seasons = sorted(s for s in g["seasons"] if s is not None)
        leads = [x for x in g["leads"] if x]
        lead_lang = max(set(leads), key=leads.count) if leads else None
        set_doc = {
            "lead_lang": lead_lang, "kind": kind, "file_count": g["n"], "seasons": seasons, "langs": langs, "qualities": qs,
            "first_indexed_at": g["first"], "last_indexed_at": g["last"],
        }
        on_insert = {"name": g["name"], "year": g["year"], "words": sorted(set(tokens(g["name"]))),
                     "meta_status": "pending", "release_ts": _year_ts(g["year"]), "rating": None}
        ops.append(UpdateOne({"_id": g["_id"]}, {"$set": set_doc, "$setOnInsert": on_insert}, upsert=True))
    if ops:
        await titles.bulk_write(ops, ordered=False)


async def sync(full: bool = False, batch: int = 1000, rematch: bool = False) -> int:
    """Parse files newer than the last sync. Returns files processed.
    full=True re-parses everything; rematch=True also re-checks every poster/metadata match."""
    if _sync_lock.locked():
        return 0
    async with _sync_lock:
        if rematch:
            await titles.update_many({}, {"$set": {"rematch": True}})
        st = await state.find_one({"_id": "sync"}) or {}
        last = 0.0 if full else float(st.get("last_ts") or 0.0)
        cursor = files.find({"indexed_at": {"$gt": max(0.0, last - _OVERLAP) if last else 0.0}}, {
            "caption": 1, "file_name": 1, "file_size": 1, "mime_type": 1, "file_type": 1, "indexed_at": 1,
        }).sort("indexed_at", ASCENDING)
        total, ops, touched, newest = 0, [], set(), last

        async def flush():
            nonlocal ops, touched
            if ops:
                await items.bulk_write(ops, ordered=False)
                await _refresh_titles(list(touched))
            ops, touched = [], set()

        async for doc in cursor:
            name = display_name(doc)
            p = parse(name)
            k = title_key(p)
            newest = max(newest, doc.get("indexed_at") or 0)
            if not k or "junk_or_empty_caption" in p["flags"]:
                continue
            ops.append(ReplaceOne({"_id": doc["_id"]}, {
                "tkey": k, "name": p["title"], "year": p["year"], "is_series": p["is_series"], "anime": p["anime"],
                "season": p["season"], "ep_from": p["ep_from"], "ep_to": p["ep_to"], "pack": p["pack"],
                "bonus": p["bonus"], "quality": p["quality"], "langs": p["langs"], "lead": p["lead"],
                "size": doc.get("file_size") or 0, "label": name[:400],
                "mime": doc.get("mime_type") or "", "indexed_at": doc.get("indexed_at") or 0,
            }, upsert=True))
            touched.add(k)
            total += 1
            if len(ops) >= batch:
                await flush()
                await asyncio.sleep(0)
        await flush()
        if full:
            valid = await items.distinct("tkey")
            gone = await titles.delete_many({"_id": {"$nin": valid}})
            if gone.deleted_count:
                logger.info("Web app catalog: removed %s outdated title cards.", gone.deleted_count)
        await state.update_one({"_id": "sync"}, {"$set": {"last_ts": newest, "ran_at": time.time()}}, upsert=True)
        if total:
            logger.info("Web app catalog sync: %s files processed.", total)
            for cb in changed:
                try:
                    cb()
                except Exception:
                    logger.warning("catalog change callback failed", exc_info=True)
        return total


# ── info page details (cast, director, runtime ...), fetched once per title and cached ──────────

def _tmdb_details(d: dict, mt: str) -> dict:
    credits = d.get("credits") or {}
    cast = [c["name"] for c in credits.get("cast", [])[:10] if c.get("name")]
    if mt == "movie":
        people = [c["name"] for c in credits.get("crew", []) if c.get("job") == "Director"][:3]
        runtime, date, label = d.get("runtime"), d.get("release_date"), "Director"
        countries = [c.get("name") for c in d.get("production_countries", [])][:3]
    else:
        people = [c["name"] for c in d.get("created_by", []) if c.get("name")][:3]
        rt = d.get("episode_run_time") or []
        runtime, date, label = (rt[0] if rt else None), d.get("first_air_date"), "Created by"
        countries = d.get("origin_country") or []
    return {
        "tagline": d.get("tagline") or None, "genres": [g["name"] for g in d.get("genres", [])],
        "cast": cast, "director": people, "director_label": label, "runtime": runtime or None,
        "release_date": date or None, "languages": [l.get("english_name") for l in d.get("spoken_languages", []) if l.get("english_name")],
        "countries": countries, "status": d.get("status"), "seasons": d.get("number_of_seasons"),
        "episodes": d.get("number_of_episodes"), "rating": round(d.get("vote_average") or 0, 1) or None,
        "votes": d.get("vote_count") or None,
    }


async def _omdb_details(session, t: dict):
    params = {"apikey": OMDB_API_KEY, "t": t.get("display_name") or t["name"], "plot": "short",
              "type": "movie" if t.get("kind") == "movie" else "series"}
    if t.get("year") and t.get("kind") == "movie":
        params["y"] = t["year"]
    async with session.get("https://www.omdbapi.com/", params=params) as r:
        if r.status != 200:
            return None
        d = await r.json(content_type=None)
    if d.get("Response") != "True":
        return {}
    clean = lambda v: [x.strip() for x in (v or "").split(",") if x.strip() and x.strip() != "N/A"]
    rt = (d.get("Runtime") or "").split(" ")[0]
    try:
        rating = float(d.get("imdbRating"))
    except Exception:
        rating = None
    return {
        "tagline": None, "genres": clean(d.get("Genre")), "cast": clean(d.get("Actors"))[:10],
        "director": clean(d.get("Director") if d.get("Director") != "N/A" else d.get("Writer")),
        "director_label": "Director" if d.get("Director") not in (None, "N/A") else "Writer",
        "runtime": int(rt) if rt.isdigit() else None, "release_date": None, "released_text": d.get("Released"),
        "languages": clean(d.get("Language")), "countries": clean(d.get("Country")), "status": None,
        "seasons": int(d["totalSeasons"]) if (d.get("totalSeasons") or "").isdigit() else None, "episodes": None,
        "rating": rating, "votes": None,
    }


async def fetch_details(t: dict) -> dict:
    """Details for the info page. Saved on the title, so it is looked up only once.
    Returns {} (and saves nothing) if the lookup could not be done right now."""
    det = None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
            if t.get("tmdb_id"):
                first = t.get("tmdb_type") or ("movie" if t.get("kind") == "movie" else "tv")
                for mt in (first, "tv" if first == "movie" else "movie"):
                    async with s.get(f"https://api.themoviedb.org/3/{mt}/{t['tmdb_id']}",
                                     params={"api_key": TMDB_API_KEY, "append_to_response": "credits"}) as r:
                        if r.status == 200:
                            det = _tmdb_details(await r.json(), mt)
                            break
            elif OMDB_API_KEY:
                det = await _omdb_details(s, t)
    except Exception:
        logger.warning("details lookup failed for %r", t.get("name"), exc_info=True)
        return {}
    if det is None:
        return {}
    await titles.update_one({"_id": t["_id"]}, {"$set": {"details": det, "details_at": time.time()}})
    return det


async def prune() -> int:
    """Drop catalog entries for files that were deleted from the database. Returns items removed."""
    live = {d["_id"] async for d in files.find({}, {"_id": 1})}
    if not live:  # never wipe the catalog because of an empty / unreachable files collection
        return 0
    gone, tkeys = [], set()
    async for d in items.find({}, {"tkey": 1}):
        if d["_id"] not in live:
            gone.append(d["_id"])
            tkeys.add(d["tkey"])
    if not gone:
        return 0
    for i in range(0, len(gone), 1000):
        await items.delete_many({"_id": {"$in": gone[i:i + 1000]}})
    tk = list(tkeys)
    remaining = set(await items.distinct("tkey", {"tkey": {"$in": tk}}))
    empty = [k for k in tk if k not in remaining]
    if empty:
        await titles.delete_many({"_id": {"$in": empty}})
    if remaining:
        await _refresh_titles(list(remaining))
    logger.info("Web app catalog prune: %s deleted files removed.", len(gone))
    for cb in changed:
        try:
            cb()
        except Exception:
            pass
    return len(gone)


# ── TMDB enrichment ─────────────────────────────────────────────────────────

def _norm(s: str) -> str:
    return " ".join(tokens(s))


META_V = 2  # bump to make every "no poster found" title get another try with a better matcher
_PART = re.compile(r"\b(part|chapter|vol(?:ume)?|season)\s*\d+\b", re.I)


def _variants(name: str) -> list:
    """Names to try, best first: the full name, the part before " - " / ": ", then shorter prefixes.
    Captions often leave an episode or subtitle after the real title ("Nip Tuck Schönheit hat ihren Preis")."""
    words = name.split()
    out = [name]
    for sep in (" - ", ": ", " – "):
        if sep in name:
            out.append(name.split(sep)[0].strip())
    stripped = _PART.sub("", name).strip()
    if stripped and stripped != name:
        out.append(stripped)
    n = len(words)
    for k in sorted({n - 1, n - 2, 4, 3, 2} & set(range(2, n)), reverse=True):
        out.append(" ".join(words[:k]))
    seen, res = set(), []
    for v in out:
        if v and _norm(v) and _norm(v) not in seen:
            seen.add(_norm(v))
            res.append(v)
    return res[:6]


def _pick(results: list, q: str, year, kind: str, strict: bool = False):
    """Best TMDB result for a name. When the caption has a year it must fit:
    a film from another year is a different film; a series can't start after the caption year.
    Without a year only the name counts. strict=True (a shortened name) demands a near-exact name."""
    want = "movie" if kind == "movie" else "tv"
    y = int(year) if year and str(year).isdigit() else None
    best, best_score = None, 0
    for x in results[:10]:
        mt = x.get("media_type")
        if mt not in ("movie", "tv"):
            continue
        cands = [x.get("title"), x.get("name"), x.get("original_title"), x.get("original_name")]
        name_score = max((fuzz.ratio(_norm(q), _norm(c)) for c in cands if c), default=0)
        if strict and name_score < 88:
            continue
        score = name_score - (12 if mt != want else 0)
        if y:
            date = x.get("release_date") or x.get("first_air_date") or ""
            cy = int(date[:4]) if date[:4].isdigit() else None
            if cy is None:
                score -= 10
            elif mt == "movie":
                d = abs(cy - y)
                if d > 1:
                    continue
                score += 10 if d == 0 else -3
            else:
                if cy > y + 1:
                    continue
                if cy == y:
                    score += 10
        if score > best_score:
            best, best_score = x, score
    if not best or best_score < 80 or not (best.get("poster_path") or best.get("backdrop_path")):
        return None
    return best


async def _search(session: aiohttp.ClientSession, q: str, year, kind: str, strict: bool = False):
    # With a year, ask TMDB's movie search for that year first: it is the most precise.
    endpoints = ["movie", "multi"] if (kind == "movie" and year) else ["multi"]
    for ep in endpoints:
        params = {"api_key": TMDB_API_KEY, "query": q, "include_adult": "false"}
        if ep == "movie":
            params["year"] = year
        async with session.get(f"https://api.themoviedb.org/3/search/{ep}", params=params) as r:
            if r.status != 200:
                return "error"
            data = await r.json()
        results = data.get("results", [])
        if ep == "movie":
            for x in results:
                x["media_type"] = "movie"
        m = _pick(results, q, year, kind, strict)
        if m:
            return m
    return None


async def _tmdb_match(session: aiohttp.ClientSession, name: str, year, kind: str):
    if not _norm(name):
        return None
    for q in _variants(name):
        m = await _search(session, q, year, kind, strict=(q != name))
        if m == "error":
            return "error"
        if m:
            return m
    return None


async def _omdb_match(session: aiohttp.ClientSession, name: str, year, kind: str):
    """Fallback when TMDB has nothing: OMDb (IMDb data) can still give a poster."""
    for q in _variants(name)[:2]:
        params = {"apikey": OMDB_API_KEY, "t": q, "plot": "short", "type": "movie" if kind == "movie" else "series"}
        if year and kind == "movie":
            params["y"] = year
        async with session.get("https://www.omdbapi.com/", params=params) as r:
            if r.status != 200:
                continue
            d = await r.json(content_type=None)
        poster = d.get("Poster")
        if d.get("Response") == "True" and poster and poster != "N/A" and fuzz.ratio(_norm(q), _norm(d.get("Title", ""))) >= 80:
            oy = (d.get("Year") or "")[:4]
            if year and str(year).isdigit() and oy.isdigit():
                if (kind == "movie" and abs(int(oy) - int(year)) > 1) or (kind != "movie" and int(oy) > int(year) + 1):
                    continue
            return d
    return None


async def _enrich_one(session, t: dict):
    try:
        m = await _tmdb_match(session, t["name"], t.get("year"), t.get("kind", "movie"))
        om = None
        if m is None:
            om = await _omdb_match(session, t["name"], t.get("year"), t.get("kind", "movie"))
    except Exception:
        logger.warning("Poster lookup failed for %r", t["name"], exc_info=True)
        return False
    if m == "error":
        return False
    if m is None and om is None:
        await titles.update_one({"_id": t["_id"]}, {"$set": {
            "meta_status": "none", "meta_v": META_V, "meta_at": time.time(), "rematch": False,
            "poster": None, "backdrop": None, "overview": None, "rating": None}})
        return True
    if m is None:  # OMDb result: poster is a full URL, no backdrop
        try:
            release_ts = time.mktime(time.strptime(om.get("Released", ""), "%d %b %Y"))
        except Exception:
            release_ts = None
        try:
            rating = round(float(om.get("imdbRating")), 1)
        except Exception:
            rating = None
        upd = {
            "meta_status": "ok", "meta_v": META_V, "meta_at": time.time(), "rematch": False, "tmdb_id": None,
            "poster": om["Poster"], "backdrop": None,
            "overview": (om.get("Plot") if om.get("Plot") != "N/A" else "")[:600], "rating": rating,
            "genres": [g.strip() for g in (om.get("Genre") or "").split(",") if g.strip() and g != "N/A"][:3],
            "release_date": None, "display_name": om.get("Title") or t["name"],
        }
        if release_ts:
            upd["release_ts"] = release_ts
        await titles.update_one({"_id": t["_id"]}, {"$set": upd})
        return True
    date = m.get("release_date") or m.get("first_air_date") or ""
    try:
        release_ts = time.mktime(time.strptime(date, "%Y-%m-%d"))
    except Exception:
        release_ts = None
    is_tv = m.get("media_type") == "tv"
    if is_tv and t.get("year"):
        # A series' TMDB date is its first season; the caption year tracks the newest season/episodes.
        ys = _year_ts(t["year"])
        if ys and (release_ts is None or ys > release_ts):
            release_ts = ys
    genres = [_GENRES[g] for g in (m.get("genre_ids") or []) if g in _GENRES][:3]
    upd = {
        "meta_status": "ok", "meta_v": META_V, "meta_at": time.time(), "rematch": False, "tmdb_id": m.get("id"),
        "tmdb_type": m.get("media_type"),
        "poster": m.get("poster_path") or m.get("backdrop_path"), "backdrop": m.get("backdrop_path"),
        "overview": (m.get("overview") or "")[:600], "rating": round(m.get("vote_average") or 0, 1),
        "genres": genres, "release_date": date or None,
        "display_name": m.get("title") or m.get("name") or t["name"],
    }
    if release_ts:
        upd["release_ts"] = release_ts
    if is_tv and 16 in (m.get("genre_ids") or []) and m.get("original_language") == "ja":
        upd["kind"] = "anime"
        upd["anime_meta"] = True
    await titles.update_one({"_id": t["_id"]}, {"$set": upd})
    return True


async def enrich_once(limit: int = 40, parallel: int = 8) -> int:
    """Look up posters for pending titles, `parallel` at a time (TMDB allows far more)."""
    cur = titles.find({"$or": [{"meta_status": "pending"}, {"rematch": True},
                         {"meta_status": "none", "meta_v": {"$ne": META_V}}]}, {"name": 1, "year": 1, "kind": 1}) \
        .sort("last_indexed_at", DESCENDING).limit(limit)
    todo = [t async for t in cur]
    if not todo:
        return 0
    failed = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        for i in range(0, len(todo), parallel):
            res = await asyncio.gather(*(_enrich_one(session, t) for t in todo[i:i + parallel]))
            failed += res.count(False)
            await asyncio.sleep(0.3 if not failed else 3)
    return len(todo) if failed < len(todo) else 0


async def background_loop(interval: int):
    """Sync new files, then enrich pending titles until the queue is empty."""
    await asyncio.sleep(15)
    cycle = 0
    while True:
        try:
            await sync()
            while await enrich_once():
                pass
            cycle += 1
            if cycle % 15 == 1:  # roughly every 30 minutes (and once right after boot)
                await prune()
        except Exception:
            logger.exception("Web app catalog loop error")
        await asyncio.sleep(interval)
