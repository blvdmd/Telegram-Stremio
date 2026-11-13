from asyncio import create_task, sleep as asleep, Queue, Lock
import Backend
from Backend.helper.task_manager import edit_message
from Backend.logger import LOGGER
from Backend import db
from Backend.config import Telegram
from Backend.helper.pyro import clean_filename, get_readable_file_size, remove_urls, to_utc_isoformat
from Backend.helper.metadata import metadata
from Backend.helper.stage import copy_to_auth, is_stage_channel, record_last_seen
from Backend.pyrofork.plugins.unsorted_receiver import handle_unsorted_file
from pyrogram import filters, Client
from pyrogram.types import Message
from pyrogram.errors import FloodWait
from pyrogram.enums.parse_mode import ParseMode


file_queue = Queue()
db_lock = Lock()

async def process_file():
    while True:
        metadata_info, channel, msg_id, size, title = await file_queue.get()
        async with db_lock:
            updated_id = await db.insert_media(metadata_info, channel=channel, msg_id=msg_id, size=size, name=title)
            if updated_id:
                LOGGER.info(f"{metadata_info['media_type']} updated with ID: {updated_id}")
            else:
                LOGGER.info("Update failed due to validation errors.")
        file_queue.task_done()

for _ in range(1):
    create_task(process_file())


async def ingest_message(client: Client, message: Message, source_message: Message = None):
    """Index an AUTH_CHANNEL message. `source_message` supplies forward info for stage copies."""
    try:
        if message.video or (message.document and message.document.mime_type and message.document.mime_type.startswith("video/")):
            # Video file - attempt metadata lookup
            file = message.video or message.document
            title = message.caption or file.file_name
            msg_id = message.id
            size = get_readable_file_size(file.file_size)
            channel = str(message.chat.id).replace("-100", "")

            metadata_info = await metadata(clean_filename(title), int(channel), msg_id)
            if metadata_info is None:
                # Metadata lookup failed - delegate to unsorted handler
                LOGGER.warning(f"Metadata failed for file: {title} (ID: {msg_id})")
                await handle_unsorted_file(client, message, error="Metadata lookup failed", source_message=source_message)
                return

            # Store additional telegram metadata for custom API endpoints
            metadata_info['file_size_bytes'] = file.file_size
            metadata_info['telegram_date'] = to_utc_isoformat(message.date)

            title = remove_urls(title)
            if not title.endswith(('.mkv', '.mp4')):
                title += '.mkv'

            if Backend.USE_DEFAULT_ID:
                new_caption = (message.caption + "\n\n" + Backend.USE_DEFAULT_ID) if message.caption else Backend.USE_DEFAULT_ID
                create_task(edit_message(
                    chat_id=message.chat.id,
                    msg_id=message.id,
                    new_caption=new_caption
                ))

            await file_queue.put((metadata_info, int(channel), msg_id, size, title))
        else:
            # Non-video file - delegate to unsorted handler
            await handle_unsorted_file(client, message, source_message=source_message)
    except FloodWait as e:
        LOGGER.info(f"Sleeping for {str(e.value)}s")
        await asleep(e.value)
        await message.reply_text(
            text=f"Got Floodwait of {str(e.value)}s",
            disable_web_page_preview=True,
            parse_mode=ParseMode.MARKDOWN
        )


# Expanded filter to catch all file types (video, document, audio, etc.)
@Client.on_message(filters.channel & (
    filters.document | filters.video | filters.audio |
    filters.voice | filters.video_note | filters.animation
))
async def file_receive_handler(client: Client, message: Message):
    if is_stage_channel(message.chat.id):
        copy = await copy_to_auth(client, message)
        if copy:
            await ingest_message(client, copy, source_message=message)
    elif not (message.document or message.video or message.audio):
        # voice, video_note and animation are only picked up from the stage channel
        return
    elif str(message.chat.id) in Telegram.AUTH_CHANNEL:
        # The bot only posts stage copies here, and those are ingested directly
        if message.outgoing:
            return
        await ingest_message(client, message)
    else:
        await message.reply_text("> Channel is not in AUTH_CHANNEL")


@Client.on_message(filters.channel & filters.create(lambda _, __, m: bool(m.chat) and is_stage_channel(m.chat.id)), group=1)
async def stage_last_seen_handler(client: Client, message: Message):
    await record_last_seen(message.id)
