from fastapi import HTTPException

from Backend.helper.settings_manager import SettingsManager

#----- PLAY-07: external players; templates take {url}, {url_enc} (encodeURIComponent) and {url_b64} (base64url, no padding)
PLAYERS = (
    {"id": "vlc", "name": "VLC", "platform": "iOS, Android", "template": "vlc://{url}"},
    {"id": "infuse", "name": "Infuse", "platform": "iOS, tvOS, macOS", "template": "infuse://x-callback-url/play?url={url_enc}"},
    {"id": "iina", "name": "IINA", "platform": "macOS", "template": "iina://weblink?url={url_enc}"},
    {"id": "mpv", "name": "mpv", "platform": "desktop, needs mpv-handler", "template": "mpv-handler://play/{url_b64}/"},
    {"id": "potplayer", "name": "PotPlayer", "platform": "Windows", "template": "potplayer://{url}"},
    {"id": "mxplayer", "name": "MX Player", "platform": "Android",
     "template": "intent:{url}#Intent;package=com.mxtech.videoplayer.ad;type=video/*;end"},
    {"id": "outplayer", "name": "Outplayer", "platform": "iOS", "template": "outplayer://{url}"},
    {"id": "nplayer", "name": "nPlayer", "platform": "iOS, Android", "template": "nplayer-{url}"},
)
KEY = "external_players"


def enabled_ids() -> list:
    """Stored ids of enabled players; a missing key means none (user decision)."""
    return list(SettingsManager.current().to_dict().get(KEY) or [])


def players() -> list:
    enabled = set(enabled_ids())
    return [{**p, "enabled": p["id"] in enabled} for p in PLAYERS]


def clean_payload(payload: dict) -> None:
    """Validate `external_players` in place; a payload without it keeps the stored list."""
    if KEY not in payload:
        return
    if not isinstance(payload[KEY], list):
        raise HTTPException(status_code=400, detail=f"'{KEY}' must be a list.")
    known = {p["id"] for p in PLAYERS}
    ids = [str(v).strip() for v in payload[KEY]]
    for pid in ids:
        if pid not in known:
            raise HTTPException(status_code=400, detail=f"Unknown external player: {pid}")
    payload[KEY] = list(dict.fromkeys(ids))
