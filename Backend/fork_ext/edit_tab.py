"""EDT: Settings → Library Display → Open titles on: the Edit-page tab a title opens on (Details by default)."""
from fastapi import HTTPException

from Backend.helper.settings_manager import SettingsManager

KEY = "edit_open_tab"
TABS = ("details", "content")


def open_tab() -> str:
    v = SettingsManager.current().to_dict().get(KEY)
    return v if v in TABS else "details"


def clean_payload(payload: dict) -> None:
    if KEY in payload and payload[KEY] not in TABS:
        raise HTTPException(status_code=400, detail=f"Unknown Edit page tab: {payload[KEY]}")
