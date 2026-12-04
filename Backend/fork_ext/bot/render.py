from html import escape
from typing import Any, Dict, List, Optional

from Backend.fork_ext.ops.tidy import TARGET_LABELS

CELLS = 20
IDLE_TEXT = "💤 No operation is running."


def bar(done: int, total: int) -> str:
    filled = max(0, min(CELLS, CELLS * done // total)) if total > 0 else 0
    return f"[{'█' * filled}{'░' * (CELLS - filled)}] {done}/{total}"


def spinner(checked: int) -> str:
    filled = (checked // 10) % CELLS
    return f"[{'█' * filled}{'░' * (CELLS - filled)}] {checked} checked"


def elapsed(seconds) -> str:
    minutes, sec = divmod(int(seconds or 0), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m {sec}s"
    if minutes:
        return f"{minutes}m {sec}s"
    return f"{sec}s"


def _tidy(s: Dict[str, Any]) -> str:
    status, target = s["status"], s["tidy_target"]
    label = escape(s["mode_label"] or TARGET_LABELS.get(target, ""))
    took = elapsed(s["elapsed_seconds"])
    if status == "running":
        progress = bar(s["processed_items"], s["total_items"]) if s["total_items"] else f"⏳ {escape(s['current_step'])}"
        return (f"🧹 <b>Tidying: {label}</b>\n\n{progress}\n"
                f"📊 Checked: {s['checked']} | Removed: {s['removed']}\n⏱ Elapsed: {took}")
    if status == "completed":
        if target == "stage":
            lines = [f"• Stage messages checked: {s['checked']}", f"• Dead messages deleted: {s['removed']}",
                     f"• 🗂 Dead, already copied: {s['stage_dead_copied']}",
                     f"• ⚠️ Dead, never copied (lost): {s['stage_dead_lost']}"]
        else:
            lines = [f"• Total items scanned: {s['total_items']}", f"• Telegram entries checked: {s['checked']}"]
            if target == "videos":
                lines.append(f"• Invalid entries removed: {s['videos_removed']}")
            elif target == "unsorted":
                lines.append(f"• Orphaned files removed: {s['unsorted_removed']}")
            else:
                lines += [f"• Videos removed: {s['videos_removed']}", f"• Unsorted files removed: {s['unsorted_removed']}"]
        lines += [f"• Errors: {s['errors']}", f"• Time taken: {took}"]
        return f"✅ <b>Tidy Complete!</b>\n\n🎯 <b>Target:</b> {label}\n\n📊 <b>Summary:</b>\n" + "\n".join(lines)
    if status == "cancelled":
        return (f"❌ <b>Tidy Cancelled</b>\n\n📊 <b>Progress before cancellation:</b>\n"
                f"• Entries checked: {s['checked']}\n• Entries removed: {s['removed']}\n• Time elapsed: {took}")
    what = "Stage tidy" if target == "stage" else "Tidy"
    return f"❌ <b>{what} failed:</b> {escape(s['error_message'])}\n\nCheck the logs for details."


def _scan_counts(s: Dict[str, Any]) -> List[str]:
    added = s["movies_added"] + s["tv_added"] + s["unsorted_added"]
    lines = [f"📁 <b>New files added:</b> {added}", f"   ├─ 🎬 Movies: {s['movies_added']}",
             f"   ├─ 📺 TV Episodes: {s['tv_added']}", f"   └─ 📁 Unsorted: {s['unsorted_added']}", "",
             f"⏭️ Already processed: {s['already_processed']}",
             f"   ├─ 🎬 Videos: {s['already_processed_videos']}",
             f"   {'├' if s['already_processed_stage'] else '└'}─ 📁 Unsorted: {s['already_processed_unsorted']}"]
    if s["already_processed_stage"]:
        lines.append(f"   └─ 🗂 Already copied to AUTH: {s['already_processed_stage']}")
    lines += [f"🚫 Skipped (no media or file): {s['skipped_no_file']}",
             f"⚠️ Failed (metadata), moved to unsorted: {s['failed_metadata']}"]
    if s["stage_copied"] or s["stage_copy_failed"]:
        lines += [f"🗂 Stage copied to AUTH: {s['stage_copied']}", f"❌ Stage copy failed: {s['stage_copy_failed']}"]
    return lines + [f"⚠️ Errors: {s['errors']}", f"⏱️ Time taken: {elapsed(s['elapsed_seconds'])}"]


def _scan(s: Dict[str, Any], label: Optional[str]) -> str:
    status = s["status"]
    channel = escape(label or s["channel_name"] or "channels")
    mode = escape(s["mode_label"] or "Full scan")
    if status == "running":
        if s["total_items"] > 0:
            progress = bar(s["checked"], s["total_items"])
        elif s["percent"] is not None:
            filled = max(0, min(CELLS, CELLS * s["percent"] // 100))
            progress = f"[{'█' * filled}{'░' * (CELLS - filled)}] {escape(s['position'])}"
        else:
            progress = spinner(s["checked"])
        return (f"🔍 <b>Scanning {channel}...</b>\n\n📅 Mode: {mode}\n📊 {progress}\n"
                f"📁 Found: {s['movies_added'] + s['tv_added']} new files\n"
                f"⏭️ Skipped: {s['already_processed']}\n⏱️ Elapsed: {elapsed(s['elapsed_seconds'])}")
    if status == "error":
        return f"❌ <b>Scan failed:</b> {escape(s['error_message'])}"
    if status == "cancelled":
        head = (f"⚠️ <b>Scan Cancelled</b>\n\n📊 <b>Channel:</b> {channel}\n📅 <b>Mode:</b> {mode}\n"
                f"🎯 <b>Target:</b> Videos + Unsorted Files\n\n<b>Processed before cancel:</b>\n"
                f"📁 Messages checked: {s['checked']}\n")
        return head + "\n".join(_scan_counts(s))
    head = (f"✅ <b>Scan Complete!</b>\n\n📊 <b>Channel:</b> {channel}\n"
            f"📅 <b>Mode:</b> {mode} ({s['checked']} messages found)\n"
            f"🎯 <b>Target:</b> Videos + Unsorted Files\n\n")
    text = head + "\n".join(_scan_counts(s))
    if not s["checked"]:
        text += "\n\n⚠️ No messages found in this range."
    elif not s["movies_added"] + s["tv_added"] + s["unsorted_added"]:
        text += "\n\nℹ️ All files in this range are already in the database."
    return text


def _bulk_delete(s: Dict[str, Any]) -> str:
    status, took = s["status"], elapsed(s["elapsed_seconds"])
    if status == "running":
        return (f"🗑 <b>Deleting files...</b>\n\n{bar(s['processed_items'], s['total_items'])}\n"
                f"🗑 Removed: {s['removed']} | ⚠️ Errors: {s['errors']}\n⏱ Elapsed: {took}")
    head = {"completed": "✅ <b>Delete Complete!</b>", "cancelled": "❌ <b>Delete Cancelled</b>"}.get(
        status, f"❌ <b>Delete failed:</b> {escape(s['error_message'])}")
    return (f"{head}\n\n• Removed: {s['removed']}\n• Errors: {s['errors']}\n"
            f"• Total: {s['total_items']}\n• Time taken: {took}")


def _dbcheck(s: Dict[str, Any]) -> str:
    status, took = s["status"], elapsed(s["elapsed_seconds"])
    if status == "running":
        return (f"🩺 <b>Database check</b>\n\n{spinner(s['checked'])}\n"
                f"✅ Alive: {s['alive']} | 💀 Dead: {s['dead']} | ⚠️ Errors: {s['errors']}\n⏱ Elapsed: {took}")
    head = {"completed": "✅ <b>Database Check Complete!</b>", "cancelled": "❌ <b>Database Check Cancelled</b>"}.get(
        status, f"❌ <b>Database check failed:</b> {escape(s['error'] or '')}")
    text = (f"{head}\n\n• Checked: {s['checked']}\n• Alive: {s['alive']}\n• Dead: {s['dead']}\n"
            f"• Errors: {s['errors']}\n• Time taken: {took}")
    if s["dead_count"]:
        text += f"\n\nReview and purge the {s['dead_count']} dead entries on the web Tools page."
    return text


def _duplicate_purge(s: Dict[str, Any]) -> str:
    status = s["status"]
    if status == "running":
        return (f"🧹 <b>Removing duplicates</b>\n\n{bar(s['purge_done'], s['purge_total'])}\n"
                f"⏱ Elapsed: {s['purge_elapsed']}")
    if status == "completed":
        return f"✅ <b>Duplicates Removed!</b>\n\n• Removed: {s['purged']}\n• Time taken: {s['purge_elapsed']}"
    return f"❌ <b>Duplicate removal failed:</b> {escape(s['error'] or '')}"


RENDERERS = {"tidy": _tidy, "bulk_delete": _bulk_delete, "dbcheck": _dbcheck, "duplicate_purge": _duplicate_purge}


def render(status: Dict[str, Any], label: Optional[str] = None) -> str:
    """HTML text for one snapshot; pure, so the watcher can compare texts to skip no-op edits."""
    kind = status.get("operation_type")
    if status.get("status") in (None, "idle") or not kind:
        return IDLE_TEXT
    if kind == "scan":
        return _scan(status, label)
    return RENDERERS[kind](status)
