"""WDV: WebDAV options (Settings → WebDAV), real dates, byte-capped names and the unsorted /Files folder."""
import os
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException

from Backend import db
from Backend.fork_ext.unsorted.repo import COLLECTION
from Backend.fork_ext.util.filenames import API_NAME_MAX_BYTES, _compound_suffix, sanitize_filename
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER

NAME_MODES = ("telegram", "plex")
FOLDER_DATE_MODES = ("posted", "updated")
FILES_DIR = "Files"
NFO_KINDS = ("movie_nfo", "show_nfo", "season_nfo", "episode_nfo")


def options() -> dict:
    """Stored WebDAV options; missing keys mean NFOs off, /Files on, Telegram names, folder dates from posts."""
    s = SettingsManager.current().to_dict()
    names, dates = s.get("webdav_names"), s.get("webdav_folder_dates")
    return {"nfo": bool(s.get("webdav_nfo", False)), "files": bool(s.get("webdav_files", True)),
            "names": names if names in NAME_MODES else "telegram",
            "folder_dates": dates if dates in FOLDER_DATE_MODES else "posted"}


def build_key() -> tuple:
    """Options baked into the tree; a change rebuilds it on the next request."""
    opts = options()
    return opts["names"], opts["folder_dates"]


def clean_payload(payload: dict) -> None:
    from Backend.fork_ext.stage.service import _truthy  # lazy: service pulls in task_manager

    for key in ("webdav_nfo", "webdav_files"):
        if key in payload:
            payload[key] = _truthy(payload[key])
    if "webdav_names" in payload and payload["webdav_names"] not in NAME_MODES:
        raise HTTPException(status_code=400, detail=f"Unknown WebDAV file name style: {payload['webdav_names']}")
    if "webdav_folder_dates" in payload and payload["webdav_folder_dates"] not in FOLDER_DATE_MODES:
        raise HTTPException(status_code=400, detail=f"Unknown WebDAV folder date: {payload['webdav_folder_dates']}")


def visible(node, opts: dict) -> bool:
    """Hidden nodes are left out of listings and resolve to 404, so toggling needs no tree rebuild."""
    if node.kind in NFO_KINDS:
        return opts["nfo"]
    return opts["files"] or node.kind != "files_dir"


def to_ts(value) -> Optional[float]:
    """Epoch seconds from a Mongo datetime (naive = UTC) or the port's ISO string; None if unusable."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()
    return None


def stamp(node, entry: dict, doc: dict) -> None:
    """File dates: the entry's updated_on / created_on (Telegram post date), else the title's updated_on."""
    created = to_ts(entry.get("created_on"))
    node.mtime = to_ts(entry.get("updated_on")) or created or to_ts(doc.get("updated_on")) or node.mtime
    node.ctime = created or node.mtime


def stamp_dirs(node, folder_dates: str = "posted") -> None:
    """Folders take the newest mtime and oldest ctime of the files below them, NFOs ignored unless alone.

    With "updated", a title folder keeps the title's updated_on (set when it is built) as its mtime.
    """
    if not node.is_dir or not node.children:
        return
    for child in node.children.values():
        stamp_dirs(child, folder_dates)
    kids = [c for c in node.children.values() if c.kind not in NFO_KINDS] or list(node.children.values())
    if not (node.kind == "title_dir" and folder_dates == "updated"):
        node.mtime = max(c.mtime for c in kids)
    node.ctime = min(c.ctime or c.mtime for c in kids)


def cap(name: str) -> str:
    return sanitize_filename(name) or name


def unique(children: dict, name: str, is_dir: bool = False) -> str:
    """`name`, or `stem [2].ext`, `stem [3].ext`, … (folders: `name [2]`) when a sibling already has it."""
    if is_dir:
        stem, ext = name, ""
    elif compound := _compound_suffix(name):
        stem, ext = name[:-len(compound)], compound
    else:
        stem, ext = os.path.splitext(name)
    n = 2
    while name in children:
        suffix = f" [{n}]{ext}"
        room = API_NAME_MAX_BYTES - len(suffix.encode("utf-8"))
        name = stem.encode("utf-8")[:room].decode("utf-8", errors="ignore") + suffix
        n += 1
    return name


def video_name(mode: str, plex_name: str, telegram_name: Optional[str], ext: str) -> str:
    """Telegram mode: the Telegram file name, plus `ext` when it lacks it (split parts, zips). Both capped."""
    if mode != "telegram" or not telegram_name:
        return cap(plex_name)
    from Backend.helper.webdav_fs import safe_name

    name = safe_name(telegram_name, 10_000)
    return cap(name if name.lower().endswith(ext) else name + ext)


async def add_files_dir(root, storage_keys: list) -> int:
    """/Files: every unsorted file from all storage DBs, flat, streamed by its telegram_id."""
    from Backend.helper.webdav_fs import VNode, safe_name

    files = VNode(path=f"/{FILES_DIR}", name=FILES_DIR, is_dir=True, kind="files_dir")
    root.children[FILES_DIR] = files
    projection = {"file_name": 1, "size_bytes": 1, "mime_type": 1, "telegram_id": 1, "created_on": 1}
    for db_key in storage_keys:
        try:
            async for doc in db.dbs[db_key][COLLECTION].find({}, projection):
                if not doc.get("telegram_id"):
                    continue
                name = unique(files.children, cap(safe_name(doc.get("file_name") or "", 10_000)))
                node = VNode(path=f"/{FILES_DIR}/{name}", name=name, is_dir=False,
                             size=int(doc.get("size_bytes") or 0) or 1,
                             content_type=doc.get("mime_type") or "application/octet-stream",
                             kind="unsorted_file", stream_id=doc["telegram_id"], stream_name=doc.get("file_name"))
                stamp(node, {"created_on": doc.get("created_on")}, {})
                files.children[name] = node
        except Exception as e:
            LOGGER.warning("[WebDAV] unsorted scan failed on %s: %s", db_key, e)
    return len(files.children)
