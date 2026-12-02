import asyncio
from typing import Any, Dict, Optional

from pyrogram import enums
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from Backend.fork_ext.bot.render import render
from Backend.fork_ext.ops.service import TERMINAL_STATUSES, maintenance
from Backend.helper.scan_manager import dbcheck_manager, duplicate_manager
from Backend.logger import LOGGER

MAINTENANCE_KINDS = ("scan", "tidy", "bulk_delete")
CANCELLABLE = (*MAINTENANCE_KINDS, "dbcheck")
INTERVALS = {"scan": 2.0, "dbcheck": 2.0}
DEFAULT_INTERVAL = 3.0
GONE = "ℹ️ Progress is no longer available."

_tasks: set = set()


def snapshot(kind: Optional[str]) -> Dict[str, Any]:
    """Status of one kind of operation; upstream's Tools-page engines are only read."""
    if kind == "dbcheck":
        return {**dbcheck_manager.get_status(), "operation_type": "dbcheck"}
    if kind == "duplicate_purge":
        s = duplicate_manager.get_status()
        return {**s, "status": s["purge_status"], "operation_type": "duplicate_purge"}
    return maintenance.status()


def cancel_keyboard(kind: str) -> Optional[InlineKeyboardMarkup]:
    if kind not in CANCELLABLE:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"ops_cancel_{kind}")]])


async def _edit(message, text: str, markup) -> bool:
    try:
        await message.edit_text(text, parse_mode=enums.ParseMode.HTML, reply_markup=markup)
        return True
    except Exception as e:  # FloodWait and MessageNotModified included: the next poll tries again
        LOGGER.debug(f"[Bot] Progress edit failed: {e}")
        return False


async def _run(message, kind: str, label: Optional[str], last: Optional[str]) -> None:
    interval = INTERVALS.get(kind, DEFAULT_INTERVAL)
    if last is not None:
        await asyncio.sleep(interval)
    while True:
        s = snapshot(kind)
        if s.get("operation_type") != kind or s.get("status") not in ("running", *TERMINAL_STATUSES):
            await _edit(message, f"{last}\n\n{GONE}" if last else GONE, None)
            return
        text = render(s, label)
        if s["status"] in TERMINAL_STATUSES:
            await _edit(message, text, None)
            return
        if text != last and await _edit(message, text, cancel_keyboard(kind)):
            last = text
        await asyncio.sleep(interval)


async def _guarded(message, kind, label, last) -> None:
    try:
        await _run(message, kind, label, last)
    except Exception as e:
        LOGGER.exception(f"[Bot] Progress watcher for {kind} stopped: {e}")


def watch(message, kind: str, label: Optional[str] = None, shown: Optional[str] = None) -> asyncio.Task:
    """Keep `message` showing `kind`'s progress until it ends; `shown` is text the message already has (no first edit)."""
    task = asyncio.create_task(_guarded(message, kind, label, shown))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task
