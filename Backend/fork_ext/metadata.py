"""META: Cinemeta placeholder records on explicit IMDb ids fall back to TMDB."""
from __future__ import annotations

from typing import Optional

from Backend.helper.metadata.common import API_SEMAPHORE
from Backend.helper.metadata.providers import tmdb
from Backend.logger import LOGGER


def is_placeholder(detail: dict) -> bool:
    """META-01: an "Untitled …", "TBA" or empty title that also lacks a rating or genres."""
    title = (detail.get("title") or "").strip().lower()
    if title and not title.startswith("untitled") and title != "tba":
        return False
    return not (detail.get("rating") or {}).get("star") or not detail.get("genre")


async def tmdb_id_for_imdb(imdb_id: str, media_type: str) -> Optional[int]:
    """META-02: TMDB id for an IMDb id; a TV lookup also accepts an episode-level id."""
    try:
        async with API_SEMAPHORE:
            found = await tmdb.get_tmdb_client().find().by_imdb(imdb_id)
        if media_type == "movie":
            hits, attr = found.movie_results, "id"
        elif found.tv_results:
            hits, attr = found.tv_results, "id"
        else:
            hits, attr = found.tv_episode_results, "show_id"
        return getattr(hits[0], attr, None) if hits else None
    except Exception as e:
        LOGGER.warning(f"TMDb find by IMDb id failed [{imdb_id}]: {e}")
        return None
