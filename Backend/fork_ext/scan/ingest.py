import asyncio
from typing import Callable, Optional

from pyrogram.errors import FloodWait

from Backend.fork_ext.unsorted.ingest import handle_unsorted_file
from Backend.fork_ext.unsorted.repo import get_unsorted_repo
from Backend.helper.settings_manager import SettingsManager
from Backend.helper.split_files import parse_split_info
from Backend.logger import LOGGER

CONVERSIONS = "forward_conversions"
NEW_COUNTERS = (
    "unsorted_added", "movies_added", "tv_added", "failed_metadata",
    "already_processed", "already_processed_videos", "already_processed_unsorted", "already_processed_stage",
    "skipped_no_file",
    "stage_copied", "stage_copy_failed",
)


def filter_targets(channels, targets: list) -> list:
    """Requested ids that are scan targets (exact match on the stripped string), de-duplicated, in target order."""
    wanted = {str(c).strip() for c in channels}
    return [t for t in targets if t in wanted]


def classify(message) -> str:
    """'video' (upstream's supported media), 'zip' (single non-split .zip), 'other' media, or 'none'."""
    if message.video:
        return "video"
    doc = message.document
    if doc:
        if (doc.mime_type or "").startswith("video/"):
            return "video"
        candidate = message.caption or doc.file_name or ""
        if parse_split_info(candidate):
            return "video"
        name = (doc.file_name or candidate).lower()
        return "zip" if name.endswith(".zip") and not parse_split_info(name) else "other"
    if message.audio or message.voice or message.video_note or message.animation:
        return "other"
    return "none"


def is_auth_chat(chat_id) -> bool:
    return str(chat_id) in SettingsManager.current().auth_channels


async def _lookup(label: str, msg_id: int, check) -> bool:
    try:
        return bool(await check())
    except Exception as e:
        LOGGER.warning(f"[ScanManager] {label} lookup error msg {msg_id}: {e}")
        return False


async def known_kind(scan, channel_int: int, msg_id: int) -> Optional[str]:
    """'video', 'unsorted', 'converted' (a forward_conversions original), or None."""
    if await _lookup("Dup-check", msg_id, lambda: scan._stream_id_exists(channel_int, msg_id)):
        return "video"
    if await _lookup("Unsorted", msg_id, lambda: get_unsorted_repo().exists(channel_int, msg_id)):
        return "unsorted"
    conversions = lambda: scan._db.dbs["tracking"][CONVERSIONS].find_one({"_id": f"-100{channel_int}:{msg_id}"}, {"_id": 1})
    if await _lookup("Conversion", msg_id, conversions):
        return "converted"
    return None


async def skip_known(scan, counters: dict, channel_int: int, msg_id: int) -> bool:
    """Count and return True when the message is already handled, so it is never re-ingested."""
    kind = await known_kind(scan, channel_int, msg_id)
    if kind is None:
        return False
    counters["already_processed"] += 1
    if kind == "video":
        counters["skipped_dup"] += 1
        counters["already_processed_videos"] += 1
    elif kind == "unsorted":
        counters["already_processed_unsorted"] += 1
    return True


async def to_unsorted(client, counters: dict, message, error: Optional[str] = None, source_message=None) -> None:
    result = await handle_unsorted_file(client, message, error=error, source_message=source_message)
    if result == "added":
        counters["unsorted_added"] += 1
    elif result == "duplicate":
        counters["already_processed"] += 1
        counters["already_processed_unsorted"] += 1
    else:
        counters["errors"] += 1


def count_added(counters: dict, media_type) -> None:
    key = {"movie": "movies_added", "tv": "tv_added"}.get(media_type)
    if key:
        counters[key] += 1


async def fetch_batch(client, chat_id: int, ids: list, cancelled: Callable[[], bool]):
    """get_messages, sleeping through every FloodWait and retrying the same ids; [] once cancel is requested."""
    while not cancelled():
        try:
            return await client.get_messages(chat_id, ids)
        except FloodWait as e:
            LOGGER.info(f"[ScanManager] FloodWait {e.value}s — sleeping…")
            await asyncio.sleep(e.value)
    return []
