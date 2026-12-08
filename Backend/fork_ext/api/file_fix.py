from fastapi import APIRouter, Body, Depends, HTTPException, Query

from Backend.fastapi.security.credentials import require_auth
from Backend.fork_ext import file_fix

#----- META-11: file fixing session (Settings) and the Edit page's "Fix this file" links; admin session only
router = APIRouter(prefix="/api/file-fix", tags=["File fixing"], dependencies=[Depends(require_auth)])


@router.get("/session")
async def session_status():
    return file_fix.status()


@router.post("/session")
async def session_start(hours=Body(..., embed=True)):  # untyped: start() takes only the exact numbers
    return file_fix.start(hours)


@router.delete("/session")
async def session_end():
    return file_fix.end()


@router.get("/links")
async def fix_links(tmdb_id: int, db_index: int = Query(1), media_type: str = Query(...)):
    state = file_fix.status()
    if not state["active"]:
        return {**state, "links": {}}
    if media_type not in ("movie", "tv"):
        raise HTTPException(status_code=400, detail="Invalid media_type.")
    from Backend import db
    try:
        doc = await db.get_document(media_type, tmdb_id, db_index)
    except KeyError:  # unknown storage_{db_index}
        doc = None
    if not doc:
        raise HTTPException(status_code=404, detail="Media not found.")
    return {**state, "links": await file_fix.links(doc, media_type)}
