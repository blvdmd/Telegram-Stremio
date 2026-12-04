"""Manual one-time backfill of size_bytes, created_on and updated_on on file entries (FMD-05).

Never runs automatically. Safe to rerun: only entries without created_on are touched.

Usage (from the repo root, with config.env in place):
    uv run python -m Backend.fork_ext.scripts.backfill_telegram_metadata
"""
import asyncio

from pyrogram import Client
from pyrogram.errors import FloodWait

from Backend import db
from Backend.config import Telegram
from Backend.fork_ext.util.timefmt import to_utc_isoformat
from Backend.helper.encrypt import decode_string
from Backend.helper.pyro import is_media
from Backend.logger import LOGGER

CANDIDATES = {
    "movie": {"telegram": {"$elemMatch": {"created_on": None}}},
    "tv": {"seasons.episodes.telegram": {"$elemMatch": {"created_on": None}}},
}
# Filtered positionals, not `$[]`: `$[]` fails the whole update on any episode whose telegram is null.
PREFIX = {"movie": "telegram", "tv": "seasons.$[s].episodes.$[e].telegram"}
FILTERS = {"movie": ("t.id",), "tv": ("s.episodes.telegram.id", "e.telegram.id", "t.id")}
_ENTRY_FIELDS = ("id", "name", "parts", "created_on")
PROJECTION = {
    "movie": {"title": 1, **{f"telegram.{f}": 1 for f in _ENTRY_FIELDS}},
    "tv": {"title": 1, **{f"seasons.episodes.telegram.{f}": 1 for f in _ENTRY_FIELDS}},
}


def missing_entries(doc: dict, media_type: str):
    """File entries in a document whose created_on is missing or null."""
    if media_type == "movie":
        entries = doc.get("telegram") or []
    else:
        entries = [
            t
            for season in doc.get("seasons") or []
            for episode in season.get("episodes") or []
            for t in episode.get("telegram") or []
        ]
    return [e for e in entries if e.get("created_on") is None]


async def message_ref(entry: dict):
    """(chat_id, msg_id) of the message to read: the lowest split part, else the decoded id; None if unreadable."""
    parts = entry.get("parts")
    try:
        if parts:
            ref = min(parts, key=lambda p: p.get("part_number") or 0)
        else:
            ref = await decode_string(entry["id"])
        return int(ref["chat_id"]), int(ref["msg_id"])
    except Exception as e:
        LOGGER.warning(f"[Backfill] Unreadable message ref {entry.get('id')!r} ({entry.get('name')}): {e}")
        return None


def fields_from_message(message, is_split: bool):
    """Fields to set from the Telegram message, or None if it has no file. Split entries get dates only."""
    file = is_media(message) if message and not getattr(message, "empty", False) else None
    if not file:
        return None
    posted_on = to_utc_isoformat(message.date)
    fields = {"created_on": posted_on, "updated_on": posted_on}
    if not is_split:
        fields["size_bytes"] = getattr(file, "file_size", None) or None
    return fields


async def backfill_collection(collection, media_type: str, bot, counts: dict) -> None:
    prefix = PREFIX[media_type]
    async for doc in collection.find(CANDIDATES[media_type], PROJECTION[media_type]):
        for entry in missing_entries(doc, media_type):
            label = f"{doc.get('title')} / {entry.get('name')}"
            ref = await message_ref(entry)
            if ref is None:
                counts["missing"] += 1
                continue
            chat_id, msg_id = ref
            try:
                message = await bot.get_messages(int(f"-100{chat_id}"), msg_id)
                fields = fields_from_message(message, bool(entry.get("parts")))
                if fields is None:
                    LOGGER.warning(f"[Backfill] Message {chat_id}/{msg_id} missing or has no file: {label}")
                    counts["missing"] += 1
                    continue
                await collection.update_one(
                    {"_id": doc["_id"]},
                    {"$set": {f"{prefix}.$[t].{k}": v for k, v in fields.items()}},
                    array_filters=[{k: entry["id"]} for k in FILTERS[media_type]],
                )
                counts["filled"] += 1
            except FloodWait as e:
                LOGGER.warning(f"[Backfill] FloodWait {e.value}s on {chat_id}/{msg_id}, skipped: {label}")
                counts["missing"] += 1
            except Exception as e:
                LOGGER.error(f"[Backfill] Failed {chat_id}/{msg_id} ({label}): {e}")
                counts["missing"] += 1


async def count_remaining(collection, media_type: str) -> int:
    return sum(
        [len(missing_entries(doc, media_type)) async for doc in collection.find(CANDIDATES[media_type], PROJECTION[media_type])]
    )


async def main() -> dict:
    counts = {"filled": 0, "missing": 0, "remaining": 0}
    await db.connect()
    try:
        storages = [key for key in db.dbs if key.startswith("storage_")]
        bot = Client(
            "backfill_telegram_metadata",
            api_id=Telegram.API_ID,
            api_hash=Telegram.API_HASH,
            bot_token=Telegram.BOT_TOKEN,
            in_memory=True,
            no_updates=True,
            sleep_threshold=120,
        )
        async with bot:
            for key in storages:
                for media_type in ("movie", "tv"):
                    LOGGER.info(f"[Backfill] {key}/{media_type}")
                    await backfill_collection(db.dbs[key][media_type], media_type, bot, counts)
        for key in storages:
            for media_type in ("movie", "tv"):
                counts["remaining"] += await count_remaining(db.dbs[key][media_type], media_type)
    finally:
        await db.disconnect()
    LOGGER.info(f"[Backfill] Done: filled={counts['filled']} missing={counts['missing']} remaining={counts['remaining']}")
    return counts


if __name__ == "__main__":
    asyncio.run(main())
