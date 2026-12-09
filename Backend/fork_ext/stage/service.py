import asyncio
import logging
import os
import re
from typing import Optional

from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError
from pyrogram.errors import FloodWait, RPCError

from Backend.fork_ext.unsorted.schema import naive_utc
from Backend.helper.settings_manager import SettingsManager
from Backend.helper.task_manager import delete_message
from Backend.logger import LOGGER

COPIES = "stage_copies"
LAST_SEEN_ID = "stage_last_seen"
ATTEMPTS = 3
TRUE_VALUES = ("true", "1", "yes")
MAX_GAP = 1000  # upper_bound's reach; a bigger jump (long downtime) is left to a Scan

_in_flight: set = set()
# update workers reach this in delivery order; unlocked, DB round-trips can finish out of order and fake a gap
_seen_lock = asyncio.Lock()
_index_ready = False
_access: dict = {}  # stage chat id -> "" when get_chat worked, else the off reason
_titles: dict = {}  # stage chat id -> title from the last successful get_chat
_logged: set = set()


def _tracking():
    from Backend import db
    return db.dbs["tracking"]


def _truthy(value) -> bool:
    return str(value).strip().lower() in TRUE_VALUES if isinstance(value, str) else bool(value)


def _log_once(key: str, message: str, level: int = logging.WARNING) -> None:
    if key not in _logged:
        _logged.add(key)
        LOGGER.log(level, message)


def _bare(chat_id) -> str:
    return str(chat_id).strip().replace("-100", "")


#----- STG = C: env wins over the stored Settings keys; recomputed on every call
def config() -> dict:
    settings = SettingsManager.current()
    stored = settings.to_dict()
    env_channel = (os.getenv("STAGE_CHANNEL") or "").strip()
    env_delete = (os.getenv("STAGE_DELETE_AFTER_COPY") or "").strip()
    auth = [str(c).strip() for c in settings.auth_channels if str(c).strip()]

    wanted = str(stored.get("stage_target_channel") or "").strip()
    target = wanted if wanted in auth else (auth[0] if auth else "")
    if wanted and wanted not in auth:
        _log_once(f"target:{wanted}", f"[Stage] Target {wanted} is not an AUTH channel; copying into {target or 'nothing'} instead")

    return {
        "channel": env_channel or str(stored.get("stage_channel") or "").strip(),
        "delete_after_copy": env_delete.lower() in TRUE_VALUES if env_delete else _truthy(stored.get("stage_delete_after_copy")),
        "target": target,
        "auth": auth,
    }


def _off_reason(cfg: dict) -> str:
    channel = cfg["channel"]
    if not channel:
        return "no stage channel set"
    if not re.fullmatch(r"-100\d+", channel):
        return f"stage channel {channel!r} is not a -100… channel id"
    if not cfg["auth"]:
        return "no AUTH channels configured"
    settings = SettingsManager.current()
    roles = (
        ("AUTH", cfg["auth"]),
        ("manual", settings.manual_channels),
        ("global search", settings.global_search_channels),
        ("anime", settings.anime_channels),
        ("announcement", [settings.announcement_channel]),
        ("skip", [settings.skip_channel]),
    )
    for role, channels in roles:
        if any(_bare(c) == _bare(channel) for c in channels if str(c).strip()):
            return f"stage channel {channel} is also the {role} channel"
    return _access.get(int(channel), "")


def stage_status() -> tuple:
    """(enabled, reason); an unchecked channel counts as on. Each distinct reason is logged once."""
    cfg = config()
    reason = _off_reason(cfg)
    if not reason:
        _log_once(f"on:{cfg['channel']}>{cfg['target']}", f"[Stage] Stage channel {cfg['channel']} enabled, copying into {cfg['target']}", logging.INFO)
    elif cfg["channel"]:
        _log_once(f"off:{reason}", f"[Stage] Stage is off: {reason}")
    return not reason, reason


def is_stage_chat(chat_id) -> bool:
    enabled, _ = stage_status()
    return enabled and str(chat_id) == config()["channel"]


def scan_targets() -> list:
    """Channels a scan may visit: the stage channel (when enabled) first, then AUTH channels in Settings order."""
    cfg = config()
    return list(dict.fromkeys(([cfg["channel"]] if stage_status()[0] else []) + cfg["auth"]))


#----- get_chat result cached per channel id; runs at web startup and on first use of a new id.
#----- recheck=True tries a cached failure again (never a cached success).
async def check_access(client, recheck: bool = False) -> None:
    channel = config()["channel"]
    if not re.fullmatch(r"-100\d+", channel):
        return
    chat_id = int(channel)
    if chat_id in _access and not (recheck and _access[chat_id]):
        return
    try:
        chat = await client.get_chat(chat_id)
        _access[chat_id] = ""
        if getattr(chat, "title", None):
            _titles[chat_id] = chat.title
    except FloodWait as e:
        LOGGER.warning(f"[Stage] FloodWait {e.value}s checking stage channel {chat_id}; will check again on next use")
    except RPCError as e:
        _access[chat_id] = f"bot cannot access stage channel {chat_id} ({type(e).__name__}: {e})"
    except Exception as e:
        LOGGER.warning(f"[Stage] Could not check stage channel {chat_id} ({type(e).__name__}: {e}); will check again on next use")
    stage_status()


def is_stage_media(msg) -> bool:
    return bool(msg.document or msg.video or msg.audio or msg.voice or msg.video_note or msg.animation)


def _bump(stats: Optional[dict], *keys: str) -> None:
    if stats is not None:
        for key in keys:
            stats[key] = stats.get(key, 0) + 1


async def _copies():
    global _index_ready
    collection = _tracking()[COPIES]
    if not _index_ready:
        try:
            await collection.create_index([("stage_chat_id", ASCENDING), ("stage_msg_id", ASCENDING)], unique=True)
            _index_ready = True
        except Exception as e:
            LOGGER.warning(f"[Stage] Could not create {COPIES} index: {e}")
    return collection


async def record_last_seen(msg_id: int, chat_id: Optional[int] = None) -> Optional[int]:
    """Raises the highest seen stage message id; returns the previous one for chat_id (0 when unknown, None on failure).
    Kept per chat too, so switching the stage channel never reads another channel's ids as a gap."""
    update = {"msg_id": int(msg_id), **({f"msg_id:{chat_id}": int(msg_id)} if chat_id else {})}
    try:
        before = await _tracking()["state"].find_one_and_update({"_id": LAST_SEEN_ID}, {"$max": update}, upsert=True)
        return int((before or {}).get(f"msg_id:{chat_id}", 0)) if chat_id else 0
    except Exception as e:
        LOGGER.warning(f"[Stage] Could not record last seen stage message {msg_id}: {e}")
        return None


async def copied_ids() -> set:
    """Stage message ids of the effective stage channel that already have a copy."""
    channel = config()["channel"]
    if not re.fullmatch(r"-100\d+", channel):
        return set()
    collection = await _copies()
    return {int(doc["stage_msg_id"]) async for doc in collection.find({"stage_chat_id": int(channel)}, {"stage_msg_id": 1})}


async def drop_copy(chat_id: int, msg_id: int) -> bool:
    """Delete the mapping of one stage message; True when one was deleted."""
    collection = await _copies()
    result = await collection.delete_one({"stage_chat_id": int(chat_id), "stage_msg_id": int(msg_id)})
    return result.deleted_count > 0


async def upper_bound(copied: set, buffer: int = 1000) -> int:
    """Highest stage message id worth fetching: bots cannot read channel history."""
    state = await _tracking()["state"].find_one({"_id": LAST_SEEN_ID})
    last_seen = int(state.get("msg_id", 0)) if state else 0
    return max(last_seen, max(copied, default=0)) + buffer


async def _forward(client, target: str, msg):
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return await client.forward_messages(int(target), msg.chat.id, msg.id, drop_author=True)
        except FloodWait as e:
            if attempt == ATTEMPTS:
                break
            LOGGER.warning(f"[Stage] FloodWait {e.value}s copying stage message {msg.id} (attempt {attempt}/{ATTEMPTS})")
            await asyncio.sleep(e.value)
        except Exception as e:
            LOGGER.warning(f"[Stage] Could not copy stage message {msg.id}: {e}")
            return None
    LOGGER.warning(f"[Stage] Gave up copying stage message {msg.id} after {ATTEMPTS} FloodWaits")
    return None


#----- True: recorded; False: another copy already owns the mapping; None: insert kept failing
async def _record(collection, msg, copy) -> Optional[bool]:
    key = {"stage_chat_id": msg.chat.id, "stage_msg_id": msg.id}
    for attempt in range(1, ATTEMPTS + 1):
        try:
            await collection.insert_one({**key, "auth_chat_id": copy.chat.id, "auth_msg_id": copy.id, "copied_on": naive_utc()})
            return True
        except DuplicateKeyError:
            try:
                existing = await collection.find_one(key) or {}
                return (existing.get("auth_chat_id"), existing.get("auth_msg_id")) == (copy.chat.id, copy.id)
            except Exception as e:
                error = e
        except Exception as e:
            error = e
        if attempt < ATTEMPTS:
            await asyncio.sleep(0.5 * 2 ** (attempt - 1))
    LOGGER.error(f"[Stage] Copied stage message {msg.id} to {copy.id} but could not record the mapping: {error}")
    return None


async def copy_to_auth(client, msg, stats: Optional[dict] = None):
    """Copy a stage media post into the target AUTH channel without the forward header.

    Returns the copy, or None when stage is off, the post has no media, it is already copied or
    being copied, or the copy failed. Bumps `stage_copied`, `stage_copy_failed` or `already_processed`
    (with `already_processed_stage`).
    """
    if not is_stage_media(msg):
        return None
    await check_access(client)
    if not is_stage_chat(msg.chat.id):
        return None
    cfg = config()

    key = (msg.chat.id, msg.id)
    if key in _in_flight:
        LOGGER.info(f"[Stage] Stage message {msg.id} is already being copied")
        _bump(stats, "already_processed", "already_processed_stage")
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
            _bump(stats, "already_processed", "already_processed_stage")
            return None

        copy = await _forward(client, cfg["target"], msg)
        if not copy:
            _bump(stats, "stage_copy_failed")
            return None

        recorded = await _record(collection, msg, copy)
        if recorded is False:
            LOGGER.info(f"[Stage] Stage message {msg.id} was mapped by another copy; deleting extra copy {copy.id}")
            await delete_message(copy.chat.id, copy.id)
            _bump(stats, "already_processed", "already_processed_stage")
            return None

        _bump(stats, "stage_copied")
        LOGGER.info(f"[Stage] Copied stage message {msg.id} to {copy.chat.id}/{copy.id}")
        if recorded and cfg["delete_after_copy"]:
            try:
                if not await delete_message(msg.chat.id, msg.id):
                    LOGGER.warning(f"[Stage] Could not delete stage message {msg.id} after copy")
            except Exception as e:
                LOGGER.warning(f"[Stage] Could not delete stage message {msg.id} after copy: {e}")
        return copy
    finally:
        _in_flight.discard(key)


async def _copy_and_ingest(client, msg) -> None:
    if not is_stage_media(msg):
        return
    copy = await copy_to_auth(client, msg)
    if copy:
        # Imported here: importing the receiver module starts its queue task.
        from Backend.pyrofork.plugins.receiver import ingest_message
        await ingest_message(client, copy, source_message=msg)


async def _last_copied(chat_id: int) -> int:
    """Highest copied stage message of chat_id: the gap baseline before its first recorded post (e.g. right after an update)."""
    try:
        doc = await (await _copies()).find_one({"stage_chat_id": int(chat_id)}, sort=[("stage_msg_id", -1)])
        return int(doc["stage_msg_id"]) if doc else 0
    except Exception as e:
        LOGGER.warning(f"[Stage] Could not read the last copied stage message: {e}")
        return 0


async def catch_up(client, chat_id: int, ids: range) -> None:
    """Posts Telegram never delivered: a burst gets one UpdateChannelTooLong, which pyrofork only logs."""
    LOGGER.warning(f"[Stage] Stage messages {ids[0]}-{ids[-1]} never arrived; fetching them")
    found = 0
    for start in range(0, len(ids), 200):  # get_messages takes up to 200 ids
        try:
            batch = await client.get_messages(chat_id, list(ids[start:start + 200]))
        except Exception as e:
            LOGGER.warning(f"[Stage] Could not fetch skipped stage messages ({e}); run a Scan on the stage channel")
            return
        for msg in batch:
            if getattr(msg, "empty", False) or not is_stage_media(msg):
                continue
            found += 1
            try:
                await _copy_and_ingest(client, msg)
            except Exception as e:
                LOGGER.exception(f"[Stage] Error handling skipped stage message {msg.id}: {e}")
    LOGGER.info(f"[Stage] Caught up {found} skipped stage media post(s)")


#----- group -1 handler body; never raises, so later groups (the receiver) still run
async def handle_stage_post(client, msg) -> None:
    try:
        async with _seen_lock:
            before = await record_last_seen(msg.id, msg.chat.id)
            if before == 0:  # never recorded for this chat (None: the write failed, so no catch-up)
                before = await _last_copied(msg.chat.id)
        if before and msg.id - before > MAX_GAP:
            LOGGER.warning(f"[Stage] {msg.id - before - 1} stage messages since {before} never arrived; "
                           "too many to fetch here, run a Scan on the stage channel")
        elif before and msg.id - before > 1:
            await catch_up(client, msg.chat.id, range(before + 1, msg.id))
        await _copy_and_ingest(client, msg)
    except Exception as e:
        LOGGER.exception(f"[Stage] Error handling stage message {getattr(msg, 'id', '?')}: {e}")
