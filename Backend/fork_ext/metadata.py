"""META: Cinemeta placeholder records on explicit IMDb ids fall back to TMDB."""
from __future__ import annotations

import re
from typing import Optional

from Backend.helper.metadata.common import API_SEMAPHORE, extract_default_id, split_default_id
from Backend.helper.metadata.providers import tmdb
from Backend.logger import LOGGER


def is_placeholder(detail: dict) -> bool:
    """META-01: an "Untitled …", "TBA" or empty title that also lacks a rating or genres, or a stub record
    with no rating, genres or plot at all (an IMDb id created years before the release)."""
    no_rating, no_genres = not (detail.get("rating") or {}).get("star"), not detail.get("genre")
    if no_rating and no_genres and not (detail.get("plot") or "").strip():
        return True
    title = (detail.get("title") or "").strip().lower()
    if title and not title.startswith("untitled") and title != "tba":
        return False
    return no_rating or no_genres


_DUB_WORDS = {"dubbed", "dub", "dual", "multi"}


def without_language_words(title: str) -> str:
    """META-04: drop trailing language/dub words ("LENIN HINDI" -> "LENIN"); keeps at least one word.
    Only for a retry after a miss: "Johnny English" is a real title and matches on the first try."""
    from Backend.helper.subtitles import _LANG_WORDS  # lazy: subtitles imports the metadata package
    words = (title or "").split()
    while len(words) > 1 and words[-1].lower() in _LANG_WORDS | _DUB_WORDS:
        words.pop()
    return " ".join(words)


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
        LOGGER.warning(f"TMDb find by IMDb id failed [{imdb_id}]: {type(e).__name__}")
        return None


async def wrong_type_message(query: str, media_type: str) -> Optional[str]:
    """META-03: a pasted IMDb id that TMDb lists only as the other type; Cinemeta would serve an unrelated title."""
    imdb_id, _, explicit, _ = split_default_id(extract_default_id(query or ""))
    if not explicit:
        # META-10: a TMDB link names its type; the bare number would be looked up as this type
        link = re.search(r"/(movie|tv)/\d+", query or "", re.I)
        kind = link and link.group(1).lower()
        if kind and kind != media_type:
            what = "a movie, not a TV series" if kind == "movie" else "a TV series, not a movie"
            return f"This TMDB link is {what}. Switch the type to {'Movie' if kind == 'movie' else 'TV Show'} and search again."
        return None
    try:
        async with API_SEMAPHORE:
            found = await tmdb.get_tmdb_client().find().by_imdb(imdb_id)
    except Exception as e:
        LOGGER.warning(f"TMDb find by IMDb id failed [{imdb_id}]: {type(e).__name__}")
        return None  # unknown: search as before
    is_movie = bool(found.movie_results)
    is_tv = bool(found.tv_results or found.tv_episode_results)
    if media_type == "movie" and is_tv and not is_movie:
        return f"{imdb_id} is a TV series, not a movie. Switch the type to TV Show and search again."
    if media_type == "tv" and is_movie and not is_tv:
        return f"{imdb_id} is a movie, not a TV series. Switch the type to Movie and search again."
    return None
