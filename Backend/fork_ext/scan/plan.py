from datetime import datetime, timedelta
from typing import Optional, Union

from Backend.fork_ext.scan.ingest import filter_targets
from Backend.fork_ext.scan.window import ScanPlan
from Backend.fork_ext.stage.service import config, scan_targets

PRESETS = {
    "24h": (timedelta(hours=24), "Last 24 hours"),
    "7d": (timedelta(days=7), "Last 7 days"),
    "30d": (timedelta(days=30), "Last 30 days"),
    "90d": (timedelta(days=90), "Last 90 days"),
}
DEFAULT_LIMIT = 100


def _day(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d")
    except ValueError:
        return None


def build_scan_plan(channels, mode, preset, start_date, end_date, limit, now=None) -> Union[ScanPlan, str]:
    """A ScanPlan for the route and the bot, or the ★ error text. Dates are naive local, like Pyrogram's message.date."""
    if not config()["auth"]:
        return "No AUTH_CHANNELs configured"
    targets = []
    if channels:
        targets = filter_targets(channels, scan_targets())
        if not targets:
            return "None of the requested channels are configured for scanning"
    if mode not in ("date", "count"):
        return "Invalid mode. Must be 'date' or 'count'"

    if mode == "count":
        if limit == "all":
            return ScanPlan(targets, "count", limit=None, label="All messages")
        if not (isinstance(limit, int) and not isinstance(limit, bool) and limit > 0):
            limit = DEFAULT_LIMIT
        return ScanPlan(targets, "count", limit=limit, label=f"Last {limit} messages")

    if preset == "custom":
        start, end = _day(start_date), _day(end_date)
        if start is None:
            return "Start date is required for custom date range"
        if end is not None:
            end = end.replace(hour=23, minute=59, second=59)
        label = f"{start:%b %d, %Y} → {f'{end:%b %d, %Y}' if end else 'now'}"
        return ScanPlan(targets, "date", start, end, label=label)
    if preset == "all":
        return ScanPlan(targets, "date", label="All time")
    now = now or datetime.now()
    delta, label = PRESETS.get(preset, PRESETS["7d"])
    return ScanPlan(targets, "date", now - delta, now, label=label)
