from pyrogram import Client, enums, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from Backend.fork_ext.bot.menu import add_command
from Backend.fork_ext.bot.watch import watch
from Backend.fork_ext.ops.service import maintenance
from Backend.fork_ext.ops.slot import BUSY_MESSAGE
from Backend.fork_ext.stage.service import check_access, stage_status
from Backend.helper.custom_filter import CustomFilters
from Backend.logger import LOGGER

add_command("tidy", "🧹 Clean orphaned entries")

MENU_TEXT = (
    "🧹 <b>Tidy Database</b>\n\n"
    "This will check entries and remove those whose\n"
    "Telegram messages no longer exist.\n\n"
    "<b>What would you like to tidy?</b>"
)
BUSY_ALERT = "Another operation is already running. Send /ops to watch it."
CANCELLED_TEXT = "❌ Tidy operation has been cancelled by the user."
ALERT_LIMIT = 200  # Telegram rejects longer callback answers


#----- /tidy: pick a target; the run itself is the shared maintenance tidy
@Client.on_message(filters.command("tidy") & filters.private & CustomFilters.owner, group=11)
async def tidy_menu(client: Client, message: Message):
    await check_access(client)
    buttons = [
        [InlineKeyboardButton("📦 Both", callback_data="tidy_target_both")],
        [InlineKeyboardButton("🎬 Videos Only", callback_data="tidy_target_videos")],
        [InlineKeyboardButton("📁 Unsorted Files Only", callback_data="tidy_target_unsorted")],
    ]
    if stage_status()[0]:
        buttons.append([InlineKeyboardButton("🗂 Stage Channel", callback_data="tidy_target_stage")])
    buttons.append([InlineKeyboardButton("❌ Cancel", callback_data="tidy_menu_cancel")])
    await message.reply_text(MENU_TEXT, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=enums.ParseMode.HTML)


@Client.on_callback_query(filters.regex(r"^tidy_target_(both|videos|unsorted|stage)$") & CustomFilters.owner, group=11)
async def tidy_target(client: Client, query: CallbackQuery):
    try:
        result = await maintenance.start_tidy(client, query.data.removeprefix("tidy_target_"))
    except Exception as e:
        LOGGER.exception(f"[Bot] /tidy start failed: {e}")
        result = {"success": False, "error": str(e)}
    if not result["success"]:
        # The menu stays as it is, so a double tap can't overwrite live progress.
        error = BUSY_ALERT if result["error"] == BUSY_MESSAGE else result["error"]
        await query.answer(error[:ALERT_LIMIT], show_alert=True)
        return
    await query.answer()
    watch(query.message, "tidy")


@Client.on_callback_query(filters.regex(r"^tidy_menu_cancel$") & CustomFilters.owner, group=11)
async def tidy_menu_cancel(_: Client, query: CallbackQuery):
    await query.answer("Cancelled")
    await query.message.edit_text(CANCELLED_TEXT, parse_mode=enums.ParseMode.HTML)
