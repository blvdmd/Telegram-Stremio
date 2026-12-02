import re
from datetime import datetime, timezone
from typing import Optional

MIME_TO_EXTENSION = {
    # Video
    "video/mp4": "mp4",
    "video/x-matroska": "mkv",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "video/x-msvideo": "avi",
    "video/x-flv": "flv",
    "video/x-ms-wmv": "wmv",
    "video/mpeg": "mpg",
    "video/3gpp": "3gp",
    # Audio
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/ogg": "ogg",
    "audio/aac": "aac",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/opus": "opus",
    # Documents and data
    "application/pdf": "pdf",
    "text/plain": "txt",
    "application/json": "json",
    "text/html": "html",
    "text/xml": "xml",
    "application/xml": "xml",
    "text/csv": "csv",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    # Archives
    "application/zip": "zip",
    "application/x-zip-compressed": "zip",
    "application/x-rar-compressed": "rar",
    "application/vnd.rar": "rar",
    "application/x-7z-compressed": "7z",
    "application/gzip": "gz",
    "application/x-tar": "tar",
    "application/x-bzip2": "bz2",
    # Images
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
}

AUDIO_EXTS = {"mp3", "flac", "wav", "aac", "ogg", "m4a", "wma", "opus"}
ARCHIVE_EXTS = {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso"}
DOCUMENT_EXTS = {"txt", "pdf", "doc", "docx", "py", "json", "xml", "csv", "md", "rtf", "html", "js", "css"}
VIDEO_EXTS = {"mkv", "mp4", "avi", "mov", "wmv", "flv", "webm", "m4v", "ts"}

#----- Checked in order on the lower-cased filename, then caption; first match wins
QUALITY_PATTERNS = (
    (r"\b2160p\b", "4K"),
    (r"\b1080p\b|\bfhd\b|\bfull\s*hd\b", "1080p"),
    (r"\b720p\b", "720p"),
    (r"\b480p\b", "480p"),
    (r"\b360p\b", "SD"),
    (r"\b4k\b|\buhd\b", "4K"),
)


def get_media_type(mime_type: Optional[str], extension: str) -> str:
    ext = (extension or "").lower().lstrip(".")
    mime = (mime_type or "").lower()
    if mime.startswith("audio/") or ext in AUDIO_EXTS:
        return "audio"
    if ext.rsplit(".", 1)[-1] in ARCHIVE_EXTS or "part" in ext or ext.isdigit():
        return "archive"
    if ext in DOCUMENT_EXTS:
        return "document"
    if mime.startswith("video/") or ext in VIDEO_EXTS:
        return "video"
    return "other"


def detect_quality(filename: Optional[str], caption: Optional[str], height: Optional[int], width: Optional[int]) -> Optional[str]:
    """Quality label from name/caption patterns, else from height. Callers only call it when width or height is set."""
    for text in (filename, caption):
        if not text:
            continue
        lower = text.lower()
        for pattern, label in QUALITY_PATTERNS:
            if re.search(pattern, lower):
                return label
    if not height:
        return None
    for floor, label in ((2160, "4K"), (1080, "1080p"), (720, "720p"), (480, "480p")):
        if height >= floor:
            return label
    return "SD"


def format_duration(seconds: Optional[int]) -> Optional[str]:
    if seconds is None or seconds <= 0:
        return None
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def extract_best_filename(file_name: str, caption: Optional[str], file_extension: str) -> str:
    """First caption line holding `.{ext}` (cut after the extension), unless it is a URL; else file_name."""
    if not caption or not caption.strip() or not file_extension:
        return file_name
    marker = f".{file_extension.lstrip('.')}".lower()
    if marker not in caption.lower():
        return file_name
    for line in caption.split("\n"):
        line = line.strip()
        idx = line.lower().find(marker)
        if idx == -1:
            continue
        end = idx + len(marker)
        if end < len(line) and line[end].isalnum():
            continue
        candidate = line[:end]
        if "://" in candidate:
            continue
        return candidate
    return file_name


def source_info(message) -> dict:
    """UNS-08 source fields from the message's forward header; all None when not forwarded from a visible chat."""
    origin = getattr(message, "forward_origin", None)
    chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
    if not chat:
        return dict.fromkeys(("source_channel_id", "source_channel_name", "source_channel_username", "source_msg_id", "source_msg_link"))
    channel_id = str(chat.id).replace("-100", "")
    username = getattr(chat, "username", None)
    msg_id = getattr(origin, "message_id", None)
    link = None
    if msg_id:
        link = f"https://t.me/{username}/{msg_id}" if username else f"https://t.me/c/{channel_id}/{msg_id}"
    return {
        "source_channel_id": channel_id,
        "source_channel_name": getattr(chat, "title", None),
        "source_channel_username": username,
        "source_msg_id": msg_id,
        "source_msg_link": link,
    }


def naive_utc(dt: Optional[datetime] = None) -> datetime:
    """Naive-UTC datetime for BSON; naive input is read as local time (Pyrogram's message.date). None gives now."""
    if dt is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    return datetime.fromtimestamp(dt.timestamp(), timezone.utc).replace(tzinfo=None)
