"""Maintenance mode.

While it is on, the API serves admins only. Everyone else gets a 503 that carries the admin's
message, and the storefront shows its maintenance page. A few endpoints stay open because the site
needs them behind that page: admin sign-in, the maintenance status itself, public settings (the
page's logo and contact details), image files, payment webhooks for orders already placed, the
daily cron and health checks.

The storefront's own server renders pages for admins who browse the site during maintenance. It
calls the API without a session, so read-only requests that carry the shared proxy secret
(`x-anymob-render-key`) pass. Visitors never reach those renders: the storefront middleware sends
them to the maintenance page first, and its proxy strips the header from browser requests.
"""

import hmac
from time import monotonic

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from anymob.common import DB, config
from anymob.config import settings
from anymob.db import Session, now
from anymob.models import AuthSession, User

router = APIRouter(tags=["Maintenance"])

DEFAULT_MESSAGE = "We will be back shortly."
# How long each server instance trusts its last read of the setting. Saving the setting clears it
# at once on the instance that saved it; other instances catch up within this many seconds.
TTL_SECONDS = 5.0
RETRY_AFTER = "300"
RENDER_KEY = "x-anymob-render-key"

# Paths that answer everyone while maintenance is on (prefix match on the path).
OPEN_PATHS = (
    "/api/v1/maintenance",
    "/api/v1/settings/public",
    "/api/v1/payments/webhooks/",
    "/api/v1/internal/",
    # Every admin route checks for an admin itself; invitations are accepted before signing in.
    "/api/v1/admin/",
    "/api/v1/auth/",
)
# Within the open paths, still closed: new accounts.
CLOSED_PATHS = ("/api/v1/auth/register",)
# Open for reading only: image files (the maintenance page shows the logo).
READ_ONLY_PATHS = ("/api/v1/media/",)

_cache: dict = {"at": 0.0, "value": None}


async def state(db=None) -> dict:
    """`{"enabled": bool, "message": str}`, re-read at most every TTL_SECONDS.

    Inside a request, pass its session: with a pool of one connection (previews, tests), opening a
    second session while the request holds the first would wait forever."""
    if _cache["value"] is not None and monotonic() - _cache["at"] < TTL_SECONDS:
        return _cache["value"]
    if db is not None:
        stored = await config(db, "maintenance")
    else:
        async with Session() as fresh:
            stored = await config(fresh, "maintenance")
    remember(stored)
    return _cache["value"]


def forget() -> None:
    """Drops the cached setting (tests reset it between databases)."""
    _cache["value"] = None


def remember(stored: dict) -> None:
    """Applies a just-saved setting on this instance without waiting for the cache to expire."""
    message = (stored.get("message") or "").strip() or DEFAULT_MESSAGE
    _cache.update(at=monotonic(), value={"enabled": bool(stored.get("enabled")), "message": message})


class MaintenanceOn(Exception):
    """Raised where a request is refused because maintenance is on (e.g. a non-admin signing in)."""

    def __init__(self, message: str):
        self.message = message


def refusal(message: str, request: Request | None = None) -> JSONResponse:
    return JSONResponse(
        {
            "error": {
                "code": 503,
                "message": message,
                "maintenance": True,
                "requestId": getattr(getattr(request, "state", None), "request_id", "") if request else "",
            }
        },
        status_code=503,
        headers={"Retry-After": RETRY_AFTER},
    )


async def refuse_non_admin_sign_in(db, user) -> None:
    """New sessions are for admins only while maintenance is on."""
    if user.role == "admin":
        return
    current = await state(db)
    if current["enabled"]:
        raise MaintenanceOn(current["message"])


def _trusted_render(request: Request) -> bool:
    secret = settings().proxy_secret
    supplied = request.headers.get(RENDER_KEY, "")
    return bool(
        secret
        and supplied
        and request.method in {"GET", "HEAD"}
        and hmac.compare_digest(supplied.encode(), secret.encode())
    )


async def _session_kind(request: Request) -> str:
    """ "admin" for a live admin session, "expired" for a stale or revoked one, else "visitor".

    A stale session gets the usual 401 rather than the maintenance 503, so the browser refreshes it
    and retries: an admin whose 15-minute access token ran out must not see the maintenance page."""
    from anymob.security import decode_token

    bearer = request.headers.get("authorization", "")
    token = bearer[7:] if bearer.startswith("Bearer ") else request.cookies.get("anymob_access")
    if not token:
        return "visitor"
    try:
        claims = decode_token(token)
    except Exception:
        return "expired"
    async with Session() as db:
        auth = await db.get(AuthSession, claims["sid"])
        if not auth or auth.user_id != claims["sub"] or auth.revoked_at or auth.expires_at <= now():
            return "expired"
        user = await db.get(User, auth.user_id)
        admin = user and user.role == "admin" and user.status == "active" and auth.mfa_verified
        return "admin" if admin else "visitor"


def _open(request: Request) -> bool:
    path = request.url.path
    if request.method == "OPTIONS" or not path.startswith("/api/v1/"):
        return True
    if path.startswith(CLOSED_PATHS):
        return False
    if path.startswith(OPEN_PATHS):
        return True
    return request.method in {"GET", "HEAD"} and path.startswith(READ_ONLY_PATHS)


async def gate(request: Request, call_next):
    """HTTP middleware: answers 503 to everything but admins and the open paths."""
    if _open(request) or _trusted_render(request):
        return await call_next(request)
    current = await state()
    if not current["enabled"]:
        return await call_next(request)
    kind = await _session_kind(request)
    if kind == "admin":
        return await call_next(request)
    if kind == "expired":
        return JSONResponse({"error": {"code": 401, "message": "Session expired"}}, status_code=401)
    return refusal(current["message"], request)


@router.get("/maintenance")
async def maintenance_status(db: DB):
    """Whether the site is in maintenance, with what the maintenance page needs to show."""
    current = await state(db)
    general = await config(db, "general")
    return {
        **current,
        "siteName": general.get("siteName", "AnyMob"),
        "logo": general.get("logo", ""),
        "contactEmail": general.get("contactEmail", ""),
        "supportPhone": general.get("supportPhone", ""),
    }
