"""TVC: Settings → Library display → Episode completeness (off by default): season marks on the TV edit page only."""
import asyncio
import re
from time import monotonic
from typing import Optional

from aiohttp import ClientResponseError
from fastapi import HTTPException

from Backend.helper.bounded import BoundedDict
from Backend.helper.metadata.common import API_SEMAPHORE, COMBINED_EPISODE_BASE, COMBINED_SEASON
from Backend.helper.metadata.providers.tmdb import get_tmdb_client
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER

KEY = "episode_completeness"
LAYOUT_KEY = "completeness_layout"
LAYOUTS = ("rows", "note", "both")
ENDED = ("Ended", "Canceled")
TTL = 6 * 3600
FAIL_TTL = 60
LOOKUP_TIMEOUT = 10
_PACK_LABEL = re.compile(r"(?:^|\s)(Full|E(\d+)-E(\d+))$", re.IGNORECASE)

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


async def tmdb_summary(tmdb_id: int, fresh: bool = False) -> Optional[dict]:
    """{"ended", "seasons": {number: episode_count}, "last": (season, episode) or None}; None when TMDB answered with
    nothing usable (no seasons, or no such show); {"error": "key" | "unreachable"} when it gave no answer.
    `fresh` skips a remembered failure (the page's Retry button)."""
    hit = _cache.get(tmdb_id)
    if hit and hit[0] > monotonic() and not (fresh and (hit[1] or {}).get("error")):
        return hit[1]
    summary = None
    try:
        async with API_SEMAPHORE:
            tv = await asyncio.wait_for(get_tmdb_client().tv(tmdb_id).details(), LOOKUP_TIMEOUT)
        seasons = {s.season_number: s.episode_count or 0 for s in (tv.seasons or []) if s.season_number}
        last = tv.last_episode_to_air
        if seasons:
            summary = {"ended": tv.status in ENDED, "seasons": seasons,
                       "last": (last.season_number or 0, last.episode_number or 0) if last else None}
    except ClientResponseError as e:
        if e.status != 404:
            summary = {"error": "key" if e.status == 401 else "unreachable"}
        LOGGER.warning("Episode completeness: TMDB tv %s answered %s", tmdb_id, e.status)
    except Exception as e:
        summary = {"error": "unreachable"}
        LOGGER.warning("Episode completeness: TMDB tv %s lookup failed: %s", tmdb_id, type(e).__name__)
    _cache[tmdb_id] = (monotonic() + (FAIL_TTL if (summary or {}).get("error") else TTL), summary)
    return summary


def _gaps(q: dict) -> Optional[list]:
    """Part numbers missing from a split file ([] for a whole file), or None when its parts are malformed."""
    try:
        nums = {int(p.get("part_number") or 1) for p in q.get("parts") or []}
    except (TypeError, ValueError):
        return None
    return sorted(set(range(1, max(nums) + 1)) - nums) if nums else []


def last_part_doubt(q: dict) -> bool:
    """A split file whose parts are all one size (or just one part) probably lacks its smaller last part.

    shortcut: file names carry no part total, so this is a guess; a file that splits evenly is flagged too.
    """
    try:
        sizes = {int(p.get("size_bytes") or 0) for p in q.get("parts") or []}
    except (TypeError, ValueError):
        return False
    return len(sizes) == 1 and 0 not in sizes


def missing_parts(episode: dict) -> Optional[list]:
    """[] when some file of the episode is whole, else the part numbers missing from its best split file."""
    best = None
    for q in episode.get("telegram") or []:
        gaps = _gaps(q)
        if gaps == []:
            return []
        if gaps is not None and (best is None or len(gaps) < len(best)):
            best = gaps
    return best


def _pack_range(q: dict) -> Optional[tuple]:
    """(label, first, last) from the quality label `apply_combined_override` writes; last is None for a full season."""
    m = _PACK_LABEL.search(str(q.get("quality") or "").strip())
    if not m:
        return None
    return ("Full", 1, None) if m[1].lower() == "full" else (m[1].upper(), int(m[2]), int(m[3]))


def packs(doc: dict) -> dict:
    """{season: [(label, first, last, gaps)]} for the combined files kept under Specials (episode 1000 + season)."""
    out: dict = {}
    for s in doc.get("seasons") or []:
        if s.get("season_number") != COMBINED_SEASON:
            continue
        for e in s.get("episodes") or []:
            season = (e.get("episode_number") or 0) - COMBINED_EPISODE_BASE
            if season <= 0:
                continue
            for q in e.get("telegram") or []:
                rng, gaps = _pack_range(q), _gaps(q)
                if rng and gaps is not None:
                    out.setdefault(season, []).append((*rng, gaps))
    return out


def _pack_for(season_packs: list, n: int) -> Optional[tuple]:
    """The best combined file holding episode n: a whole one first, else the one with the fewest missing parts."""
    holding = [p for p in season_packs if p[1] <= n and (p[2] is None or n <= p[2])]
    return min(holding, key=lambda p: len(p[3]), default=None)


def _season(number: int, episodes: list, summary: Optional[dict], season_packs: list = ()) -> dict:
    if (summary or {}).get("error"):
        return {"state": "error", "reason": summary["error"]}
    expected = (summary or {}).get("seasons", {}).get(number, 0)
    if not expected:
        return {"state": "unknown"}
    last = summary["last"]
    if not summary["ended"] and (last is None or number > last[0] or (number == last[0] and last[1] < expected)):
        return {"state": "airing"}
    by_number = {e.get("episode_number"): e for e in episodes}
    missing, combined = [], []
    for n in range(1, expected + 1):
        parts = missing_parts(by_number[n]) if n in by_number else None
        if parts == []:
            continue
        pack = _pack_for(season_packs, n)
        if pack and not pack[3]:
            combined.append({"episode": n, "file": pack[0]})
        elif parts:
            missing.append({"episode": n, "parts": parts})
        elif pack:
            missing.append({"episode": n, "parts": pack[3], "file": pack[0]})
        else:
            missing.append({"episode": n})
    return {"state": "missing" if missing else "complete", "expected": expected,
            "have": expected - len(missing), "missing": missing, "combined": combined}


def season_states(doc: dict, summary: Optional[dict]) -> dict:
    """{season_number: state dict} for every non-special season in the library document."""
    by_season = packs(doc)
    return {s["season_number"]: _season(s["season_number"], s.get("episodes") or [], summary, by_season.get(s["season_number"], []))
            for s in doc.get("seasons") or [] if s.get("season_number")}


def file_flags(doc: dict) -> dict:
    """{file id: {"gaps"?, "last"?, "covers"?}} for files worth a chip on the Content tab, Specials included."""
    flags = {}
    for s in doc.get("seasons") or []:
        for e in s.get("episodes") or []:
            season = (e.get("episode_number") or 0) - COMBINED_EPISODE_BASE
            for q in e.get("telegram") or []:
                f = {}
                gaps = _gaps(q)
                if gaps:
                    f["gaps"] = gaps
                elif gaps == [] and last_part_doubt(q):
                    f["last"] = True
                rng = _pack_range(q) if s.get("season_number") == COMBINED_SEASON and season > 0 and gaps is not None else None
                if rng:
                    f["covers"] = {"season": season, "file": rng[0]}
                if f and q.get("id"):
                    flags[str(q["id"])] = f
    return flags
