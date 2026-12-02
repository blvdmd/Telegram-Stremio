from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

from Backend.fork_ext.scan.ingest import fetch_batch

WINDOW_BATCH = 200


@dataclass
class ScanPlan:
    """A date or count scan. Empty or None `channels` means every scan target; `limit` None means no limit."""
    channels: Optional[list] = None
    mode: str = "date"
    start: Optional[datetime] = None
    end: Optional[datetime] = None
    limit: Optional[int] = None
    label: str = ""


def in_range(plan: ScanPlan, msg) -> bool:
    """Count plans take every message. Dates compare by timestamp, so naive-local and aware datetimes mix."""
    if plan.mode != "date":
        return True
    ts = msg.date.timestamp()
    return (plan.start is None or ts >= plan.start.timestamp()) and (plan.end is None or ts <= plan.end.timestamp())


def _present(messages) -> list:
    return [m for m in messages or [] if m is not None and not m.empty]


async def _first_from(client, chat_id: int, mid: int, b: int, cancelled):
    """Lowest non-empty message among ids mid..min(mid+199, b), and the last id fetched."""
    e = min(mid + WINDOW_BATCH - 1, b)
    found = _present(await fetch_batch(client, chat_id, list(range(mid, e + 1)), cancelled))
    return min(found, key=lambda m: m.id, default=None), e


async def _first_on_or_after(client, chat_id: int, top: int, ts: float, cancelled) -> Optional[int]:
    """An id at or below the first message dated >= ts, or None when the search proves there is none
    (empty runs widen the bound instead)."""
    a, b, found = 1, top, None
    while a <= b:
        mid = (a + b) // 2
        m, e = await _first_from(client, chat_id, mid, b, cancelled)
        if cancelled():
            return None
        if m is None:
            if e < b:  # ids above the empty run are unseen: the answer may be there, so widen to mid
                found = mid
            b = mid - 1
        elif m.date.timestamp() >= ts:
            found, b = m.id, mid - 1
        else:
            a = m.id + 1
    return found


async def _last_on_or_before(client, chat_id: int, top: int, ts: float, cancelled) -> Optional[int]:
    """An id at or above the last message dated <= ts, or None when the search proves there is none
    (empty runs widen the bound instead)."""
    a, b, found = 1, top, None
    while a <= b:
        mid = (a + b) // 2
        m, e = await _first_from(client, chat_id, mid, b, cancelled)
        if cancelled():
            return None
        if m is None:
            if e < b:  # ids below the empty run are dropped: the answer may be there, so widen to e
                found, a = e, e + 1
            else:
                b = mid - 1
        elif m.date.timestamp() <= ts:
            found, a = m.id, m.id + 1
        else:
            b = mid - 1
    return found


async def _count_window(client, chat_id: int, top: int, remaining: Optional[int], cancelled):
    if remaining is None:
        return 1, top
    if remaining <= 0:
        return None
    hi = top
    while hi >= 1:
        lo = max(1, hi - WINDOW_BATCH + 1)
        messages = await fetch_batch(client, chat_id, list(range(lo, hi + 1)), cancelled)
        if cancelled():
            return None
        ids = sorted((m.id for m in _present(messages)), reverse=True)
        if len(ids) >= remaining:
            return ids[remaining - 1], top
        remaining -= len(ids)
        hi = lo - 1
    return 1, top


async def plan_window(client, chat_id: int, top: int, plan: ScanPlan, remaining: Optional[int],
                      cancelled: Callable[[], bool]):
    """(lo, hi) id window holding every in-range message (it may be wider), or None when there is none.
    Date search assumes dates don't decrease as ids grow."""
    if plan.mode == "count":
        return await _count_window(client, chat_id, top, remaining, cancelled)
    lo = 1 if plan.start is None else await _first_on_or_after(client, chat_id, top, plan.start.timestamp(), cancelled)
    if lo is None:
        return None
    hi = top if plan.end is None else await _last_on_or_before(client, chat_id, top, plan.end.timestamp(), cancelled)
    if hi is None or lo > hi:
        return None
    return lo, hi
