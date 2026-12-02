import asyncio
import time
from typing import Any, Dict, List, Optional, Tuple

from Backend.fork_ext.ops.slot import BUSY_MESSAGE, slot
from Backend.fork_ext.unsorted.repo import get_unsorted_repo
from Backend.logger import LOGGER

BATCH_SIZE = 10


class BulkDeleteManager:
    """Opt-in background bulk delete of unsorted files (UNS-14), in the shared slot; in memory only."""

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._cancel = False
        self.state: Dict[str, Any] = self._blank_state(0)

    @staticmethod
    def _blank_state(total: int) -> Dict[str, Any]:
        return {"status": "idle", "current_step": "", "total_items": total, "processed_items": 0, "removed": 0,
                "errors": 0, "started_at": 0.0, "finished_at": 0.0, "error": None}

    async def start(self, items: List[Tuple[str, int]]) -> Dict[str, Any]:
        if not slot.try_acquire("bulk_delete"):
            return {"ok": False, "message": BUSY_MESSAGE}
        try:
            self.state = self._blank_state(len(items))
            self.state.update(status="running", started_at=time.time(), current_step="Deleting files...")
            self._cancel = False
            self._task = asyncio.create_task(self._run(list(items)))
        except BaseException:
            slot.release("bulk_delete")
            raise
        self._task.add_done_callback(lambda _: slot.release("bulk_delete"))
        return {"ok": True, "message": "Bulk delete started"}

    async def cancel(self) -> Dict[str, Any]:
        if self.state["status"] != "running":
            return {"ok": False, "message": "No bulk delete is currently running."}
        self._cancel = True
        return {"ok": True, "message": "Cancel requested"}

    async def _run(self, items: List[Tuple[str, int]]) -> None:
        s = self.state
        try:
            repo = get_unsorted_repo()
            for i in range(0, len(items), BATCH_SIZE):
                if self._cancel:
                    break
                batch = items[i:i + BATCH_SIZE]
                deleted = (await repo.delete(batch)).count("deleted")
                s["removed"] += deleted
                s["errors"] += len(batch) - deleted
                s["processed_items"] += len(batch)
            s["status"] = "cancelled" if self._cancel else "completed"
            LOGGER.info(f"[BulkDelete] {s['status']} — {s['removed']} deleted, {s['errors']} failed of {s['total_items']}")
        except asyncio.CancelledError:
            s["status"] = "cancelled"
            raise
        except Exception as e:
            s["status"] = "error"
            s["error"] = str(e)
            LOGGER.error(f"[BulkDelete] Error: {e}")
        finally:
            s["current_step"] = "Cancelled" if s["status"] == "cancelled" else "Done"
            s["finished_at"] = time.time()


bulk_delete_manager = BulkDeleteManager()
