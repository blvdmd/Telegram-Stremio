from fastapi import APIRouter, Depends, HTTPException, Query

from Backend.fastapi.security.credentials import require_auth
from Backend.fork_ext import completeness

#----- TVC: episode completeness for the admin TV edit page; admin session only
router = APIRouter(prefix="/api/completeness", tags=["Episode completeness"], dependencies=[Depends(require_auth)])


def _db():
    from Backend import db
    return db


@router.get("/tv/{tmdb_id}")
async def tv_completeness(tmdb_id: int, db_index: int = Query(1), retry: bool = Query(False)):
    if not completeness.enabled():
        return {"enabled": False}
    try:
        doc = await _db().get_document("tv", tmdb_id, db_index)
    except KeyError:  # unknown storage_{db_index}
        doc = None
    if not doc:
        raise HTTPException(status_code=404, detail="TV show not found")
    summary = await completeness.tmdb_summary(tmdb_id, fresh=retry) if tmdb_id > 0 else None
    states = completeness.season_states(doc, summary)
    return {"enabled": True, "layout": completeness.layout(), "seasons": {str(k): v for k, v in states.items()},
            "files": completeness.file_flags(doc)}
