"""Duplicate Check across unsorted files (UNS-19): an unsorted file copies a library file when their byte sizes match
exactly; two unsorted files also need the same name (any case) or the same file_unique_id, so equal-size split volumes stay apart."""
from datetime import datetime

from Backend.fork_ext.unsorted.repo import COLLECTION, get_unsorted_repo

PREFIX = "unsorted:"
_FIELDS = {"file_name": 1, "size": 1, "size_bytes": 1, "quality": 1, "created_on": 1, "file_unique_id": 1}


def _bytes(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def is_unsorted(entry_id) -> bool:
    return str(entry_id).startswith(PREFIX)


def _entry(doc: dict) -> dict:
    return {"id": f"{PREFIX}{doc['db_index']}:{doc['_id']}", "name": doc.get("file_name"),
            "size": doc.get("size"), "source": "unsorted"}


async def load(db) -> dict[int, list[dict]]:
    """Unsorted files by byte size, oldest post first; files without a size are left out."""
    found: dict[int, list[dict]] = {}
    for i in range(1, db.current_db_index + 1):
        storage = db.dbs.get(f"storage_{i}")
        if storage is None:
            continue
        async for doc in storage[COLLECTION].find({"size_bytes": {"$gt": 0}}, _FIELDS):
            size = _bytes(doc.get("size_bytes"))
            if size:
                found.setdefault(size, []).append({**doc, "db_index": i})
    for docs in found.values():
        docs.sort(key=_posted)
    return found


def _posted(doc: dict) -> datetime:
    return doc.get("created_on") or datetime.min


def _copies(docs: list[dict]) -> list[list[dict]]:
    """Split one byte-size bucket into sets of the same file: the same name (any case) or the same file_unique_id."""
    sets: list[tuple[set, list]] = []
    for d in docs:
        keys = {("name", str(d["file_name"]).casefold())} if d.get("file_name") else set()
        if d.get("file_unique_id"):
            keys.add(("uid", d["file_unique_id"]))
        hit = [i for i, (k, _) in enumerate(sets) if k & keys]
        merged = (keys.union(*(sets[i][0] for i in hit)), [x for i in hit for x in sets[i][1]] + [d])
        sets = [s for i, s in enumerate(sets) if i not in hit] + [merged]
    return [sorted(xs, key=_posted) for _, xs in sets]


def claim(found: dict, items: list[dict]) -> list[dict]:
    """Take the unsorted copies of these library files out of `found`, as group entries."""
    return [_entry(d) for it in items for d in found.pop(_bytes(it.get("size_bytes")), [])]


def append_groups(state: dict, found: dict, gid: int) -> int:
    """A group per set of 2+ unsorted copies no library file claimed; the newest post is last, so it is kept."""
    for docs in (s for bucket in found.values() for s in _copies(bucket)):
        if len(docs) < 2:
            continue
        gid += 1
        state["groups"].append({
            "group_id": gid,
            "title": docs[-1].get("file_name") or "Unknown",
            "quality": docs[-1].get("quality"),
            "media_type": "unsorted",
            "entries": [_entry(d) for d in docs],
        })
        state["duplicate_count"] += len(docs) - 1
    found.clear()
    return gid


async def delete(entry_id: str) -> bool:
    """Delete the copy and its Telegram message; a row on a message the library streams loses only the row."""
    db_index, _, file_id = entry_id[len(PREFIX):].partition(":")
    if not db_index.isdigit():
        return False
    repo = get_unsorted_repo()
    doc = await repo.get(file_id, int(db_index))
    if doc is None:
        return False
    chat_id, msg_id = doc.get("chat_id"), doc.get("msg_id")
    from Backend.helper.scan_manager import scan_manager  # scan_manager imports this module
    if isinstance(chat_id, int) and isinstance(msg_id, int) and await scan_manager._stream_id_exists(chat_id, msg_id):
        return await repo.remove_by_message(chat_id, msg_id)
    return await repo.delete([(file_id, int(db_index))]) == ["deleted"]
