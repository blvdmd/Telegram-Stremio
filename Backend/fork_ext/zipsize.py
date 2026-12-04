"""ZIP-01: exact size of the video inside a (split) ZIP, read once from part 1's local header when part 1 is indexed."""
import asyncio
from typing import Optional

from Backend.helper.zip_stream import STORED, parse_local_header
from Backend.logger import LOGGER

FIELD = "zip_inner"
_gate = asyncio.Semaphore(2)  # a scan full of ZIPs reads at most two headers at a time
_pending: dict = {}  # (channel, msg_id) -> task; keeps tasks referenced and drops repeats while one runs
TIMEOUT = 60


def schedule(db, metadata_info: dict, channel: int, msg_id: int) -> None:
    """After `insert_media` saved a ZIP's part 1, record its inner size in the background (ingest never waits)."""
    key = (channel, msg_id)
    if (not str(metadata_info.get("group_key") or "").endswith(".zip") or (metadata_info.get("part_number") or 1) != 1
            or key in _pending):
        return
    _pending[key] = asyncio.create_task(record(db, metadata_info.get("media_type"), channel, msg_id))
    _pending[key].add_done_callback(lambda _: _pending.pop(key, None))


async def inner_size(client, channel: int, msg_id: int) -> Optional[int]:
    """Size of the file a STORED ZIP starts with, from the first downloaded chunk; None when the header doesn't say.

    shortcut: archives with a data descriptor (sizes written after the data) or compressed keep the archive size;
    read the central directory at the end of the last part if such archives turn up.
    """
    message = await client.get_messages(int(f"-100{channel}"), msg_id)
    async for chunk in client.stream_media(message, limit=1):
        lh = parse_local_header(bytes(chunk))
        if lh and lh["method"] == STORED and not lh["has_descriptor"] and lh["size"] > 0:
            return lh["size"]
    return None


async def record(db, media_type: str, channel: int, msg_id: int) -> None:
    from Backend.pyrofork.bot import StreamBot
    try:
        async with _gate:
            size = await asyncio.wait_for(inner_size(StreamBot, channel, msg_id), TIMEOUT)
        if size is None:
            LOGGER.info(f"[ZIP] {channel}/{msg_id}: no inner size in the header, the archive size is shown")
            return
        part = {"$elemMatch": {"chat_id": channel, "msg_id": msg_id}}
        if media_type == "movie":
            kind, flt, path = "movie", {"telegram.parts": part}, "telegram.$[q]"
            filters = [{"q.parts": part}]
        else:
            kind, flt, path = "tv", {"seasons.episodes.telegram.parts": part}, "seasons.$[s].episodes.$[e].telegram.$[q]"
            filters = [{"s.episodes.telegram.parts": part}, {"e.telegram.parts": part}, {"q.parts": part}]
        value = {"size": size, "chat_id": channel, "msg_id": msg_id}
        for i in range(db.current_db_index, 0, -1):
            res = await db.dbs[f"storage_{i}"][kind].update_one(flt, {"$set": {f"{path}.{FIELD}": value}}, array_filters=filters)
            if res.matched_count:
                return
        LOGGER.info(f"[ZIP] {channel}/{msg_id}: no library entry has this part any more, inner size not stored")
    except Exception as e:
        LOGGER.warning(f"[ZIP] Inner size for {channel}/{msg_id} not recorded: {type(e).__name__}: {e}")


def exact_size(entry: dict, total: Optional[int]) -> Optional[int]:
    """The recorded inner size while it still belongs to the entry's part 1 and fits in its parts, else None."""
    rec = entry.get(FIELD)
    if not isinstance(rec, dict) or not total:
        return None
    first = next((p for p in entry.get("parts") or [] if isinstance(p, dict) and p.get("part_number") == 1), None)
    if not first or (first.get("chat_id"), first.get("msg_id")) != (rec.get("chat_id"), rec.get("msg_id")):
        return None
    size = rec.get("size")
    return size if isinstance(size, int) and not isinstance(size, bool) and 0 < size <= total else None
