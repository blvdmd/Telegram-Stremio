"""TVC: Settings → Library display → Episode completeness (off by default): season marks on the TV edit page only."""
from time import monotonic
from typing import Optional

from fastapi import HTTPException

from Backend.helper.bounded import BoundedDict
from Backend.helper.metadata.common import API_SEMAPHORE
from Backend.helper.metadata.providers.tmdb import get_tmdb_client
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER

KEY = "episode_completeness"
LAYOUT_KEY = "completeness_layout"
LAYOUTS = ("rows", "note", "both")
ENDED = ("Ended", "Canceled")
TTL = 6 * 3600
FAIL_TTL = 600

#----- {tmdb_id: (monotonic expiry, summary or None)}; own cache because upstream's TMDB details cache never expires
_cache = BoundedDict(500)


def enabled() -> bool:
    return SettingsManager.current().to_dict().get(KEY) is True


def layout() -> str:
    v = SettingsManager.current().to_dict().get(LAYOUT_KEY)
    return v if v in LAYOUTS else "rows"


def clean_payload(payload: dict) -> None:
    if KEY in payload and type(payload[KEY]) is not bool:
        raise HTTPException(status_code=400, detail="Episode completeness must be on or off")
    if LAYOUT_KEY in payload and payload[LAYOUT_KEY] not in LAYOUTS:
        raise HTTPException(status_code=400, detail=f"Unknown completeness layout: {payload[LAYOUT_KEY]}")


async def tmdb_summary(tmdb_id: int) -> Optional[dict]:
    """{"ended", "seasons": {number: episode_count}, "last": (season, episode) or None}; None when TMDB has nothing usable."""
    hit = _cache.get(tmdb_id)
    if hit and hit[0] > monotonic():
        return hit[1]
    summary = None
    try:
        async with API_SEMAPHORE:
            tv = await get_tmdb_client().tv(tmdb_id).details()
        seasons = {s.season_number: s.episode_count or 0 for s in (tv.seasons or []) if s.season_number}
        last = tv.last_episode_to_air
        if seasons:
            summary = {"ended": tv.status in ENDED, "seasons": seasons,
                       "last": (last.season_number or 0, last.episode_number or 0) if last else None}
    except Exception as e:
        LOGGER.warning("Episode completeness: TMDB tv %s lookup failed: %s", tmdb_id, e)
    _cache[tmdb_id] = (monotonic() + (TTL if summary else FAIL_TTL), summary)
    return summary


def missing_parts(episode: dict) -> Optional[list]:
    """[] when some file of the episode is whole, else the part numbers missing from its best split file.

    shortcut: file names carry no part total, so a missing last part goes unnoticed; only gaps are flagged.
    """
    best = None
    for q in episode.get("telegram") or []:
        try:
            nums = {int(p.get("part_number") or 1) for p in q.get("parts") or []}
        except (TypeError, ValueError):
            continue
        if not nums:
            return []
        gaps = sorted(set(range(1, max(nums) + 1)) - nums)
        if best is None or len(gaps) < len(best):
            best = gaps
    return best


def _season(number: int, episodes: list, summary: Optional[dict]) -> dict:
    expected = (summary or {}).get("seasons", {}).get(number, 0)
    if not expected:
        return {"state": "unknown"}
    last = summary["last"]
    if not summary["ended"] and (last is None or number > last[0] or (number == last[0] and last[1] < expected)):
        return {"state": "airing"}
    by_number = {e.get("episode_number"): e for e in episodes}
    missing = []
    for n in range(1, expected + 1):
        parts = missing_parts(by_number[n]) if n in by_number else None
        if parts is None:
            missing.append({"episode": n})
        elif parts:
            missing.append({"episode": n, "parts": parts})
    return {"state": "missing" if missing else "complete", "expected": expected,
            "have": expected - len(missing), "missing": missing}


def season_states(doc: dict, summary: Optional[dict]) -> dict:
    """{season_number: state dict} for every non-special season in the library document."""
    return {s["season_number"]: _season(s["season_number"], s.get("episodes") or [], summary)
            for s in doc.get("seasons") or [] if s.get("season_number")}
