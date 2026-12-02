from datetime import datetime, timezone
from typing import List, Optional
from urllib.parse import quote

from bson import ObjectId
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from Backend.fork_ext.api.auth import require_session_or_token
from Backend.fork_ext.api.links import link_token
from Backend.fork_ext.ops.service import maintenance
from Backend.fork_ext.unsorted.repo import get_unsorted_repo
from Backend.fork_ext.util.filenames import sanitize_filename
from Backend.logger import LOGGER

SORT_FIELDS = ("created_on", "file_name", "size_bytes", "media_type", "updated_on")
MEDIA_TYPES = ("", "archive", "audio", "document", "video", "other")
NOT_FOUND = {"detail": "File not found"}
DELETE_FAILED = {"success": False, "detail": "File not found or delete failed"}

#----- ★ /api/files_unsorted (UNS-10..15), adapter over UnsortedRepository
router = APIRouter(prefix="/api/files_unsorted", tags=["Unsorted Files"], dependencies=[Depends(require_session_or_token)])


class BulkDeleteRequest(BaseModel):
    files: List[dict]


def _value(value):
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.strftime("%Y-%m-%dT%H:%M:%S.%f")
    return value


def _file(request: Request, doc: dict, token: Optional[str]) -> dict:
    out = {key: _value(value) for key, value in doc.items()}
    out["file_name"] = sanitize_filename(out.get("file_name"))
    tid = out.get("telegram_id")
    # DEF-10: the name is percent-encoded; /dl/ ignores it for the lookup.
    out["streaming_url"] = (f"{request.url.scheme}://{request.url.netloc}/dl/{token}/{tid}/{quote(out['file_name'] or '', safe='')}"
                            if token and tid else None)
    return out


def _item(entry: dict) -> tuple:
    if "id" not in entry or not isinstance(entry.get("db_index"), int):
        raise ValueError("Each file needs an 'id' and an integer 'db_index'")
    return str(entry["id"]), entry["db_index"]


@router.get("")
async def list_files(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=0, le=200),
    search: str = Query("", max_length=200),
    media_type: str = "",
    sort: str = "created_on",
    order: str = "desc",
    caller: Optional[dict] = Depends(require_session_or_token),
):
    sort = sort if sort in SORT_FIELDS else "created_on"
    order = order.lower() if order.lower() in ("asc", "desc") else "desc"
    media_type = media_type if media_type in MEDIA_TYPES else ""
    result = await get_unsorted_repo().list_files(page, page_size, search, media_type, sort, order)
    token = await link_token(caller) if result["files"] else None
    result["files"] = [_file(request, doc, token) for doc in result["files"]]
    return result


@router.get("/stats")
async def get_stats():
    return await get_unsorted_repo().stats()


@router.get("/{file_id}")
async def get_file(request: Request, file_id: str, db_index: int = Query(...),
                   caller: Optional[dict] = Depends(require_session_or_token)):
    doc = await get_unsorted_repo().get(file_id, db_index)
    if doc is None:
        return JSONResponse(status_code=404, content=NOT_FOUND)
    return _file(request, doc, await link_token(caller))


@router.delete("/{file_id}")
async def delete_file(file_id: str, db_index: int = Query(...)):
    try:
        [outcome] = await get_unsorted_repo().delete([(file_id, db_index)])
    except Exception as e:
        LOGGER.error(f"[UnsortedAPI] Delete failed: {e}")
        return JSONResponse(status_code=500, content={"success": False, "detail": str(e)})
    if outcome != "deleted":
        return JSONResponse(status_code=404, content=DELETE_FAILED)
    return {"success": True, "message": "File deleted successfully"}


@router.post("/bulk-delete")
async def bulk_delete(body: BulkDeleteRequest, background: bool = False):
    if not body.files:
        return JSONResponse(status_code=400, content={"success": False, "detail": "No files specified"})
    try:
        items = [_item(entry) for entry in body.files]
        if background:
            result = await maintenance.start_bulk_delete(items)
            if not result["success"]:
                return JSONResponse(status_code=409, content={"success": False, "detail": result["error"]})
            return result
        outcomes = await get_unsorted_repo().delete(items)
    except Exception as e:
        LOGGER.error(f"[UnsortedAPI] Bulk delete failed: {e}")
        return JSONResponse(status_code=500, content={"success": False, "detail": str(e)})
    deleted = outcomes.count("deleted")
    return {"success": True, "deleted": deleted, "failed": len(items) - deleted, "total": len(items)}
