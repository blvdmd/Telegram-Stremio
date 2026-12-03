from fastapi import APIRouter, Depends

from Backend.fastapi.routes.stream_routes import get_parallel_prefetch
from Backend.fastapi.security.credentials import require_auth
from Backend.fork_ext import players, streaming, warmup
from Backend.fork_ext.stage.service import check_access
from Backend.fork_ext.stage.settings import status_view
from Backend.pyrofork.bot import StreamBot, multi_clients

#----- Settings page data for the fork cards (STG-01, PLAY-07, STR); admin session only
router = APIRouter(tags=["Fork settings"], dependencies=[Depends(require_auth)])


@router.get("/api/stage/status")
async def stage_status():
    if StreamBot.is_connected:
        await check_access(StreamBot, recheck=True)
    return status_view()


@router.get("/api/external-players")
async def external_players():
    return {"players": players.players()}


@router.get("/api/streaming/status")
async def streaming_status():
    return {"bots": len(multi_clients), "auto": get_parallel_prefetch(len(multi_clients) - 1)[0],
            "stream_bots": streaming.stream_bots(), "warmup": warmup.status()}
