"""STR: Settings → Multi-Token Clients → Startup warm-up (Automatic or Full): one background warmer for the server bots."""
import asyncio
import random
import time

from fastapi import HTTPException
from pyrogram import raw
from pyrogram.errors import AuthBytesInvalid
from pyrogram.session import Auth, Session

from Backend.fork_ext import streaming
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER
from Backend.pyrofork.bot import multi_clients

KEY = "bot_warmup"
MODES = ("auto", "full")
DCS = (1, 2, 4, 5)
TICK = 30
START_TIMEOUT = 20
SHORT_FLOOD = 30
BACKOFF = (60, 300, 900)
JITTER = (1.0, 15.0)
CHANNEL_RETRY = 300

_task = None
#----- {client object: _Bot}; pruned each tick to the clients still in multi_clients
_state: dict = {}


class _Bot:
    def __init__(self):
        self.started = time.monotonic()
        self.resolved, self.logged = set(), set()
        self.channels_due = 0.0
        self.due, self.fails, self.gave_up = {}, {}, set()


def mode() -> str:
    v = SettingsManager.current().to_dict().get(KEY)
    return v if v in MODES else "auto"


def clean_payload(payload: dict) -> None:
    if KEY in payload and payload[KEY] not in MODES:
        raise HTTPException(status_code=400, detail=f"Unknown startup warm-up: {payload[KEY]}")


def manages(client) -> bool:
    """True when the Full warmer owns this client's sessions, so upstream's per-streamer prewarm is skipped."""
    return mode() == "full" and any(c is client for c in multi_clients.values())


def _channels() -> list:
    return [s for s in (str(c).strip() for c in SettingsManager.current().auth_channels) if s]


def _ready(client, channels: list) -> bool:
    st = _state.get(client)
    return st is not None and set(channels) <= st.resolved and all(dc in client.media_sessions for dc in DCS)


def status() -> dict:
    channels, bots = _channels(), list(multi_clients.values())
    return {
        "mode": mode(),
        "bots": len(bots),
        "bots_ready": sum(_ready(c, channels) for c in bots),
        "sessions": sum(dc in c.media_sessions for c in bots for dc in DCS),
        "retrying": sum(dc not in c.media_sessions for c in bots if c in _state for dc in _state[c].due),
    }


def _why(e: Exception) -> str:
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


async def _open(streamer, dc: int) -> bool:
    """Open a media session for `dc`; it is stored only if the DC is still free, else stopped. True if stored."""
    client = streamer.client
    test_mode = await client.storage.test_mode()
    home = dc == await client.storage.dc_id()
    auth_key = await client.storage.auth_key() if home else await Auth(client, dc, test_mode).create()
    session = Session(client, dc, auth_key, test_mode, is_media=True)
    session.no_updates, session.timeout, session.sleep_threshold = True, 30, 60
    stored = False
    try:
        # pyrogram's start() retries OSError forever
        await asyncio.wait_for(session.start(), START_TIMEOUT)
        for attempt in range(0 if home else 6):
            try:
                exported = await client.invoke(raw.functions.auth.ExportAuthorization(dc_id=dc), sleep_threshold=0)
                await session.send(raw.functions.auth.ImportAuthorization(id=exported.id, bytes=exported.bytes))
                break
            except AuthBytesInvalid:
                if attempt == 5:
                    raise
                await asyncio.sleep(0.5)
        async with streamer._session_lock:
            if dc not in client.media_sessions:
                client.media_sessions[dc] = session
                stored = True
    finally:
        if not stored:
            try:
                await session.stop()
            except Exception:
                pass  # a half-started session can fail to stop; nothing else holds it
    return stored


async def _warm_dc(index: int, streamer, dc: int, st: _Bot) -> None:
    try:
        try:
            await _open(streamer, dc)
        except Exception as e:
            wait = streaming.flood_wait(e)
            if wait is None or wait > SHORT_FLOOD:
                raise
            await asyncio.sleep(wait)
            await _open(streamer, dc)
    except Exception as e:
        wait = streaming.flood_wait(e)
        if wait is not None:
            delay = wait + random.uniform(*JITTER)
        else:
            st.fails[dc] = tries = st.fails.get(dc, 0) + 1
            if tries > len(BACKOFF):
                st.gave_up.add(dc)
                st.due.pop(dc, None)
                LOGGER.error("Warm-up: bot %s gave up on DC %s after %s tries: %s", index, dc, tries, _why(e))
                return
            delay = BACKOFF[tries - 1]
        st.due[dc] = time.monotonic() + delay
        LOGGER.warning("Warm-up: bot %s DC %s failed (%s); retrying in %.0f s", index, dc, _why(e), delay)
        return
    st.due.pop(dc, None)
    st.fails.pop(dc, None)


async def _warm_bot(index: int, streamer, st: _Bot) -> bool:
    """Work what is missing and due for one bot; True if anything changed."""
    client = streamer.client
    now = time.monotonic()
    channels = [c for c in _channels() if c not in st.resolved] if st.channels_due <= now else []
    dcs = [dc for dc in DCS if dc not in client.media_sessions and dc not in st.gave_up and st.due.get(dc, 0.0) <= now]
    if not channels and not dcs:
        return False
    was_ready, changed = _ready(client, _channels()), False

    for ch in channels:
        try:
            await client.resolve_peer(int(ch))
            st.resolved.add(ch)
            changed = True
        except Exception as e:
            st.channels_due = time.monotonic() + CHANNEL_RETRY
            if ch not in st.logged:
                st.logged.add(ch)
                LOGGER.warning("Warm-up: bot %s could not resolve channel %s (%s); retrying every %s s",
                               index, ch, _why(e), CHANNEL_RETRY)

    for dc in dcs:
        if mode() != "full":
            break
        if dc not in client.media_sessions:
            await _warm_dc(index, streamer, dc, st)
            changed = True

    all_channels = _channels()
    if not was_ready and _ready(client, all_channels):
        LOGGER.info("Warm-up: bot %s ready: %s/%s channels resolved, DCs %s open, %.1f s", index, len(all_channels),
                    len(all_channels), ",".join(map(str, DCS)), time.monotonic() - st.started)
    return changed


async def tick() -> None:
    live = set(multi_clients.values())
    for client in [c for c in _state if c not in live]:
        del _state[client]
    if mode() != "full":
        _state.clear()  # a later switch to Full starts with fresh give-ups and backoffs
        return

    from Backend.fastapi.routes.stream_routes import _get_streamer
    changed = False
    for index, client in sorted(multi_clients.items()):
        if mode() != "full":
            break
        if multi_clients.get(index) is not client:
            continue
        st = _state.setdefault(client, _Bot())
        changed = await _warm_bot(index, _get_streamer(client, index), st) or changed
    if changed:
        s = status()
        LOGGER.info("Warm-up: %s of %s bots warm, %s DC sessions open, %s retrying",
                    s["bots_ready"], s["bots"], s["sessions"], s["retrying"])


async def _loop() -> None:
    while True:
        try:
            await tick()
        except Exception as e:
            LOGGER.warning("Warm-up tick failed: %s", _why(e))
        await asyncio.sleep(TICK)


def start() -> asyncio.Task:
    """Started once at boot, after warm_streamers(); a tick only works in Full mode, so a mode switch needs no restart."""
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop())
    return _task
