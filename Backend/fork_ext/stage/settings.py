import os
import re
from typing import Callable

from fastapi import HTTPException

from Backend.fork_ext import completeness, edit_tab, players, streaming, warmup, webdav
from Backend.fork_ext.stage import service
from Backend.helper.settings_manager import SettingsManager

ENV_KEYS = {"stage_channel": "STAGE_CHANNEL", "stage_delete_after_copy": "STAGE_DELETE_AFTER_COPY"}


def _locked(key: str) -> bool:
    return bool((os.getenv(ENV_KEYS[key]) or "").strip())


#----- STG-01 / T2: called by upstream's update_settings_api after its own channel checks.
#----- Returns the stage id for the STAGE overlap group ("" while STAGE_CHANNEL locks it).
def clean_payload(payload: dict, validate_channel_id: Callable[[str, str], str]) -> str:
    for key in ENV_KEYS:
        if _locked(key):
            payload.pop(key, None)

    if "stage_channel" in payload:
        payload["stage_channel"] = validate_channel_id(payload["stage_channel"] or "", "stage channel")
    if "stage_delete_after_copy" in payload:
        payload["stage_delete_after_copy"] = service._truthy(payload["stage_delete_after_copy"])

    current = SettingsManager.current()
    if "stage_target_channel" in payload:
        target = str(payload["stage_target_channel"] or "").strip()
        auth = payload["auth_channels"] if "auth_channels" in payload else current.auth_channels
        if target and target not in [str(c).strip() for c in auth]:
            raise HTTPException(status_code=400, detail=f"Stage target channel {target} is not an AUTH channel")
        payload["stage_target_channel"] = target

    players.clean_payload(payload)
    webdav.clean_payload(payload)
    streaming.clean_payload(payload)
    warmup.clean_payload(payload)
    completeness.clean_payload(payload)
    edit_tab.clean_payload(payload)

    if _locked("stage_channel"):
        return ""
    if "stage_channel" in payload:
        return payload["stage_channel"]
    return str(current.to_dict().get("stage_channel") or "").strip()


def _title(channel: str) -> str:
    """Cached get_chat title, then upstream's channel_titles, then the id."""
    if re.fullmatch(r"-100\d+", channel) and service._titles.get(int(channel)):
        return service._titles[int(channel)]
    return SettingsManager.current().channel_titles.get(channel) or channel


def status_view() -> dict:
    enabled, reason = service.stage_status()
    cfg = service.config()
    return {
        "enabled": enabled,
        "reason": reason,
        "channel": cfg["channel"],
        "title": _title(cfg["channel"]) if cfg["channel"] else "",
        "target": str(SettingsManager.current().to_dict().get("stage_target_channel") or "").strip(),
        "delete_after_copy": cfg["delete_after_copy"],
        "locked": {"channel": _locked("stage_channel"), "delete_after_copy": _locked("stage_delete_after_copy")},
        "auth": [{"id": ch, "title": _title(ch)} for ch in cfg["auth"]],
    }
