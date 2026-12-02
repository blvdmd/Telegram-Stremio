from typing import Optional

from fastapi import HTTPException, Request

from Backend.fastapi.security.credentials import is_authenticated
from Backend.fastapi.security.tokens import verify_token

INVALID_TOKEN = "Invalid or expired API token"


def _token(request: Request) -> Optional[str]:
    """Bearer header value (may be ""), else the `token` query parameter; other schemes are ignored."""
    scheme, _, value = request.headers.get("authorization", "").strip().partition(" ")
    if scheme.lower() == "bearer":
        return value.strip()
    return request.query_params.get("token") or None


#----- Q-AUTH = B: admin session or a valid API token. Returns the token data, or None for a session.
async def require_session_or_token(request: Request) -> Optional[dict]:
    # Without SessionMiddleware (tests) request.session raises; treat it as no session.
    if "session" in request.scope and is_authenticated(request):
        return None
    token = _token(request)
    if token is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if not token:
        raise HTTPException(status_code=401, detail=INVALID_TOKEN)
    data = await verify_token(token)
    if data.get("subscription_expired"):
        raise HTTPException(status_code=401, detail=INVALID_TOKEN)
    return data
