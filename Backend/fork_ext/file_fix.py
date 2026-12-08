"""META-11: a timed file fixing session (Settings) and "Fix this file" on Edit-page file rows. The fix reuses Add Content
Manually: the file is added under the pick, then its old entry is removed from the database (the message stays)."""
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException

from Backend.fork_ext.locks import db_lock
from Backend.helper.encrypt import decode_string, encode_string

HOURS = (1, 2, 4, 24)
# shortcut: kept in memory, so a restart ends the session; persist it if restarts mid-session become a nuisance
_until: Optional[datetime] = None


def until() -> Optional[datetime]:
    return _until if _until and _until > datetime.now(timezone.utc) else None


def status() -> dict:
    u = until()
    return {"active": bool(u), "until": u.isoformat().replace("+00:00", "Z") if u else None}


def start(hours) -> dict:
    global _until
    if isinstance(hours, bool) or hours not in HOURS:
        raise HTTPException(status_code=400, detail="A session lasts 1, 2 or 4 hours, or 1 day.")
    _until = datetime.now(timezone.utc) + timedelta(hours=hours)
    return status()


def end() -> dict:
    global _until
    _until = None
    return status()


async def links(doc: dict, media_type: str) -> dict:
    """{file id: Telegram link} for the title's single-message files; split files have no single link."""
    files = (doc.get("telegram") or []) if media_type == "movie" else [
        q for s in doc.get("seasons") or [] for e in s.get("episodes") or [] for q in e.get("telegram") or []]
    out = {}
    for q in files:
        if q.get("parts") or not q.get("id"):
            continue
        try:
            ref = await decode_string(q["id"])
            out[q["id"]] = f"https://t.me/c/{int(ref['chat_id'])}/{int(ref['msg_id'])}"
        except Exception:
            continue
    return out


async def _places(db, file_id: str) -> list:
    """Every (storage db, collection, doc, season/episode) that lists this file."""
    out = []
    for key, store in db.dbs.items():
        if not key.startswith("storage_"):
            continue
        async for doc in store["movie"].find({"telegram.id": file_id}, {"_id": 1}):
            out.append((key, "movie", doc["_id"], None))
        async for doc in store["tv"].find({"seasons.episodes.telegram.id": file_id}, {"_id": 1, "seasons": 1}):
            out += [(key, "tv", doc["_id"], (s.get("season_number"), e.get("episode_number")))
                    for s in doc.get("seasons") or [] for e in s.get("episodes") or []
                    if any(q.get("id") == file_id for q in e.get("telegram") or [])]
    return out


async def begin(db, payload: dict, parts: list) -> Optional[dict]:
    """Manual add with fix=true: checks the session and notes where the file is listed now."""
    if payload.get("fix") is not True:
        return None
    if not until():
        raise HTTPException(status_code=403, detail="The file fixing session has ended. Start one in Settings → File Fixing Session.")
    if len(parts) != 1 or parts[0].get("split_key"):
        raise HTTPException(status_code=400, detail="Split files can't be fixed this way.")
    file_id = await encode_string({"chat_id": int(parts[0]["chat_id"]), "msg_id": int(parts[0]["msg_id"])})
    return {"id": file_id, "before": await _places(db, file_id)}


async def finish(db, fix: Optional[dict]) -> None:
    """After the add: when the file now shows up somewhere new, drop it from where it was listed before.
    Saved in place, or skipped as a duplicate: nothing new, so nothing is removed."""
    if not fix or not set(await _places(db, fix["id"])) - set(fix["before"]):
        return
    for place in fix["before"]:
        await _remove(db, place, fix["id"])


async def _remove(db, place: tuple, file_id: str) -> None:
    db_key, coll, doc_id, slot = place
    collection = db.dbs[db_key][coll]
    keep = lambda qs: [q for q in qs or [] if q.get("id") != file_id]
    async with db_lock:
        doc = await collection.find_one({"_id": doc_id})
        if not doc:
            return
        if coll == "movie":
            doc["telegram"] = keep(doc.get("telegram"))
            empty = not doc["telegram"]
        else:
            for s in doc.get("seasons") or []:
                if s.get("season_number") == slot[0]:
                    for e in s.get("episodes") or []:
                        if e.get("episode_number") == slot[1]:
                            e["telegram"] = keep(e.get("telegram"))
                    s["episodes"] = [e for e in s.get("episodes") or [] if e.get("telegram")]
            doc["seasons"] = [s for s in doc.get("seasons") or [] if s.get("episodes")]
            empty = not doc["seasons"]
        if empty:
            await collection.delete_one({"_id": doc_id})
        else:
            doc["updated_on"] = datetime.utcnow()
            await collection.replace_one({"_id": doc_id}, doc)
    if empty:
        await db.purge_media_from_catalogs(doc.get("tmdb_id"), coll)
