"""
STAGE_CHANNEL support.

Normal forwards land in STAGE_CHANNEL. Each media message is copied (no forward
header) into AUTH_CHANNEL[0], so the file no longer depends on the origin chat.
The copy is what gets indexed; the stage message is only the source.
"""

import asyncio
from datetime import datetime
from typing import Awaitable, Callable, Optional, Set

from pymongo import ASCENDING
from pyrogram.errors import FloodWait

from Backend import db
from Backend.config import Telegram
from Backend.logger import LOGGER


COPIES_COLLECTION = "stage_copies"
CONVERSIONS_COLLECTION = "forward_conversions"
LAST_SEEN_ID = "stage_last_seen"
COPY_ATTEMPTS = 3
PROBE_TIMEOUT = 30
STAGE_BUFFER = 1000
BATCH_SIZE = 200


def validate_stage_channel() -> str:
    """Return the usable stage channel ID, or "" if it is unset or misconfigured."""
    stage = Telegram.STAGE_CHANNEL
    if not stage:
        return ""
    if not Telegram.AUTH_CHANNEL:
        LOGGER.error("[Stage] STAGE_CHANNEL is set but AUTH_CHANNEL is empty. Stage features are disabled.")
        return ""
    if stage in Telegram.AUTH_CHANNEL:
        LOGGER.error(f"[Stage] STAGE_CHANNEL {stage} is also listed in AUTH_CHANNEL. Stage features are disabled.")
        return ""
    LOGGER.info(f"[Stage] Stage channel {stage} enabled, copying into {Telegram.AUTH_CHANNEL[0]}")
    return stage


STAGE_CHANNEL = validate_stage_channel()

_in_flight: Set[tuple] = set()
_index_ready = False


def get_stage_channel() -> str:
    return STAGE_CHANNEL


def is_stage_channel(chat_id) -> bool:
    return bool(STAGE_CHANNEL) and str(chat_id).strip() == STAGE_CHANNEL


def get_scan_targets() -> list:
    """Channels a scan can cover: the stage channel first, then every AUTH_CHANNEL."""
    return ([STAGE_CHANNEL] if STAGE_CHANNEL else []) + list(Telegram.AUTH_CHANNEL)


def get_stage_file(message):
    return (
        message.document or message.video or message.audio or
        message.voice or message.video_note or message.animation
    )


def _is_forwarded(message) -> bool:
    return bool(getattr(message, "forward_origin", None))


def _bump(stats: Optional[dict], key: str):
    if stats is not None:
        stats[key] = stats.get(key, 0) + 1


async def _copies():
    global _index_ready
    collection = db.dbs["tracking"][COPIES_COLLECTION]
    if not _index_ready:
        try:
            await collection.create_index(
                [("stage_chat_id", ASCENDING), ("stage_msg_id", ASCENDING)],
                unique=True
            )
            _index_ready = True
        except Exception as e:
            LOGGER.warning(f"[Stage] Could not create {COPIES_COLLECTION} index: {e}")
    return collection


async def get_copied_stage_ids() -> Set[int]:
    """Stage message IDs that already have a copy in AUTH_CHANNEL."""
    if not STAGE_CHANNEL:
        return set()
    collection = await _copies()
    copied = set()
    async for doc in collection.find({"stage_chat_id": int(STAGE_CHANNEL)}, {"stage_msg_id": 1}):
        copied.add(int(doc["stage_msg_id"]))
    return copied


async def get_converted_originals() -> Set[tuple]:
    """
    (raw chat ID, msg ID) of AUTH_CHANNEL forwards that convert_forwards_to_copies has
    already copied. The database points at their copies, so scans must never index the
    originals again: under REPLACE_MODE that would delete the copy.
    """
    originals = set()
    async for doc in db.dbs["tracking"][CONVERSIONS_COLLECTION].find({}, {"chat_id": 1, "old_msg_id": 1}):
        originals.add((str(doc["chat_id"]).replace("-100", ""), int(doc["old_msg_id"])))
    return originals


async def record_last_seen(msg_id: int):
    try:
        await db.dbs["tracking"]["state"].update_one(
            {"_id": LAST_SEEN_ID},
            {"$max": {"msg_id": int(msg_id)}},
            upsert=True
        )
    except Exception as e:
        LOGGER.warning(f"[Stage] Could not record last seen stage message {msg_id}: {e}")


async def get_stage_upper_bound(copied_ids: Set[int], buffer: int = STAGE_BUFFER) -> int:
    """Highest stage message ID worth fetching. Bots cannot read channel history."""
    state = await db.dbs["tracking"]["state"].find_one({"_id": LAST_SEEN_ID})
    last_seen = int(state.get("msg_id", 0)) if state else 0
    return max(last_seen, max(copied_ids, default=0)) + buffer


async def _forward_as_copy(client, msg):
    auth_chat_id = int(Telegram.AUTH_CHANNEL[0])
    for attempt in range(1, COPY_ATTEMPTS + 1):
        try:
            return await client.forward_messages(auth_chat_id, msg.chat.id, msg.id, drop_author=True)
        except FloodWait as e:
            if attempt == COPY_ATTEMPTS:
                break
            LOGGER.warning(f"[Stage] FloodWait {e.value}s copying stage message {msg.id} (attempt {attempt}/{COPY_ATTEMPTS})")
            await asyncio.sleep(e.value)
        except Exception as e:
            LOGGER.warning(f"[Stage] Could not copy stage message {msg.id}: {e}")
            return None
    LOGGER.warning(f"[Stage] Gave up copying stage message {msg.id} after {COPY_ATTEMPTS} FloodWaits")
    return None


async def copy_to_auth(client, msg, stats: Optional[dict] = None):
    """
    Copy a stage media message into AUTH_CHANNEL[0] and record the mapping.

    Returns the new AUTH_CHANNEL message, or None when the message was already
    copied, is being copied right now, or the copy failed. When `stats` is given,
    `stage_copied`, `stage_copy_failed` or `already_processed` is incremented.
    """
    if not STAGE_CHANNEL or not get_stage_file(msg):
        return None

    key = (msg.chat.id, msg.id)
    if key in _in_flight:
        LOGGER.info(f"[Stage] Stage message {msg.id} is already being copied")
        _bump(stats, "already_processed")
        return None
    _in_flight.add(key)

    try:
        try:
            collection = await _copies()
            existing = await collection.find_one({"stage_chat_id": msg.chat.id, "stage_msg_id": msg.id})
        except Exception as e:
            LOGGER.warning(f"[Stage] Could not check mapping for stage message {msg.id}: {e}")
            _bump(stats, "stage_copy_failed")
            return None
        if existing:
            _bump(stats, "already_processed")
            return None

        copy = await _forward_as_copy(client, msg)
        if not copy:
            _bump(stats, "stage_copy_failed")
            return None
        _bump(stats, "stage_copied")

        try:
            await collection.insert_one({
                "stage_chat_id": msg.chat.id,
                "stage_msg_id": msg.id,
                "auth_chat_id": copy.chat.id,
                "auth_msg_id": copy.id,
                "copied_on": datetime.utcnow(),
            })
        except Exception as e:
            LOGGER.error(f"[Stage] Copied stage message {msg.id} to {copy.id} but could not record the mapping: {e}")
            return copy

        LOGGER.info(f"[Stage] Copied stage message {msg.id} to AUTH_CHANNEL message {copy.id}")

        if Telegram.STAGE_DELETE_AFTER_COPY:
            try:
                await client.delete_messages(msg.chat.id, msg.id)
            except Exception as e:
                LOGGER.warning(f"[Stage] Could not delete stage message {msg.id} after copy: {e}")

        return copy
    finally:
        _in_flight.discard(key)


async def _is_media_accessible(client, msg) -> bool:
    if msg.empty or not get_stage_file(msg):
        return False

    async def read_first_chunk():
        async for _ in client.stream_media(msg, limit=1):
            break

    try:
        await asyncio.wait_for(read_first_chunk(), PROBE_TIMEOUT)
    except (asyncio.TimeoutError, FloodWait):
        return True
    except Exception as e:
        LOGGER.info(f"[Stage][Tidy] Stage message {msg.id} media is inaccessible: {e}")
        return False
    return True


async def run_stage_tidy(
    client,
    on_progress: Optional[Callable[[dict], Awaitable[None]]] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> dict:
    """
    Delete stage messages whose media is inaccessible and drop their mappings.

    `stage_dead_copied` counts dead messages that already had an AUTH copy;
    `stage_dead_lost` counts dead messages that were never copied.
    """
    stats = {
        "total": 0,
        "scanned": 0,
        "checked": 0,
        "removed": 0,
        "stage_dead_copied": 0,
        "stage_dead_lost": 0,
        "errors": 0,
    }
    if not STAGE_CHANNEL:
        return stats

    def cancelled() -> bool:
        return bool(is_cancelled and is_cancelled())

    chat_id = int(STAGE_CHANNEL)
    collection = await _copies()
    copied_ids = await get_copied_stage_ids()
    upper_bound = await get_stage_upper_bound(copied_ids)
    stats["total"] = upper_bound

    current_id = upper_bound
    while current_id >= 1 and not cancelled():
        batch_start = max(1, current_id - BATCH_SIZE + 1)
        msg_ids = list(range(batch_start, current_id + 1))

        try:
            messages = await client.get_messages(chat_id, msg_ids)
            if not isinstance(messages, list):
                messages = [messages] if messages else []
        except FloodWait as e:
            LOGGER.warning(f"[Stage][Tidy] FloodWait: sleeping {e.value}s")
            await asyncio.sleep(e.value)
            continue
        except Exception as e:
            LOGGER.warning(f"[Stage][Tidy] Could not fetch stage messages {batch_start}-{current_id}: {e}")
            stats["errors"] += 1
            current_id = batch_start - 1
            continue

        for msg in sorted([m for m in messages if m], key=lambda m: m.id, reverse=True):
            if cancelled():
                break
            mapped = msg.id in copied_ids
            mapping_filter = {"stage_chat_id": chat_id, "stage_msg_id": msg.id}

            if msg.empty:
                # Unmapped empty IDs never held a file. With STAGE_DELETE_AFTER_COPY,
                # mapped stage messages are expected to be gone.
                if mapped and not Telegram.STAGE_DELETE_AFTER_COPY:
                    try:
                        await collection.delete_one(mapping_filter)
                        stats["stage_dead_copied"] += 1
                    except Exception as e:
                        LOGGER.warning(f"[Stage][Tidy] Could not remove mapping for stage message {msg.id}: {e}")
                        stats["errors"] += 1
                continue

            # Only messages that once carried a file can be dead: mapped or forwarded ones
            if msg.service or not (mapped or _is_forwarded(msg)):
                continue

            stats["checked"] += 1
            if await _is_media_accessible(client, msg):
                continue

            try:
                await client.delete_messages(chat_id, msg.id)
                if mapped:
                    await collection.delete_one(mapping_filter)
            except Exception as e:
                LOGGER.warning(f"[Stage][Tidy] Could not remove dead stage message {msg.id}: {e}")
                stats["errors"] += 1
                continue

            stats["removed"] += 1
            stats["stage_dead_copied" if mapped else "stage_dead_lost"] += 1
            LOGGER.info(f"[Stage][Tidy] Deleted dead stage message {msg.id} ({'copied' if mapped else 'lost'})")

        stats["scanned"] += len(msg_ids)
        if on_progress:
            await on_progress(stats)
        current_id = batch_start - 1
        await asyncio.sleep(0.1)

    return stats
