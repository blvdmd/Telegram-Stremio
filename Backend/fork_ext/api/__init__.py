from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from Backend.fork_ext.api.catalog import router as catalog_router
from Backend.fork_ext.api.completeness import router as completeness_router
from Backend.fork_ext.api.file_fix import router as file_fix_router
from Backend.fork_ext.api.maintenance import router as maintenance_router
from Backend.fork_ext.api.pages import router as pages_router
from Backend.fork_ext.api.settings import router as settings_router
from Backend.fork_ext.api.unsorted import router as unsorted_router
from Backend.fork_ext.stage import check_access
from Backend.fork_ext.unsorted.repo import get_unsorted_repo
from Backend.helper.exceptions import FileNotFound

#----- Aggregate router for all fork routes
router = APIRouter()
router.include_router(maintenance_router)
router.include_router(unsorted_router)
router.include_router(catalog_router)
router.include_router(settings_router)
router.include_router(pages_router)
router.include_router(completeness_router)
router.include_router(file_fix_router)


#----- Deleted or media-less message behind a stream id (raised before any bytes are sent)
async def file_not_found_handler(request: Request, exc: FileNotFound) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": "No streamable file found in message"})


#----- The DB is connected before the web server starts (Backend/__main__.py)
async def ensure_unsorted_indexes() -> None:
    await get_unsorted_repo().ensure_indexes()


#----- StreamBot is started before the web server (Backend/__main__.py)
async def check_stage_access() -> None:
    from Backend.pyrofork.bot import StreamBot
    await check_access(StreamBot)


#----- Single entry point called once at the end of Backend/fastapi/main.py
def register(app: FastAPI) -> None:
    app.add_exception_handler(FileNotFound, file_not_found_handler)
    app.add_event_handler("startup", ensure_unsorted_indexes)
    app.add_event_handler("startup", check_stage_access)
    app.include_router(router)
