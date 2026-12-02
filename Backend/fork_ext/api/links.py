import secrets
import string
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from Backend.config import Telegram
from Backend.fastapi.security.tokens import verify_token
from Backend.logger import LOGGER

AUTO_ID = "fork_ext:link_token"
AUTO_NAME = "Stream links (auto-created)"
ALPHABET = string.ascii_letters + string.digits
OLDEST = datetime.min


def _db():
    from Backend import db
    return db


def _owner_id() -> Optional[int]:
    return Telegram.OWNER_ID or None


def _created(token: dict) -> datetime:
    value = token.get("created_at")
    if not isinstance(value, datetime):
        return OLDEST
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


async def _usable(token: dict) -> bool:
    try:
        data = await verify_token(token["token"])
    except HTTPException as e:
        if e.status_code != 401:
            raise
        return False  # vanished between the list and the check
    except (AttributeError, TypeError, ValueError) as e:
        LOGGER.warning(f"[Links] Skipping malformed API token {token.get('_id')}: {type(e).__name__}")
        return False
    return not data.get("subscription_expired") and not data.get("limit_exceeded")


async def _create_auto() -> str:
    now = datetime.now(timezone.utc)
    doc = {
        "name": AUTO_NAME,
        "token": "".join(secrets.choice(ALPHABET) for _ in range(32)),
        "user_id": _owner_id(),
        "is_admin": True,
        "subscription_exempt": True,
        "expires_at": None,
        "created_at": now.replace(tzinfo=None),
        "limits": {"daily_limit_gb": 0, "monthly_limit_gb": 0},
        "usage": {
            "total_bytes": 0,
            "daily": {"date": now.strftime("%Y-%m-%d"), "bytes": 0},
            "monthly": {"month": now.strftime("%Y-%m"), "bytes": 0},
        },
        "auto_created": True,
    }
    collection = _db().dbs["tracking"]["api_tokens"]
    try:
        stored = await collection.find_one_and_update(
            {"_id": AUTO_ID}, {"$setOnInsert": doc}, upsert=True, return_document=ReturnDocument.AFTER
        )
    except DuplicateKeyError:
        stored = await collection.find_one({"_id": AUTO_ID})
    return stored["token"]


async def _renew_auto() -> Optional[str]:
    stored = await _db().dbs["tracking"]["api_tokens"].find_one_and_update(
        {"_id": AUTO_ID},
        {"$set": {
            "expires_at": None, "subscription_exempt": True, "is_admin": True,
            "limits": {"daily_limit_gb": 0, "monthly_limit_gb": 0},
        }},
        return_document=ReturnDocument.AFTER,
    )
    return stored["token"] if stored else None


#----- Decision log §6: which token goes into streaming_url. Compute once per request, never per item.
async def link_token(caller: Optional[dict]) -> Optional[str]:
    """`caller` is what require_session_or_token returned: token data, or None for an admin session."""
    if caller is not None:
        return caller["token"]
    tokens = await _db().get_all_api_tokens()
    if not tokens:
        return await _create_auto()
    owner = _owner_id()
    tokens.sort(key=lambda t: (not (owner and _db()._is_owner(t.get("user_id"))), _created(t)))
    for token in tokens:
        if isinstance(token.get("token"), str) and await _usable(token):
            return token["token"]
    if any(t.get("_id") == AUTO_ID for t in tokens):
        return await _renew_auto()
    return None
