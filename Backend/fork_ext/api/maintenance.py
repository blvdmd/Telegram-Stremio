import asyncio
import json
from typing import List, Optional

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from Backend.fork_ext.api.auth import require_session_or_token
from Backend.fork_ext.ops.service import maintenance
from Backend.fork_ext.scan.plan import build_scan_plan
from Backend.fork_ext.stage.service import check_access, config, stage_status
from Backend.logger import LOGGER
from Backend.pyrofork.bot import StreamBot

NOT_CONNECTED = {"success": False, "error": "Bot is not connected. Please wait for bot to start."}

#----- ★ /api/maintenance/* (MNT-16), adapter over fork_ext.ops.service
router = APIRouter(prefix="/api/maintenance", tags=["Maintenance"], dependencies=[Depends(require_session_or_token)])


class TidyRequest(BaseModel):
    target: str = "both"


class ScanRequest(BaseModel):
    channels: Optional[List[str]] = None
    mode: str = "date"
    date_preset: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    limit: Optional[int] = None


async def _title(ch: str, connected: bool) -> str:
    if not connected:
        return ch
    try:
        chat = await StreamBot.get_chat(int(ch) if ch.lstrip("-").isdigit() else ch)
        return chat.title or ch
    except Exception as e:
        LOGGER.warning(f"[Maintenance] Could not resolve channel {ch}: {e}")
        return ch


#----- MNT-17: AUTH channels in Settings order, then the stage channel when it is on
@router.get("/channels")
async def get_channels():
    connected = bool(StreamBot.is_connected)
    if connected:
        await check_access(StreamBot, recheck=True)
    cfg = config()
    ids = list(cfg["auth"]) + ([cfg["channel"]] if stage_status()[0] else [])
    names = await asyncio.gather(*(_title(ch, connected) for ch in ids))
    channels = [{"id": ch, "name": name} for ch, name in zip(ids, names)]
    if len(ids) > len(cfg["auth"]):
        channels[-1] = {**channels[-1], "name": f"{channels[-1]['name']} (Stage)", "stage": True}
    return {"channels": channels, "count": len(channels)}


@router.get("/status")
async def get_status():
    return maintenance.status()


@router.get("/status/stream")
async def stream_status():
    async def events():
        async for status in maintenance.subscribe():
            yield f"data: {json.dumps(status)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/tidy")
async def start_tidy(body: Optional[TidyRequest] = None):
    if not StreamBot.is_connected:
        return NOT_CONNECTED
    return await maintenance.start_tidy(StreamBot, body.target if body else "both")


@router.post("/scan")
async def start_scan(body: Optional[ScanRequest] = None):
    if not StreamBot.is_connected:
        return NOT_CONNECTED
    body = body or ScanRequest()
    plan = build_scan_plan(body.channels, body.mode, body.date_preset, body.start_date, body.end_date, body.limit)
    if isinstance(plan, str):
        return {"success": False, "error": plan}
    return await maintenance.start_scan(StreamBot, plan)


@router.post("/cancel")
async def cancel():
    return await maintenance.cancel()


@router.post("/reset")
async def reset():
    return await maintenance.reset()
