import asyncio
import html
import re
from datetime import datetime

from pyrogram import Client, enums, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from Backend.fork_ext.bot.menu import add_command
from Backend.fork_ext.bot.watch import watch
from Backend.fork_ext.ops.service import maintenance
from Backend.fork_ext.ops.slot import BUSY_MESSAGE, slot
from Backend.fork_ext.scan.plan import build_scan_plan
from Backend.fork_ext.stage.service import check_access, config, scan_targets
from Backend.helper.custom_filter import CustomFilters
from Backend.logger import LOGGER
from Backend.pyrofork.plugins.fork_tidy import ALERT_LIMIT, BUSY_ALERT

add_command("scan_files", "🔍 Scan channels for all files")

HTML = enums.ParseMode.HTML
NO_CHANNELS = "❌ No channels configured. Add AUTH channels in Settings."
EXPIRED = "Session expired. Please run /scan_files again."
CANCELLED_TEXT = "❌ Scan cancelled."
CHANNEL_TEXT = "📂 <b>Select Channel to Scan</b>\n\nChoose which channel to scan for missed files:"
MODE_TEXT = "🔍 <b>How do you want to scan?</b>\n\nChoose your preferred scanning method:"
ASK = {
    "start": "Enter the <b>start date</b> (YYYY-MM-DD):\nExample: <code>2025-12-01</code>",
    "end": "Enter the <b>end date</b> (YYYY-MM-DD) or type <code>now</code>:\nExample: <code>2025-12-15</code>",
    "count": "Enter the number of messages to scan (a positive whole number):\nExample: <code>250</code>",
}
STEP_DATA = (r"^scan_(channel_.+|mode_(date|count)|back_(channel|mode)|date_(24h|7d|30d|90d|custom|all)"
             r"|count_(100|500|1000|custom|all)|menu_cancel)$")

# One conversation per user id; message_id is the message whose buttons are current, so older menus are refused.
_sessions: dict = {}


def _keyboard(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(text, callback_data=data) for text, data in row] for row in rows])


CANCEL = ("❌ Cancel", "scan_menu_cancel")
BACK = ("⬅️ Back", "scan_back_mode")
DATE_STEP = ("📅 <b>Select Time Period</b>\n\nScan messages from:", _keyboard(
    [("Last 24 hours", "scan_date_24h"), ("Last 7 days", "scan_date_7d")],
    [("Last 30 days", "scan_date_30d"), ("Last 90 days", "scan_date_90d")],
    [("📅 Custom Range", "scan_date_custom"), ("📜 All Time", "scan_date_all")],
    [BACK, CANCEL]))
COUNT_STEP = ("🔢 <b>How many messages to scan?</b>\n\nSelect the number of recent messages to check:", _keyboard(
    [("100", "scan_count_100"), ("500", "scan_count_500"), ("1000", "scan_count_1000")],
    [("✏️ Custom", "scan_count_custom"), ("📜 All", "scan_count_all")],
    [BACK, CANCEL]))
START_PROMPT = ("📅 <b>Custom Date Range</b>\n\n" + ASK["start"], _keyboard([CANCEL]))
COUNT_PROMPT = ("🔢 <b>Custom Message Count</b>\n\n" + ASK["count"], _keyboard([CANCEL]))


async def _title(client: Client, chat_id: str) -> str:
    try:
        chat = await client.get_chat(int(chat_id))
        title = f"@{chat.username}" if chat.username else chat.title or chat_id
    except Exception as e:
        LOGGER.warning(f"[Bot] Could not resolve channel {chat_id}: {e}")
        title = chat_id
    return f"{title} (Stage)" if chat_id == config()["channel"] else title


def _channel_step(s: dict):
    rows = [[(s["titles"][t], f"scan_channel_{t}")] for t in s["targets"]]
    return CHANNEL_TEXT, _keyboard(*rows, [("🌐 All Channels", "scan_channel_all")], [CANCEL])


def _mode_step(s: dict):
    last = ([("⬅️ Back", "scan_back_channel")] if len(s["targets"]) > 1 else []) + [CANCEL]
    return MODE_TEXT, _keyboard([("📅 By Date Range", "scan_mode_date")], [("🔢 By Message Count", "scan_mode_count")], last)


#----- /scan_files: pick channel, mode and window; the scan itself is the shared maintenance scan
@Client.on_message(filters.command("scan_files") & filters.private & CustomFilters.owner, group=12)
async def scan_files(client: Client, message: Message):
    user = message.from_user.id
    _sessions.pop(user, None)
    if not config()["auth"]:
        await message.reply_text(NO_CHANNELS, parse_mode=HTML)
        return
    if slot.holder():
        await message.reply_text(f"❌ {BUSY_ALERT}", parse_mode=HTML)
        return
    await check_access(client)
    targets = scan_targets()
    titles = dict(zip(targets, await asyncio.gather(*(_title(client, t) for t in targets))))
    s = {"targets": targets, "titles": titles, "channel": targets[0] if len(targets) == 1 else None, "awaiting": None}
    text, markup = _mode_step(s) if len(targets) == 1 else _channel_step(s)
    sent = await message.reply_text(text, reply_markup=markup, parse_mode=HTML)
    s["message_id"] = sent.id
    _sessions[user] = s


@Client.on_callback_query(filters.regex(STEP_DATA) & CustomFilters.owner, group=12)
async def scan_step(client: Client, query: CallbackQuery):
    user = query.from_user.id
    s = _sessions.get(user)
    if not s or s["message_id"] != query.message.id:
        await query.answer(EXPIRED, show_alert=True)
        return
    step, _, value = query.data.removeprefix("scan_").partition("_")
    if step == "menu":
        del _sessions[user]
        await query.answer("Cancelled")
        await query.message.edit_text(CANCELLED_TEXT, parse_mode=HTML)
        return
    if step == "date" and value != "custom":
        await _start(client, user, s, "date", preset=value, query=query)
        return
    if step == "count" and value != "custom":
        await _start(client, user, s, "count", limit="all" if value == "all" else int(value), query=query)
        return
    if step == "channel":
        s["channel"] = None if value == "all" else value
        view = _mode_step(s)
    elif step == "back":
        view = _channel_step(s) if value == "channel" else _mode_step(s)
    elif step == "mode":
        view = DATE_STEP if value == "date" else COUNT_STEP
    else:
        s["awaiting"] = "start" if step == "date" else "count"
        view = START_PROMPT if step == "date" else COUNT_PROMPT
    await query.answer()
    await query.message.edit_text(view[0], reply_markup=view[1], parse_mode=HTML)


def _date_error(text: str):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return "Invalid date format. Use YYYY-MM-DD."
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return "That date doesn't exist."
    return None


async def _prompt(message: Message, s: dict, text: str) -> None:
    sent = await message.reply_text(text, reply_markup=_keyboard([CANCEL]), parse_mode=HTML)
    s["message_id"] = sent.id


#----- custom range and count input; validated here because build_scan_plan treats a bad end as "now"
@Client.on_message(filters.private & filters.text & CustomFilters.owner, group=15)
async def scan_input(client: Client, message: Message):
    user = message.from_user.id
    s = _sessions.get(user)
    if not s or not s["awaiting"] or message.text.startswith("/"):
        return
    text, awaiting = message.text.strip(), s["awaiting"]
    if awaiting == "count":
        try:
            count = int(text)
            error = None if count > 0 else "The count must be greater than 0."
        except ValueError:
            error = "That is not a whole number."
        if not error:
            await _start(client, user, s, "count", limit=count, message=message)
            return
    elif awaiting == "end" and text.lower() == "now":
        await _start(client, user, s, "date", preset="custom", start=s["start"], message=message)
        return
    else:
        error = _date_error(text)
        if not error and awaiting == "end" and text < s["start"]:
            error = "The end date is before the start date."
        if not error and awaiting == "start":
            s.update(awaiting="end", start=text)
            await _prompt(message, s, f"✅ Start date: <b>{datetime.strptime(text, '%Y-%m-%d'):%b %d, %Y}</b>\n\n{ASK['end']}")
            return
        if not error:
            await _start(client, user, s, "date", preset="custom", start=s["start"], end=text, message=message)
            return
    await _prompt(message, s, f"❌ {error}\n\n{ASK[awaiting]}")


async def _start(client: Client, user: int, s: dict, mode: str, preset=None, start=None, end=None, limit=None,
                 query: CallbackQuery = None, message: Message = None) -> None:
    """Start from a button (`query`, alert on failure) or from typed input (`message`, reply on failure)."""
    _sessions.pop(user, None)
    channel = s["channel"]
    label = s["titles"][channel] if channel else f"All channels ({len(scan_targets())})"
    plan = build_scan_plan([channel] if channel else None, mode, preset, start, end, limit)
    if isinstance(plan, str):
        error = plan
    else:
        try:
            result = await maintenance.start_scan(client, plan)
        except Exception as e:
            LOGGER.exception(f"[Bot] /scan_files start failed: {e}")
            result = {"success": False, "error": str(e)}
        error = None if result["success"] else BUSY_ALERT if result["error"] == BUSY_MESSAGE else result["error"]
    if error:
        if query:
            await query.answer(error[:ALERT_LIMIT], show_alert=True)
        else:
            await message.reply_text(f"❌ {html.escape(error)}", parse_mode=HTML)
        return
    if query:
        await query.answer()
        target = query.message
    else:
        target = await message.reply_text("🔄 Starting scan...", parse_mode=HTML)
    watch(target, "scan", label)
