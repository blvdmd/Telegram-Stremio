from pyrogram import Client, enums, filters
from pyrogram.types import CallbackQuery, Message

from Backend.fork_ext.bot.menu import add_command
from Backend.fork_ext.bot.render import IDLE_TEXT, render
from Backend.fork_ext.bot.watch import MAINTENANCE_KINDS, cancel_keyboard, snapshot, watch
from Backend.fork_ext.ops.service import TERMINAL_STATUSES, maintenance
from Backend.fork_ext.ops.slot import slot
from Backend.helper.custom_filter import CustomFilters
from Backend.helper.scan_manager import dbcheck_manager

add_command("ops", "📡 Show the running operation")


def _kind():
    holder = slot.holder()
    return holder if holder in ("dbcheck", "duplicate_purge") else maintenance.status()["operation_type"]


def _running(kind: str) -> bool:
    s = snapshot(kind)
    return s.get("operation_type") == kind and s.get("status") == "running"


#----- /ops: live view of whatever holds the shared operation slot (web, Tools page or bot)
@Client.on_message(filters.command("ops") & filters.private & CustomFilters.owner, group=13)
async def ops_status(_: Client, message: Message):
    kind = _kind()
    s = snapshot(kind) if kind else {}
    if s.get("status") == "running":
        text = render(s)
        sent = await message.reply_text(text, reply_markup=cancel_keyboard(kind), parse_mode=enums.ParseMode.HTML)
        watch(sent, kind, shown=text)
    elif kind in MAINTENANCE_KINDS and s.get("status") in TERMINAL_STATUSES:
        await message.reply_text(render(s), parse_mode=enums.ParseMode.HTML)
    else:
        await message.reply_text(IDLE_TEXT, parse_mode=enums.ParseMode.HTML)


@Client.on_callback_query(filters.regex(r"^ops_cancel_(scan|tidy|bulk_delete|dbcheck)$") & CustomFilters.owner, group=13)
async def ops_cancel(_: Client, query: CallbackQuery):
    kind = query.data.removeprefix("ops_cancel_")
    # A stale button (its operation ended, another one runs) must not cancel the new one.
    if not _running(kind):
        await query.answer("Nothing to cancel")
        return
    await (dbcheck_manager.cancel() if kind == "dbcheck" else maintenance.cancel())
    await query.answer("Cancelling...")
