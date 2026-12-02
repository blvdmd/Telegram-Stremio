import asyncio
import time
from typing import Any, Dict, Optional

from Backend.fork_ext.ops.slot import BUSY_MESSAGE, slot
from Backend.fork_ext.scan.ingest import fetch_batch
from Backend.fork_ext.stage.service import check_access, config, stage_status
from Backend.fork_ext.stage.tidy import run_stage_tidy
from Backend.fork_ext.unsorted.repo import COLLECTION, get_unsorted_repo
from Backend.helper.pyro import is_media
from Backend.helper.scan_manager import DBCHECK_BATCH_DELAY, DBCHECK_PAGE_SIZE, DbCheckManager
from Backend.logger import LOGGER

TARGET_LABELS = {
    "both": "Videos + Unsorted Files",
    "videos": "Videos Only",
    "unsorted": "Unsorted Files Only",
    "stage": "Stage Channel (dead messages)",
}
INVALID_TARGET = "Invalid target. Must be 'both', 'videos', 'unsorted', or 'stage'"
VIDEO_TARGETS = ("both", "videos")
UNSORTED_TARGETS = ("both", "unsorted")


def _video_ids(doc: dict, tv: bool) -> int:
    if not tv:
        return sum(1 for q in doc.get("telegram", []) if q.get("id"))
    return sum(1 for season in doc.get("seasons", []) for episode in season.get("episodes", [])
               for q in episode.get("telegram", []) if q.get("id"))


class TidyManager:
    """One-step tidy (MNT-09..12): upstream's DB check plus purge of confirmed-dead videos, then unsorted; or the stage channel (STG-09)."""

    def __init__(self) -> None:
        self._db = None
        self._task: Optional[asyncio.Task] = None
        self._cancel = False
        self._checker: Optional[DbCheckManager] = None
        self.state: Dict[str, Any] = self._blank_state(None)

    @staticmethod
    def _blank_state(target: Optional[str]) -> Dict[str, Any]:
        return {
            "status": "idle",
            "tidy_target": target,
            "mode_label": TARGET_LABELS.get(target, ""),
            "current_step": "",
            "total_items": 0,
            "checked": 0,
            "removed": 0,
            "videos_removed": 0,
            "unsorted_removed": 0,
            "scanned": 0,
            "stage_dead_copied": 0,
            "stage_dead_lost": 0,
            "errors": 0,
            "started_at": 0.0,
            "finished_at": 0.0,
            "error": None,
        }

    def _get_db(self):
        if self._db is None:
            from Backend import db
            return db
        return self._db

    def get_status(self) -> Dict[str, Any]:
        s = dict(self.state)
        if self._checker is not None:
            s["checked"] += self._checker.state["checked"]
            s["errors"] += self._checker.state["errors"]
        s["processed_items"] = s["scanned"] if s["tidy_target"] == "stage" else s["checked"]
        s["is_running"] = s["status"] == "running"
        return s

    async def start(self, client, target) -> Dict[str, Any]:
        if not isinstance(target, str) or target not in TARGET_LABELS:
            return {"ok": False, "message": INVALID_TARGET}
        if target == "stage":
            await check_access(client)
            enabled, reason = stage_status()
            if not enabled:
                message = f"Stage channel is off: {reason}" if config()["channel"] else "STAGE_CHANNEL is not configured"
                return {"ok": False, "message": message}
        if not slot.try_acquire("tidy"):
            return {"ok": False, "message": BUSY_MESSAGE}
        try:
            self.state = self._blank_state(target)
            self.state.update(status="running", started_at=time.time(), current_step="Counting items...")
            self._cancel = False
            self._checker = None
            self._task = asyncio.create_task(self._run(client))
        except BaseException:
            slot.release("tidy")
            raise
        self._task.add_done_callback(lambda _: slot.release("tidy"))
        return {"ok": True, "message": f"Tidy operation started (target: {target})"}

    async def cancel(self) -> Dict[str, Any]:
        if self.state["status"] != "running":
            return {"ok": False, "message": "No tidy is currently running."}
        self._cancel = True
        if self._checker is not None:
            await self._checker.cancel()
        return {"ok": True, "message": "Cancel requested"}

    async def _run(self, client) -> None:
        s = self.state
        target = s["tidy_target"]
        try:
            if target == "stage":
                s["current_step"] = "Checking stage messages..."
                await run_stage_tidy(client, s, lambda: self._cancel)
            else:
                db, repo = self._get_db(), get_unsorted_repo()
                s["total_items"] = await self._count(db, repo, target)
                s["current_step"] = "Processing..."
                if target in VIDEO_TARGETS and not self._cancel:
                    await self._videos(client, db)
                if target in UNSORTED_TARGETS and not self._cancel and s["status"] == "running":
                    await self._unsorted(client, repo)
            if s["status"] == "running":
                s["status"] = "cancelled" if self._cancel else "completed"
            LOGGER.info(f"[Tidy] {s['status']} — checked {s['checked']}, removed {s['removed']}, errors {s['errors']}")
        except asyncio.CancelledError:
            s["status"] = "cancelled"
            raise
        except Exception as e:
            s["status"] = "error"
            s["error"] = str(e)
            LOGGER.error(f"[Tidy] Error: {e}")
        finally:
            s["current_step"] = "Cancelled" if s["status"] == "cancelled" else "Done"
            s["finished_at"] = time.time()

    async def _count(self, db, repo, target: str) -> int:
        total = 0
        if target in VIDEO_TARGETS:
            for i in range(1, db.current_db_index + 1):
                storage = db.dbs.get(f"storage_{i}")
                if storage is None:
                    continue
                async for movie in storage["movie"].find({}, {"telegram.id": 1}):
                    total += _video_ids(movie, tv=False)
                async for show in storage["tv"].find({}, {"seasons.episodes.telegram.id": 1}):
                    total += _video_ids(show, tv=True)
        if target in UNSORTED_TARGETS:
            for key in repo._storage_keys():
                total += await repo.db.dbs[key][COLLECTION].count_documents({})
        return total

    async def _videos(self, client, db) -> None:
        s = self.state
        checker = DbCheckManager()
        checker.bind_db(db)
        checker.state = checker._blank_state()
        checker.state["status"] = "running"
        checker.state["started_at"] = time.time()
        checker._cancel = False
        self._checker = checker
        try:
            await checker._run(client)
            # Only dead_entries are purged, so errored checks are kept (DEF-03).
            purged = (await checker.purge())["purged"]
            s["videos_removed"] += purged
            s["removed"] += purged
        finally:
            s["checked"] += checker.state["checked"]
            s["errors"] += checker.state["errors"]
            self._checker = None
        if checker.state["status"] == "error":
            s["status"] = "error"
            s["error"] = checker.state["error"]

    async def _unsorted(self, client, repo) -> None:
        s = self.state
        for key in repo._storage_keys():
            coll = repo.db.dbs[key][COLLECTION]
            last_id = None
            while not self._cancel:
                query = {"_id": {"$gt": last_id}} if last_id is not None else {}
                docs = await coll.find(query, {"chat_id": 1, "msg_id": 1, "telegram_id": 1}).sort("_id", 1) \
                    .limit(DBCHECK_PAGE_SIZE).to_list(length=DBCHECK_PAGE_SIZE)
                if not docs:
                    break
                last_id = docs[-1]["_id"]
                groups: Dict[int, list] = {}
                legacy = 0
                for doc in docs:
                    if doc.get("chat_id") is None or doc.get("msg_id") is None:
                        legacy += 1
                        continue
                    groups.setdefault(doc["chat_id"], []).append(doc["msg_id"])
                if legacy:
                    LOGGER.warning(f"[Tidy] {legacy} unsorted entries lack chat_id/msg_id (written before the port); kept")
                    s["checked"] += legacy
                    s["errors"] += legacy
                for chat_id, ids in groups.items():
                    try:
                        msgs = await fetch_batch(client, int(f"-100{chat_id}"), ids, lambda: self._cancel)
                    except Exception as e:
                        LOGGER.warning(f"[Tidy] Unsorted fetch failed for {chat_id} ({len(ids)} ids): {e}")
                        s["checked"] += len(ids)
                        s["errors"] += len(ids)
                    else:
                        if self._cancel:
                            return
                        await self._classify(repo, chat_id, ids, msgs)
                    await asyncio.sleep(DBCHECK_BATCH_DELAY)

    async def _classify(self, repo, chat_id: int, ids: list, msgs) -> None:
        s = self.state
        if not isinstance(msgs, list):
            msgs = [msgs]
        by_id = {m.id: m for m in msgs if m is not None}
        for msg_id in ids:
            s["checked"] += 1
            msg = by_id.get(msg_id)
            if msg is None:
                s["errors"] += 1
            elif msg.empty or not is_media(msg):
                if await repo.remove_by_message(chat_id, msg_id):
                    s["unsorted_removed"] += 1
                    s["removed"] += 1
                else:
                    s["errors"] += 1


tidy_manager = TidyManager()
