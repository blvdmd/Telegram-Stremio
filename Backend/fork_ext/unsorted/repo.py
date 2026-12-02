import re
from asyncio import Lock
from math import ceil
from typing import Optional

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError

from Backend.logger import LOGGER

COLLECTION = "unsorted"
INDEXES = (
    ([("created_on", DESCENDING)], {}),
    ([("media_type", ASCENDING)], {}),
    ([("file_name", ASCENDING)], {}),
    ([("media_type", ASCENDING), ("created_on", DESCENDING)], {}),
    ([("chat_id", ASCENDING), ("msg_id", ASCENDING)], {"unique": True}),
)


class UnsortedRepository:
    """`unsorted` collection in every storage DB of upstream's `db`; inserts follow its current_db_index."""

    def __init__(self, db):
        self.db = db
        self._lock = Lock()
        self._indexed: set[str] = set()
        self._backfill_lock = Lock()
        self._backfilled = False

    def _storage_keys(self) -> list[str]:
        return [key for key in self.db.dbs if key.startswith("storage_")]

    @staticmethod
    def _drop_counts() -> None:
        """Upstream's paginator caches filtered counts for 60 s; drop ours after every write so totals stay fresh."""
        from Backend.helper.database import _count_cache
        for key in [k for k in _count_cache if k[1] == COLLECTION]:
            _count_cache.pop(key, None)

    async def _backfill_once(self) -> None:
        """Fork-era docs need chat_id/msg_id before the unique index builds; attempted once per process."""
        async with self._backfill_lock:
            if self._backfilled:
                return
            try:
                from Backend.fork_ext.unsorted.backfill import backfill_message_ids  # imports COLLECTION from here
                await backfill_message_ids(self.db, self._storage_keys())
            except Exception as e:
                LOGGER.exception(f"[Unsorted] Id backfill failed; retried on the next start: {e}")
            finally:
                self._backfilled = True

    async def _ensure(self, db_key: str) -> None:
        await self._backfill_once()
        try:
            coll = self.db.dbs[db_key][COLLECTION]
            for keys, opts in INDEXES:
                await coll.create_index(keys, **opts)
            self._indexed.add(db_key)
        except Exception as e:
            LOGGER.error(f"[Unsorted] Index creation failed on {db_key}: {e}")

    async def ensure_indexes(self) -> None:
        for db_key in self._storage_keys():
            await self._ensure(db_key)

    async def insert(self, doc: dict) -> Optional[str]:
        """'added', 'duplicate' (same chat_id/msg_id in any storage DB), or None on failure."""
        async with self._lock:
            result = await self._insert(doc)
        self._drop_counts()
        return result

    async def exists(self, chat_id: int, msg_id: int) -> bool:
        """True when any storage DB has an entry for (chat_id, msg_id)."""
        key = {"chat_id": chat_id, "msg_id": msg_id}
        for db_key in self._storage_keys():
            if await self.db.dbs[db_key][COLLECTION].find_one(key, {"_id": 1}):
                return True
        return False

    async def _insert(self, doc: dict) -> Optional[str]:
        if await self.exists(doc["chat_id"], doc["msg_id"]):
            return "duplicate"

        index = self.db.current_db_index
        db_key = f"storage_{index}"
        if db_key not in self._indexed:
            await self._ensure(db_key)
        try:
            await self.db.dbs[db_key][COLLECTION].insert_one({**doc, "db_index": index})
            return "added"
        except DuplicateKeyError:
            return "duplicate"
        except Exception as e:
            LOGGER.error(f"[Unsorted] Insert failed in {db_key}: {e}")
            if any(word in str(e).lower() for word in ("storage", "quota")):
                return await self.db._handle_storage_error(self._insert, doc, total_storage_dbs=len(self.db.dbs) - 1)
            return None

    async def remove_by_message(self, chat_id: int, msg_id: int) -> bool:
        """Delete the entry for (chat_id, msg_id) from every storage DB; errors are logged per DB."""
        removed = False
        for db_key in self._storage_keys():
            try:
                result = await self.db.dbs[db_key][COLLECTION].delete_many({"chat_id": chat_id, "msg_id": msg_id})
                removed = removed or result.deleted_count > 0
            except Exception as e:
                LOGGER.error(f"[Unsorted] Purge of {chat_id}/{msg_id} failed in {db_key}: {e}")
        self._drop_counts()
        return removed

    async def remove_failed(self, chat_id: int) -> int:
        """Delete the channel's entries that have a processing_error from every storage DB; errors are logged per DB."""
        removed = 0
        for db_key in self._storage_keys():
            try:
                result = await self.db.dbs[db_key][COLLECTION].delete_many({"chat_id": chat_id, "processing_error": {"$nin": [None, ""]}})
                removed += result.deleted_count
            except Exception as e:
                LOGGER.error(f"[Unsorted] Purge of failed entries for {chat_id} failed in {db_key}: {e}")
        self._drop_counts()
        return removed

    async def get(self, file_id: str, db_index: int) -> Optional[dict]:
        """The stored doc, or None for an invalid id, an unknown DB or no doc."""
        db_key = f"storage_{db_index}"
        if not ObjectId.is_valid(file_id) or db_key not in self.db.dbs:
            return None
        return await self.db.dbs[db_key][COLLECTION].find_one({"_id": ObjectId(file_id)})

    async def list_files(self, page: int, page_size: int, search: str, media_type: str, sort: str, order: str) -> dict:
        """UNS-10 envelope with raw docs; page_size 0 returns every match."""
        flt: dict = {"media_type": media_type} if media_type else {}
        if search:
            rx = {"$regex": re.escape(search), "$options": "i"}  # DEF-16
            flt["$or"] = [{"file_name": rx}, {"caption": rx}]
        direction = ASCENDING if order == "asc" else DESCENDING
        sort_dict = {sort: direction, "_id": direction}  # _id breaks ties so pages don't overlap
        if page_size:
            docs, checked, total = await self.db._paginate_collection(COLLECTION, sort_dict, page, page_size, flt)
            return {"total_count": total, "total_pages": max(1, ceil(total / page_size)), "current_page": page,
                    "databases_checked": checked, "files": docs}
        docs, checked = [], []
        for i in range(self.db.current_db_index, 0, -1):
            docs.extend(await self.db.dbs[f"storage_{i}"][COLLECTION].find(flt).sort(sort_dict).to_list(None))
            checked.append(i)
        return {"total_count": len(docs), "total_pages": 1, "current_page": 1, "databases_checked": checked, "files": docs}

    async def stats(self) -> dict:
        """UNS-11 over storage DBs 1..current_db_index; a failing DB is logged and left out."""
        stats = {"total_files": 0, "total_size_bytes": 0, "by_media_type": {}, "by_database": []}
        pipeline = [{"$group": {"_id": "$media_type", "count": {"$sum": 1}, "size_bytes": {"$sum": "$size_bytes"}}}]
        for i in range(1, self.db.current_db_index + 1):
            try:
                rows = await self.db.dbs[f"storage_{i}"][COLLECTION].aggregate(pipeline).to_list(None)
            except Exception as e:
                LOGGER.error(f"[Unsorted] Stats failed for storage_{i}: {e}")
                continue
            count = 0
            for row in rows:
                entry = stats["by_media_type"].setdefault(row["_id"] or "other", {"count": 0, "size_bytes": 0})
                entry["count"] += row["count"]
                entry["size_bytes"] += row["size_bytes"]
                stats["total_size_bytes"] += row["size_bytes"]
                count += row["count"]
            stats["total_files"] += count
            stats["by_database"].append({"db_index": i, "count": count})
        return stats

    async def delete(self, items: list[tuple[str, int]]) -> list[str]:
        """Per (file_id, db_index): 'deleted', 'missing' or 'kept' (Telegram delete failed, entry stays; UNS-13)."""
        from Backend.helper import task_manager
        docs = [await self.get(file_id, db_index) for file_id, db_index in items]
        keys = [(d.get("chat_id"), d.get("msg_id")) if d else None for d in docs]
        usable = lambda key: key is not None and isinstance(key[0], int) and isinstance(key[1], int)
        by_chat: dict[int, dict[int, None]] = {}
        for key in filter(usable, keys):
            by_chat.setdefault(key[0], {})[key[1]] = None
        failed = set()
        for chat_id, msg_ids in by_chat.items():
            failed.update((chat_id, m) for m in await task_manager.delete_messages_batch(int(f"-100{chat_id}"), list(msg_ids)))
        outcomes = []
        try:
            for (file_id, db_index), doc, key in zip(items, docs, keys):
                if doc is None:
                    outcomes.append("missing")
                    continue
                if key in failed:
                    outcomes.append("kept")
                    continue
                if not usable(key):
                    LOGGER.warning(f"[Unsorted] {file_id} has no usable chat_id/msg_id; removed from the DB only")
                await self.db.dbs[f"storage_{db_index}"][COLLECTION].delete_one({"_id": doc["_id"]})
                outcomes.append("deleted")
        finally:
            self._drop_counts()
        return outcomes


_repo: Optional[UnsortedRepository] = None


def get_unsorted_repo() -> UnsortedRepository:
    global _repo
    if _repo is None:
        from Backend import db
        _repo = UnsortedRepository(db)
    return _repo
