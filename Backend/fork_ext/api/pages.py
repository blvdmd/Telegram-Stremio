from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from Backend.fastapi.security.credentials import require_auth

#----- PLAY-01, PLAY-03: the fork's /play URLs (★ api-contracts §5) redirect to upstream's Media pages; no auth here, the targets enforce it
router = APIRouter(tags=["Fork pages"])


def _media_type(value: str) -> str:
    return value if value in ("movie", "tv") else "movie"


@router.get("/play")
async def play(media_type: str = "movie"):
    return RedirectResponse(f"/media/manage?media_type={_media_type(media_type)}")


@router.get("/play/files")
async def play_files(tmdb_id: int, db_index: int, media_type: str):
    query = urlencode({"tmdb_id": tmdb_id, "db_index": db_index, "media_type": _media_type(media_type)})
    return RedirectResponse(f"/media/edit?{query}")


#----- FILES-01..13: unsorted files browser (admin login, as /media/*)
@router.get("/files")
async def files_page(request: Request, _: bool = Depends(require_auth)):
    # A module-level import cycles: template_routes imports fork_ext.api.links.
    from Backend.fastapi.routes.template_routes import _base_context, get_current_user, templates
    ctx = _base_context(request)
    ctx["current_user"] = get_current_user(request)
    return templates.TemplateResponse("fork_ext/files.html", ctx)
