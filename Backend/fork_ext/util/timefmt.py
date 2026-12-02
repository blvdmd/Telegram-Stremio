from datetime import datetime, timezone
from typing import Optional


def to_utc_isoformat(dt: Optional[datetime]) -> Optional[str]:
    """Naive-UTC ISO string with microseconds, e.g. '2026-01-09T07:00:45.000000'.

    Naive input is read as local time (Pyrogram's message.date); never pass a naive-UTC value.
    """
    if dt is None:
        return None
    return datetime.fromtimestamp(dt.timestamp(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
