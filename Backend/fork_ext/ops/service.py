import asyncio
import time
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from Backend.fork_ext.ops.bulk_delete import bulk_delete_manager
from Backend.fork_ext.ops.slot import BUSY_MESSAGE, slot
from Backend.fork_ext.ops.tidy import tidy_manager
from Backend.fork_ext.scan import NEW_COUNTERS, ScanPlan
from Backend.helper.scan_manager import scan_manager

COUNTER_KEYS = (
    "total_items", "processed_items", "checked", "removed", "videos_removed", "unsorted_removed",
    "movies_added", "tv_added", "unsorted_added", "already_processed", "already_processed_videos",
    "already_processed_unsorted", "already_processed_stage", "skipped_no_file", "failed_metadata", "errors",
    "stage_copied", "stage_copy_failed", "stage_dead_copied", "stage_dead_lost",
)
SHOWN_STATUSES = ("running", "completed", "cancelled", "error")
TERMINAL_STATUSES = ("completed", "cancelled", "error")
SCAN_BUSY = "A scan is already running."


def _ok(message: str) -> Dict[str, Any]:
    return {"success": True, "message": message}


def _fail(error: str) -> Dict[str, Any]:
    return {"success": False, "error": error}


def _progress(kind: str, status: str, started_at: float, finished_at: float, **values) -> Dict[str, Any]:
    """The ★ progress object (MNT-08), keys in the fork's order."""
    elapsed = max(0.0, float((finished_at or time.time()) - started_at)) if started_at else 0.0
    p = {"operation_type": kind, "status": status, "current_step": "", **dict.fromkeys(COUNTER_KEYS, 0),
         "elapsed_seconds": elapsed, "channel_name": "", "mode_label": "", "tidy_target": "", "error_message": "",
         "percent": None, "position": ""}
    p.update(values)
    return p


def _scan_position(st: Dict[str, Any]) -> Tuple[Optional[int], str]:
    """Overall progress by message id: (channels finished + share of the current one) / channels.

    A channel's end is only known once its probe ran, so a big later channel makes the bar move unevenly.
    """
    n = len(st["selected_channels"])
    if not n:
        return None, ""
    done = max(0, min(n, n - len(st["pending"])))
    cur, target = int(st["current_id"] or 0), int(st["current_target_id"] or 0)
    if st["pending"][:1] != [st["current_channel"]]:  # finished channel popped; the next hasn't cleared its position
        cur = target = 0
    if cur and not target:  # no probe: this channel's end is unknown
        return None, ""
    first = int(st["current_window_start"] or 0) or 1
    span = max(1, target - first + 1)
    at = max(0, min(span, cur - first)) if target else 0
    percent = min(99, round(100 * (done + at / span) / n))  # 100% only once the scan has ended
    text = f"{percent}% · channel {min(done + 1, n)} of {n}"
    return percent, text + (f" · message {at:,} of {span:,}" if target else "")


def _scan_running() -> bool:
    return scan_manager.state["status"] == "running"


def _tidy_running() -> bool:
    return tidy_manager.state["status"] == "running"


def _bulk_running() -> bool:
    return bulk_delete_manager.state["status"] == "running"


class MaintenanceService:
    """One entry point over upstream's scan, the fork tidy and the background bulk delete, speaking the ★ shapes; no engine logic."""

    def __init__(self) -> None:
        self._shown: Optional[str] = None

    async def start_scan(self, client, plan: ScanPlan) -> Dict[str, Any]:
        if slot.holder():
            return _fail(BUSY_MESSAGE)
        result = await scan_manager.start(client, [], plan=plan)
        if not result["ok"]:
            return _fail(BUSY_MESSAGE if result["message"] == SCAN_BUSY else result["message"])
        self._shown = "scan"
        return _ok("Scan operation started")

    async def start_tidy(self, client, target) -> Dict[str, Any]:
        if slot.holder():
            return _fail(BUSY_MESSAGE)
        result = await tidy_manager.start(client, target)
        if not result["ok"]:
            return _fail(result["message"])
        self._shown = "tidy"
        return _ok(result["message"])

    async def start_bulk_delete(self, items: List[Tuple[str, int]]) -> Dict[str, Any]:
        result = await bulk_delete_manager.start(items)
        if not result["ok"]:
            return _fail(result["message"])
        self._shown = "bulk_delete"
        return {**_ok(result["message"]), "total": len(items)}

    async def cancel(self) -> Dict[str, Any]:
        # Also pauses a full scan started from the Tools page (user decision).
        if _scan_running():
            await scan_manager.cancel()
        elif _tidy_running():
            await tidy_manager.cancel()
        elif _bulk_running():
            await bulk_delete_manager.cancel()
        else:
            return _fail("No operation is running")
        return _ok("Cancel requested")

    def status(self) -> Dict[str, Any]:
        if _scan_running():
            self._shown = "scan"
        elif _tidy_running():
            self._shown = "tidy"
        elif _bulk_running():
            self._shown = "bulk_delete"
        progress = {"scan": self._scan_progress, "tidy": self._tidy_progress, "bulk_delete": self._bulk_progress} \
            .get(self._shown, lambda: None)()
        return progress or {"operation_type": None, "status": "idle"}

    async def subscribe(self, interval: float = 1.0) -> AsyncIterator[Dict[str, Any]]:
        while True:
            s = self.status()
            if s["status"] == "idle":
                yield {"status": "idle"}
                return
            yield s
            if s["status"] in TERMINAL_STATUSES:
                return
            await asyncio.sleep(interval)

    async def reset(self) -> Dict[str, Any]:
        # DEF-08. Only forgets what is shown: scan cursors, persisted scan state and the slot are untouched.
        if _scan_running() or _tidy_running() or _bulk_running():
            return _fail("Cannot reset while an operation is running")
        self._shown = None
        return _ok("Operation state reset")

    @staticmethod
    def _scan_progress() -> Optional[Dict[str, Any]]:
        st, plan = scan_manager.state, scan_manager._plan
        status = st["status"]
        if status not in SHOWN_STATUSES:
            return None
        c = st["counters"]
        step = {"running": "Scanning channels...", "cancelled": "Cancelled"}.get(status, "Done")
        count_mode = plan is not None and plan.mode == "count"
        total = (plan.limit or 0) if count_mode else 0
        percent, position = (None, "") if count_mode or status != "running" else _scan_position(st)
        return _progress(
            "scan", status, st["started_at"], st["finished_at"],
            current_step=step, total_items=total, processed_items=c["processed"], checked=c["processed"],
            errors=c["errors"], **{k: c.get(k, 0) for k in NEW_COUNTERS if k in COUNTER_KEYS},
            channel_name=st["current_channel_name"] or "", mode_label=plan.label if plan is not None else "",
            tidy_target="both", error_message=st["error"] or "", percent=percent, position=position,
        )

    @staticmethod
    def _tidy_progress() -> Optional[Dict[str, Any]]:
        s = tidy_manager.get_status()
        if s["status"] not in SHOWN_STATUSES:
            return None
        return _progress(
            "tidy", s["status"], s["started_at"], s["finished_at"],
            current_step=s["current_step"], **{k: s[k] for k in COUNTER_KEYS if k in s},
            mode_label=s["mode_label"], tidy_target=s["tidy_target"] or "", error_message=s["error"] or "",
        )

    @staticmethod
    def _bulk_progress() -> Optional[Dict[str, Any]]:
        s = bulk_delete_manager.state
        if s["status"] not in SHOWN_STATUSES:
            return None
        return _progress(
            "bulk_delete", s["status"], s["started_at"], s["finished_at"], current_step=s["current_step"],
            total_items=s["total_items"], processed_items=s["processed_items"], removed=s["removed"],
            errors=s["errors"], error_message=s["error"] or "",
        )


maintenance = MaintenanceService()
