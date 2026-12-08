"""META-10: Rescan Metadata to the other type. A TV show's files become versions of one movie, or a movie's files
one episode of a show. File entries move as they are (no insert_media: replace mode would delete Telegram messages)."""
from datetime import datetime

from fastapi import HTTPException

from Backend.fork_ext.locks import db_lock
from Backend.helper.database import convert_objectid_to_str

_FIELDS = ("tmdb_id", "imdb_id", "title", "release_year", "rating", "description", "poster", "backdrop", "logo",
           "genres", "cast", "runtime")


def _episode_number(value, name: str, low: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = low - 1
    if isinstance(value, bool) or n < low:
        raise HTTPException(status_code=400, detail=f"A valid {name} number is required to move a movie into a TV show.")
    return n


async def switch_type(db, media_type: str, tmdb_id: int, db_index: int, metadata: dict, season=None, episode=None) -> dict:
    """Move every file of the title into the picked title of the other type; returns the target doc."""
    if media_type not in ("movie", "tv"):
        raise HTTPException(status_code=400, detail="Invalid media_type.")
    to = "movie" if media_type == "tv" else "tv"
    if to == "tv":
        season, episode = _episode_number(season, "season", 0), _episode_number(episode, "episode", 1)
    if not metadata.get("tmdb_id"):
        raise HTTPException(status_code=400, detail="This movie has no TMDB id, so files can't be moved to it. Pick a match with a TMDB id.")
    source = db.dbs[f"storage_{db_index}"][media_type]
    async with db_lock:
        doc = await source.find_one({"tmdb_id": int(tmdb_id)})
        if not doc:
            raise HTTPException(status_code=404, detail="Media not found.")
        files = (doc.get("telegram") or []) if media_type == "movie" else [
            q for s in doc.get("seasons") or [] for e in s.get("episodes") or [] for q in e.get("telegram") or []]
        seasons = [{"season_number": season, "episodes": [{
            "episode_number": episode, "title": f"S{season:02d}E{episode:02d}", "episode_backdrop": None,
            "overview": "", "released": "", "absolute_episode": None, "telegram": files}]}] if to == "tv" else []

        target, db_key, target_index = await db._find_existing_media(
            to, metadata.get("imdb_id"), int(metadata["tmdb_id"]), None, None, len(db.dbs) - 1)
        if target:
            if to == "movie":
                target["telegram"] = db._merge_telegram_lists(target.get("telegram", []), files)
            else:
                target["seasons"] = db._merge_season_lists(target.get("seasons", []), seasons)
            target["updated_on"] = datetime.utcnow()
            # deletes elsewhere don't take db_lock: never drop the source unless the merge landed
            if (await db.dbs[db_key][to].replace_one({"_id": target["_id"]}, target)).matched_count != 1:
                raise HTTPException(status_code=409, detail="The picked title changed meanwhile. Nothing was moved; try again.")
        else:
            target_index = db_index
            target = {k: metadata.get(k) for k in _FIELDS}
            target.update(tmdb_id=int(metadata["tmdb_id"]), db_index=db_index, media_type=to, updated_on=datetime.utcnow())
            target["telegram" if to == "movie" else "seasons"] = files if to == "movie" else seasons
            target["_id"] = (await db.dbs[f"storage_{db_index}"][to].insert_one(target)).inserted_id
        # the target is saved first: a failure from here on leaves the files listed twice, never lost
        await source.delete_one({"_id": doc["_id"]})
    await db.purge_media_from_catalogs(doc.get("tmdb_id"), media_type)
    target["db_index"] = target_index
    return convert_objectid_to_str(target)
