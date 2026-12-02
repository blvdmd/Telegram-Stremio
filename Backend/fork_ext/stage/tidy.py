import asyncio
from typing import Callable, Optional

from pyrogram import raw
from pyrogram.errors import BadRequest
from pyrogram.file_id import FileId

from Backend.fork_ext.scan.ingest import fetch_batch
from Backend.fork_ext.scan.window import WINDOW_BATCH
from Backend.fork_ext.stage.service import config, copied_ids, drop_copy, is_stage_media, upper_bound
from Backend.helper.custom_dl import ByteStreamer
from Backend.helper.task_manager import delete_message
from Backend.logger import LOGGER

PROBE_TIMEOUT = 30
PROBE_BYTES = 4096
BATCH_DELAY = 0.1
DEAD_ERRORS = frozenset({"FILE_ID_INVALID", "LOCATION_INVALID", "MEDIA_EMPTY", "MEDIA_INVALID", "MEDIA_FILE_INVALID"})

_streamers: dict = {}  # client -> ByteStreamer


def _streamer(client) -> ByteStreamer:
    if client not in _streamers:
        _streamers[client] = ByteStreamer(client)
    return _streamers[client]


async def _dead_reason(client, msg) -> Optional[str]:
    """None when the first bytes read; the reason when the file is shown gone. Any other failure raises (DEF-03)."""
    if not is_stage_media(msg):
        return "no media"
    media = msg.document or msg.video or msg.audio or msg.voice or msg.video_note or msg.animation

    # Raw GetFile, not stream_media: pyrofork's get_file swallows every error but FloodWait.
    async def read_first_chunk():
        streamer = _streamer(client)
        file_id = FileId.decode(media.file_id)
        session = await streamer._get_media_session(file_id)
        location = await streamer._get_location(file_id)
        await session.send(raw.functions.upload.GetFile(location=location, offset=0, limit=PROBE_BYTES))

    try:
        await asyncio.wait_for(read_first_chunk(), PROBE_TIMEOUT)
    except BadRequest as e:
        if e.ID in DEAD_ERRORS:
            return e.ID
        raise
    return None


async def _drop(chat: int, msg_id: int) -> Optional[bool]:
    try:
        return await drop_copy(chat, msg_id)
    except Exception as e:
        LOGGER.warning(f"[Stage][Tidy] Could not drop the mapping of stage message {msg_id}: {e}")
        return None


async def _handle(client, chat: int, msg, mapped: set, delete_mode: bool, stats: dict) -> None:
    in_snapshot = msg.id in mapped
    if msg.empty:
        # Mapped and gone: the copy outlived it. With delete-after-copy, a mapped post is expected to be gone.
        if in_snapshot and not delete_mode:
            stats["stage_dead_copied" if await _drop(chat, msg.id) else "errors"] += 1
        return

    # Only posts that once carried a stage file can be dead (FIX-11, FIX-12).
    if msg.service or not (in_snapshot or (msg.forward_origin and is_stage_media(msg))):
        return

    stats["checked"] += 1
    try:
        reason = await _dead_reason(client, msg)
    except Exception as e:
        LOGGER.warning(f"[Stage][Tidy] Kept stage message {msg.id}: could not read its file ({type(e).__name__}: {e})")
        stats["errors"] += 1
        return
    if reason is None:
        return

    try:
        deleted = await delete_message(chat, msg.id)
    except Exception as e:
        LOGGER.warning(f"[Stage][Tidy] Could not delete dead stage message {msg.id}: {e}")
        deleted = False
    if not deleted:
        LOGGER.warning(f"[Stage][Tidy] Dead stage message {msg.id} was not deleted; mapping kept")
        stats["errors"] += 1
        return
    stats["removed"] += 1

    dropped = await _drop(chat, msg.id)
    if dropped is None:
        stats["errors"] += 1
        dropped = in_snapshot
    stats["stage_dead_copied" if dropped else "stage_dead_lost"] += 1
    LOGGER.info(f"[Stage][Tidy] Deleted dead stage message {msg.id} ({'copied' if dropped else 'lost'}, {reason})")


async def run_stage_tidy(client, stats: dict, cancelled: Callable[[], bool]) -> None:
    """Walk the stage channel newest to oldest and delete posts whose file is gone (STG-09). Updates `stats` live."""
    cfg = config()
    chat = int(cfg["channel"])
    delete_mode = cfg["delete_after_copy"]
    mapped = await copied_ids()
    hi = stats["total_items"] = await upper_bound(mapped)

    while hi >= 1 and not cancelled():
        ids = list(range(max(1, hi - WINDOW_BATCH + 1), hi + 1))
        hi = ids[0] - 1
        try:
            msgs = await fetch_batch(client, chat, ids, cancelled)
        except Exception as e:
            LOGGER.warning(f"[Stage][Tidy] Could not fetch stage messages {ids[0]}-{ids[-1]}: {e}")
            stats["errors"] += 1
            continue
        if cancelled():
            return
        if not isinstance(msgs, list):
            msgs = [msgs]
        for msg in sorted((m for m in msgs if m is not None), key=lambda m: m.id, reverse=True):
            if cancelled():
                return
            await _handle(client, chat, msg, mapped, delete_mode, stats)
        stats["scanned"] += len(ids)
        await asyncio.sleep(BATCH_DELAY)
