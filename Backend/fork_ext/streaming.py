"""STR: Settings → Multi-Token Clients → Bots per stream (Automatic or a fixed 1-20), and FloodWait steering in fixed mode."""
import asyncio
import re
import time
from typing import Optional

from fastapi import HTTPException
from pyrogram.errors import FloodWait

from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER
from Backend.pyrofork.bot import work_loads

KEY = "stream_bots"
MAX_BOTS = 20
EXTRA_BUDGET = 3.0

#----- {client_index: monotonic time the bot's FloodWait ends}; own-pool indices start at 1000, so they never clash
_bench: dict = {}


def stream_bots() -> int:
    """Saved fixed value, or 0 for Automatic (missing or unusable stored value)."""
    v = SettingsManager.current().to_dict().get(KEY)
    return v if type(v) is int and 0 < v <= MAX_BOTS else 0


def parallel_for(count: int) -> Optional[tuple]:
    """(parallelism, prefetch) for `count` usable clients in fixed mode; None means Automatic."""
    n = stream_bots()
    return (max(1, min(n, count)),) * 2 if n else None


def clean_payload(payload: dict) -> None:
    if KEY in payload and not (type(payload[KEY]) is int and 0 <= payload[KEY] <= MAX_BOTS):
        raise HTTPException(status_code=400, detail=f"Bots per stream must be Automatic or 1-{MAX_BOTS}")


def bench(index: int, seconds: float) -> None:
    _bench[index] = max(_bench.get(index, 0.0), time.monotonic() + seconds)


def benched(index: int) -> bool:
    until = _bench.get(index)
    if until is not None and until <= time.monotonic():
        _bench.pop(index, None)
        return False
    return until is not None


def free_primary(index: int, clients: dict) -> int:
    """`index`, or the least-loaded free bot when `index` is benched and one exists."""
    if not benched(index):
        return index
    free = [i for i in clients if not benched(i)]
    return min(free, key=lambda i: work_loads.get(i, 0)) if free else index


def pick(pool: list, start: int) -> tuple:
    """(entry, wait): the first free entry from `start` on with wait 0, else the soonest-free one and its remaining wait."""
    order = [pool[(start + k) % len(pool)] for k in range(len(pool))]
    for entry in order:
        if not benched(entry[0]):
            return entry, 0.0
    now = time.monotonic()
    entry = min(order, key=lambda e: _bench.get(e[0], now))
    return entry, max(0.0, _bench.get(entry[0], now) - now)


def flood_wait(e: Exception) -> Optional[float]:
    if isinstance(e, FloodWait):
        return float(e.value)
    m = re.search(r'wait of (\d+) second', str(e), re.IGNORECASE)
    return float(m.group(1)) if m else None


def _retrieve(task: asyncio.Future) -> None:
    if not task.cancelled() and task.exception():
        LOGGER.warning("Extra bot setup failed in the background: %s", task.exception())


async def prepare_extra(index: int, streamer, chat_id: int, msg_id: int):
    """(index, streamer, file_id) once the file lookup and media session are ready within EXTRA_BUDGET, else None.

    The setup is shielded, so a slow bot keeps connecting in the background and is warm for the next stream.
    """
    async def _setup():
        file_id = await streamer.get_file_properties(chat_id=chat_id, message_id=msg_id)
        await streamer._get_media_session(file_id)
        return index, streamer, file_id

    task = asyncio.ensure_future(_setup())
    try:
        return await asyncio.wait_for(asyncio.shield(task), EXTRA_BUDGET)
    except asyncio.TimeoutError:
        LOGGER.warning("Extra bot %s not ready within %ss; streaming without it", index, EXTRA_BUDGET)
    except Exception as e:
        LOGGER.warning("Extra bot %s skipped for this stream: %s", index, e)
    finally:
        if not task.done():
            task.add_done_callback(_retrieve)
    return None


async def extras(index: int, clients: dict, count: int, streamer_for, chat_id: int, msg_id: int) -> list:
    """Up to `count` ready extra bots for one stream: not benched, least-loaded first."""
    free = sorted((i for i in clients if i != index and not benched(i)), key=lambda i: work_loads.get(i, 0))
    results = await asyncio.gather(*(prepare_extra(i, streamer_for(i), chat_id, msg_id) for i in free[:count]))
    return [r for r in results if r is not None]
