from typing import Optional

from pyrogram import Client
from pyrogram.types import Message

from Backend.fork_ext.unsorted.repo import get_unsorted_repo
from Backend.fork_ext.unsorted.schema import (
    MIME_TO_EXTENSION, detect_quality, extract_best_filename, format_duration, get_media_type, naive_utc, source_info,
)
from Backend.fork_ext.util.filenames import get_file_extension
from Backend.helper.encrypt import encode_string
from Backend.helper.pyro import get_readable_file_size
from Backend.logger import LOGGER


async def handle_unsorted_file(client: Client, message: Message, error: Optional[str] = None, source_message: Optional[Message] = None) -> Optional[str]:
    """Store the message's file in unsorted: 'added', 'duplicate', or None (no file or failure, logged)."""
    try:
        file = message.document or message.video or message.audio or message.voice or message.video_note or message.animation
        if not file:
            LOGGER.warning(f"[Unsorted] No file in message {message.id}")
            return None

        file_name = getattr(file, "file_name", None) or f"file_{message.id}"
        mime_type = getattr(file, "mime_type", None) or "application/octet-stream"
        size_bytes = getattr(file, "file_size", None) or 0
        width, height = getattr(file, "width", None), getattr(file, "height", None)
        duration = getattr(file, "duration", None)

        extension = get_file_extension(file_name)
        if not extension and mime_type.lower() in MIME_TO_EXTENSION:
            extension = MIME_TO_EXTENSION[mime_type.lower()]
            file_name = f"{file_name}.{extension}"
        file_name = extract_best_filename(file_name, message.caption, extension)

        chat_id = int(str(message.chat.id).replace("-100", ""))
        doc = {
            "file_name": file_name,
            "caption": message.caption,
            "file_extension": extension,
            "mime_type": mime_type,
            "media_type": get_media_type(mime_type, extension),
            "size": get_readable_file_size(size_bytes),
            "size_bytes": size_bytes,
            "duration": duration,
            "duration_formatted": format_duration(duration),
            "width": width,
            "height": height,
            "quality": detect_quality(file_name, message.caption, height, width) if (width or height) else None,
            "telegram_id": await encode_string({"chat_id": chat_id, "msg_id": message.id}),
            "file_unique_id": getattr(file, "file_unique_id", None) or "",
            "chat_id": chat_id,
            "msg_id": message.id,
            **source_info(source_message or message),
            "processing_error": error,
            "created_on": naive_utc(message.date),
            "updated_on": naive_utc(),
        }

        result = await get_unsorted_repo().insert(doc)
        if result == "added":
            LOGGER.info(f"[Unsorted] Saved {file_name} ({doc['media_type']}, {doc['size']})")
        elif result == "duplicate":
            LOGGER.info(f"[Unsorted] Already stored: {chat_id}/{message.id}")
        else:
            LOGGER.error(f"[Unsorted] Could not save {file_name}")
        return result
    except Exception as e:
        LOGGER.exception(f"[Unsorted] Error handling message {getattr(message, 'id', '?')}: {e}")
        return None
