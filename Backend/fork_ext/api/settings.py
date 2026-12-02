from fastapi import APIRouter, Depends

from Backend.fastapi.security.credentials import require_auth
from Backend.fork_ext import players
from Backend.fork_ext.stage.service import check_access
from Backend.fork_ext.stage.settings import status_view
from Backend.pyrofork.bot import StreamBot

#----- Settings page data for the fork cards (STG-01, PLAY-07); admin session only
router = APIRouter(tags=["Fork settings"], dependencies=[Depends(require_auth)])


@router.get("/api/stage/status")
async def stage_status():
    if StreamBot.is_connected:
        await check_access(StreamBot, recheck=True)
    return status_view()


@router.get("/api/external-players")
async def external_players():
    return {"players": players.players()}
