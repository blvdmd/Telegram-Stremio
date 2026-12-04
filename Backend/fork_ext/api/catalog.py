import re
from typing import Optional

import orjson
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from Backend.fork_ext import zipsize
from Backend.fork_ext.api.auth import require_session_or_token
from Backend.fork_ext.api.links import link_token
from Backend.fork_ext.util.filenames import sanitize_filename
from Backend.logger import LOGGER

COMPACT = dict.fromkeys(("_id", "tmdb_id", "imdb_id", "db_index", "title", "description", "rating",
                         "release_year", "runtime", "media_type", "updated_on"), 1)
LISTS = {
    "listall": (("movie", "movies"), ("tv", "tv_shows")),
    "list_movie": (("movie", "movies"),),
    "list_tv": (("tv", "tv_shows"),),
}
SORTERS = {"movie": "sort_movies", "tv": "sort_tv_shows"}

#----- ★ /api/media catalog (CAT-01..14), adapter over upstream's sort_movies / sort_tv_shows / find_media_doc
router = APIRouter(prefix="/api/media", tags=["Catalog"], dependencies=[Depends(require_session_or_token)])


def _db():
    from Backend import db
    return db


def _base(request: Request) -> str:
    return f"{request.url.scheme}://{request.url.netloc}"


def _title_regex(search: str) -> dict:
    return {"$regex": re.escape(search), "$options": "i"}


def _entry(f: dict, base: str, token: Optional[str]) -> None:
    fid = f.get("id")
    f["streaming_url"] = f"{base}/dl/{token}/{fid}/video.mkv" if token and fid else None
    if "name" in f:
        f["name"] = sanitize_filename(f["name"])
    if f.get("size_bytes") is None:
        # FMD-01: split entries store null; the sum of their parts is derived here, or a ZIP's inner size (ZIP-01).
        parts = f.get("parts") or []
        sizes = [p.get("size_bytes") if isinstance(p, dict) else None for p in parts]
        # Mongo returns sizes >= 2**31 as bson Int64, an int subclass.
        total = sum(sizes) if parts and all(isinstance(s, int) and not isinstance(s, bool) for s in sizes) else None
        f["size_bytes"] = zipsize.exact_size(f, total) or total
    f.pop(zipsize.FIELD, None)
    f.setdefault("created_on", None)
    f.setdefault("updated_on", None)


def _enrich(doc: dict, base: str, token: Optional[str]) -> dict:
    for f in doc.get("telegram") or []:
        _entry(f, base, token)
    for season in doc.get("seasons") or []:
        for episode in season.get("episodes") or []:
            for f in episode.get("telegram") or []:
                _entry(f, base, token)
    return doc


def _error(request: Request, e: Exception) -> JSONResponse:
    LOGGER.error(f"[CatalogAPI] {request.url.path} failed: {e}")
    return JSONResponse(status_code=500, content={"detail": str(e)})


async def _stream_body(kinds, flt: dict, projection: Optional[dict], links: Optional[tuple]):
    db = _db()
    try:
        for n, (kind, key) in enumerate(kinds):
            yield (b"," if n else b"{") + f'"{key}":['.encode()
            sep = b""
            for i in range(db.current_db_index, 0, -1):  # DEF-05: N -> 1, like the paginator
                cursor = db.dbs[f"storage_{i}"][kind].find(flt, projection).sort("updated_on", -1).batch_size(100)
                async for doc in cursor:
                    if links:
                        _enrich(doc, *links)
                    yield sep + orjson.dumps(doc, default=str)
                    sep = b","
            yield b"]"
        yield b"}"
    except Exception as e:
        # The JSON is left unclosed so sync clients see a broken body, not a silently partial catalog.
        LOGGER.error(f"[CatalogAPI] Stream stopped: {e}")


async def _list(request: Request, kinds, page: int, page_size: int, search: str, genre: str,
                compact: bool, caller: Optional[dict]):
    projection = COMPACT if compact else None
    try:
        if page_size == 0:  # CAT-03: never enters the paginator
            flt = {"genres": {"$in": [genre]}} if genre else {}
            if search:
                flt["title"] = _title_regex(search)
            links = None if compact else (_base(request), await link_token(caller))
            return StreamingResponse(_stream_body(kinds, flt, projection, links), media_type="application/json")

        db = _db()
        extra = {"title": _title_regex(search)} if search else None
        pages = [await getattr(db, SORTERS[kind])([], page, page_size, genre_filter=genre or None,
                                                  extra_filter=extra, projection=projection)
                 for kind, _ in kinds]
        out = {
            "total_count": sum(p["total_count"] for p in pages),
            "total_pages": max(1, *(p["total_pages"] for p in pages)),
            "databases_checked": sorted({i for p in pages for i in p["databases_checked"]}, reverse=True),
            "current_page": page,
        }
        for (_, key), p in zip(kinds, pages):
            out[key] = p[key]
        if not compact and any(out[key] for _, key in kinds):
            base, token = _base(request), await link_token(caller)
            for _, key in kinds:
                for doc in out[key]:
                    _enrich(doc, base, token)
        return out
    except Exception as e:
        return _error(request, e)


def _list_route(kinds):
    async def route(
        request: Request,
        page: int = Query(1, ge=1),
        page_size: int = Query(24, ge=0),
        search: str = Query("", max_length=100),
        genre: str = Query("", max_length=50),
        compact: bool = False,
        caller: Optional[dict] = Depends(require_session_or_token),
    ):
        return await _list(request, kinds, page, page_size, search, genre, compact, caller)
    return route


for _name, _kinds in LISTS.items():
    router.add_api_route(f"/{_name}", _list_route(_kinds), methods=["GET"], name=_name)


async def _files(request: Request, kind: str, tmdb_id: int, caller: Optional[dict], label: str, key: str):
    try:
        found = await _db().find_media_doc(kind, tmdb_id)
        if not found:
            return JSONResponse(status_code=404, content={"detail": f"{label} with tmdb_id {tmdb_id} not found"})
        doc = found[0]
        out = {"tmdb_id": doc.get("tmdb_id"), "title": doc.get("title"), key: doc.get(key) or []}
        return _enrich(out, _base(request), await link_token(caller))
    except Exception as e:
        return _error(request, e)


@router.get("/movie/{tmdb_id}/files")
async def movie_files(request: Request, tmdb_id: int, caller: Optional[dict] = Depends(require_session_or_token)):
    return await _files(request, "movie", tmdb_id, caller, "Movie", "telegram")


@router.get("/tv/{tmdb_id}/files")
async def tv_files(request: Request, tmdb_id: int, caller: Optional[dict] = Depends(require_session_or_token)):
    return await _files(request, "tv", tmdb_id, caller, "TV show", "seasons")
