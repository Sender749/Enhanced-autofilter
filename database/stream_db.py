from datetime import datetime, timezone

from pymongo import ReturnDocument

from database.client import db
from database.premium_db import has_premium_access
from database.settings_db import get_settings
from strings import (
    DW_DISABLED_TXT, DW_FREE_CLOSED_TXT, DW_PREMIUM_CLOSED_TXT, FAST_LIMIT_REACHED_TXT,
)
from utils import IST

bin_col = db["stream_files"]      # file _id -> its copy in BIN_CHANNEL (copied once, reused)
usage_col = db["stream_usage"]    # monthly bandwidth reserved per host
daily_col = db["stream_daily"]    # per-user fast-download links used today


def _today() -> str:
    return datetime.now(timezone.utc).astimezone(IST).strftime("%Y-%m-%d")


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


async def get_bin_entry(file_id: str) -> dict | None:
    return await bin_col.find_one({"_id": file_id})


async def save_bin_entry(file_id: str, bin_msg_id: int, bin_chat: int, size: int, name: str,
                         replace: bool = False) -> dict:
    """First writer wins, so two simultaneous clicks on a new file end up
    sharing one BIN copy. replace=True overwrites a dead entry (copy deleted
    from the channel, or BIN_CHANNEL changed)."""
    fields = {"bin_msg_id": bin_msg_id, "bin_chat": bin_chat, "size": size, "name": name}
    return await bin_col.find_one_and_update(
        {"_id": file_id},
        {"$set": fields} if replace else {"$setOnInsert": fields},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


async def get_usage(host_key: str) -> int:
    doc = await usage_col.find_one({"_id": f"{_month()}:{host_key}"})
    return int(doc["bytes"]) if doc else 0


async def add_usage(host_key: str, nbytes: int):
    await usage_col.update_one(
        {"_id": f"{_month()}:{host_key}"}, {"$inc": {"bytes": int(nbytes)}}, upsert=True
    )


async def get_daily(user_id: int) -> int:
    doc = await daily_col.find_one({"_id": user_id})
    if not doc or doc.get("date") != _today():
        return 0
    return doc.get("count", 0)


async def increment_daily(user_id: int):
    res = await daily_col.update_one({"_id": user_id, "date": _today()}, {"$inc": {"count": 1}})
    if res.matched_count == 0:
        await daily_col.update_one(
            {"_id": user_id}, {"$set": {"date": _today(), "count": 1}}, upsert=True
        )


async def dw_block_reason(user_id: int, check_quota: bool = True) -> str | None:
    """Why this user can't use Download & Watch right now, or None if they can.
    check_quota=False checks only on/off and closed (for an already-counted link)."""
    settings = await get_settings()
    if not settings["dw_enabled"]:
        return DW_DISABLED_TXT
    premium = await has_premium_access(user_id)
    limit = settings["dw_premium_limit" if premium else "dw_free_limit"]
    if limit == 0:
        if premium:
            return DW_PREMIUM_CLOSED_TXT
        # "Only for Premium" makes sense only if Premium can actually use it.
        if settings["premium_enabled"] and settings["dw_premium_limit"] != 0:
            return DW_FREE_CLOSED_TXT
        return DW_DISABLED_TXT
    if check_quota and limit > 0 and await get_daily(user_id) >= limit:
        return FAST_LIMIT_REACHED_TXT.format(limit=limit)
    return None
