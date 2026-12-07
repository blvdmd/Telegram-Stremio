"""META-08: episode titles, plots, stills and air dates for Rescan Metadata (every episode) and Add to library (one)."""
import asyncio
from typing import Optional

from aiohttp import ClientResponseError
from bson import ObjectId
from fastapi import HTTPException

from Backend.fork_ext.completeness import _pack_range
from Backend.fork_ext.locks import db_lock
from Backend.helper.database import convert_objectid_to_str
from Backend.helper.metadata.common import API_SEMAPHORE, COMBINED_EPISODE_BASE, COMBINED_SEASON, format_tmdb_image
from Backend.helper.metadata.providers import cinemeta, tmdb
from Backend.logger import LOGGER


def _slot(season: int, episode: dict) -> tuple:
    """(provider season, provider episode, combined): a Specials pack (episode 1000 + N) reads its first episode, as the scan does."""
    n = episode.get("episode_number") or 0
    if season == COMBINED_SEASON and n > COMBINED_EPISODE_BASE:
        start = min((r[1] for q in episode.get("telegram") or [] if (r := _pack_range(q))), default=1)
        return n - COMBINED_EPISODE_BASE, start, True
    return season, n, False


async def _source(tmdb_id, imdb_id) -> Optional[str]:
    """"tmdb" when TMDb knows this show (and agrees on its IMDb id), else "cinemeta" for an IMDb id, else None."""
    try:
        tid = int(tmdb_id or 0)
    except (TypeError, ValueError):
        tid = 0
    imdb = str(imdb_id or "")
    is_imdb = imdb.startswith("tt")
    # the scan stores IMDb digits as tmdb_id for Cinemeta shows; that id can be another show on TMDb
    digits_id = is_imdb and imdb[2:].isdigit() and int(imdb[2:]) == tid
    if tid > 0 and (tv := await tmdb.details("tv", tid)):
        tv_imdb = getattr(getattr(tv, "external_ids", None), "imdb_id", None)
        # a missing TMDb imdb id is accepted: Rescan keeps the old show's imdb_id when the new show has none
        if tv_imdb == imdb or (not digits_id and (not is_imdb or not tv_imdb)):
            return "tmdb"
    return "cinemeta" if is_imdb else None


async def _tmdb_season(tmdb_id: int, season: int) -> Optional[dict]:
    """{(season, episode): fields} from one TMDb call; {} when TMDb has no such season, None when the call failed."""
    try:
        async with API_SEMAPHORE:
            data = await tmdb.get_tmdb_client().season(tmdb_id, season).details()
        return {(season, ep.episode_number): {
            "title": ep.name or "",
            "overview": ep.overview or "",
            "still": format_tmdb_image(ep.still_path, "w500"),
            "released": ep.air_date.strftime("%Y-%m-%dT05:00:00.000Z") if ep.air_date else "",
        } for ep in data.episodes or [] if ep.episode_number is not None}
    except ClientResponseError as e:
        if e.status == 404:
            return {}
        LOGGER.warning(f"TMDb season {season} of tv id={tmdb_id} failed: HTTP {e.status}")
        return None
    except Exception as e:  # type only: aiohttp messages carry the URL with the api_key
        LOGGER.warning(f"TMDb season {season} of tv id={tmdb_id} failed: {type(e).__name__}")
        return None


async def _cinemeta_show(imdb_id: str) -> Optional[dict]:
    """{(season, episode): fields} for the whole show from one Cinemeta call; None when it failed."""
    data = await cinemeta._fetch_json(f"{cinemeta.BASE_URL}/meta/series/{imdb_id}.json")
    if data is None:
        return None
    out = {}
    for v in (data.get("meta") or {}).get("videos") or []:
        try:
            key = (int(v.get("season")), int(v.get("episode")))
        except (TypeError, ValueError):
            continue
        out[key] = {
            "title": v.get("title") or v.get("name") or "",
            "overview": v.get("overview") or v.get("description") or "",
            "still": v.get("thumbnail") or "",
            "released": str(v.get("released") or v.get("firstAired") or ""),
        }
    return out


async def _fetch(source: Optional[str], tmdb_id, imdb_id, seasons: set) -> tuple:
    """(table, failed provider seasons)."""
    table, failed = {}, set()
    if source == "tmdb":
        ordered = sorted(seasons)
        for s, got in zip(ordered, await asyncio.gather(*(_tmdb_season(int(tmdb_id), s) for s in ordered))):
            if got is None:
                failed.add(s)
            else:
                table.update(got)
    elif source == "cinemeta":
        got = await _cinemeta_show(imdb_id)
        if got is None:
            failed = set(seasons)
        else:
            table = got
    else:
        failed = set(seasons)
    return table, failed


def _apply(episode: dict, found: Optional[dict], season: int, number: int, combined: bool, show_backdrop: str) -> None:
    """Overwrite the stored details; an episode the show doesn't have is reset, so no other show's data stays."""
    found = found or {}
    episode["title"] = f"Season {season} Combined" if combined else (found.get("title") or f"S{season:02d}E{number:02d}")
    episode["overview"] = found.get("overview", "")
    episode["released"] = found.get("released", "")
    old = episode.get("episode_backdrop") or ""
    episode["episode_backdrop"] = found.get("still") or (old if old.startswith("/thumb/") else show_backdrop)


async def claim_cinemeta_id(db, db_index: int, tmdb_id: int, metadata: dict) -> None:
    """Rescan to a Cinemeta-only show: give it the scan's id (IMDb digits) so the old show's tmdb_id doesn't stay.
    Not negative: that marks a personal title. Refused when another title holds the id, which replace_media_metadata
    would merge into."""
    imdb = str(metadata.get("imdb_id") or "")
    if metadata.get("tmdb_id") or not imdb.startswith("tt") or not imdb[2:].isdigit():
        return
    new_id = int(imdb[2:])
    found = await db.find_media_doc("tv", new_id)  # every storage db: tmdb-only lookups elsewhere take the first hit
    if found and found[0].get("imdb_id") != imdb and (found[1], new_id) != (db_index, int(tmdb_id)):
        raise HTTPException(status_code=409, detail=(
            f"This show has no TMDB id, and its IMDb number {new_id} is already the TMDB id of \"{found[0].get('title')}\" "
            "in your library. Nothing was changed."))
    metadata["tmdb_id"] = new_id


async def refresh_show(db, doc: dict) -> tuple:
    """Rewrite every episode of a TV doc from the show it now points at. Returns (saved doc, seasons that couldn't
    be fetched); those seasons' episodes are left as they were, so a network error never wipes good details."""
    slots = {(s.get("season_number"), e.get("episode_number")): _slot(s.get("season_number"), e)
             for s in doc.get("seasons") or [] for e in s.get("episodes") or []
             if type(s.get("season_number")) is int and type(e.get("episode_number")) is int}  # not bool
    if not slots:
        return doc, 0
    source = await _source(doc.get("tmdb_id"), doc.get("imdb_id"))
    table, failed = await _fetch(source, doc.get("tmdb_id"), doc.get("imdb_id"), {p[0] for p in slots.values()})
    collection = db.dbs[f"storage_{doc.get('db_index')}"]["tv"]
    async with db_lock:
        fresh = await collection.find_one({"_id": ObjectId(str(doc["_id"]))})
        if not fresh:
            return doc, 0
        for s in fresh.get("seasons") or []:
            for e in s.get("episodes") or []:
                slot = slots.get((s.get("season_number"), e.get("episode_number")))
                # an episode added since the fetch, or in a season that failed, keeps what it has
                if slot and slot[0] not in failed:
                    _apply(e, table.get(slot[:2]), *slot, fresh.get("backdrop") or "")
        await collection.update_one({"_id": fresh["_id"]}, {"$set": {"seasons": fresh["seasons"]}})
    return convert_objectid_to_str(fresh), len(failed)


async def episode_fields(ids: dict, season: int, episode: int, quality: str = "") -> dict:
    """insert_media's episode_* fields for one new episode, as the scan fills them; {} when nothing was found."""
    s, e, combined = _slot(season, {"episode_number": episode, "telegram": [{"quality": quality}]})
    source = await _source(ids.get("tmdb_id"), ids.get("imdb_id"))
    table, _ = await _fetch(source, ids.get("tmdb_id"), ids.get("imdb_id"), {s})
    found = table.get((s, e))
    if not found:
        return {}
    out = {
        "episode_title": f"Season {s} Combined" if combined else found["title"],
        "episode_overview": found["overview"],
        "episode_backdrop": found["still"],
        "episode_released": found["released"],
    }
    return {k: v for k, v in out.items() if v}
