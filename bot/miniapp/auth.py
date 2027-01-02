"""HTTP authentication, admin authorization, and rate-limit guards for Mini App."""

from __future__ import annotations

import hashlib
import hmac
from http.cookies import SimpleCookie
import logging
import time

from aiohttp import web

from config.settings import get_settings
from services.miniapp_auth_service import (
    DEFAULT_INIT_DATA_MAX_AGE_SECONDS,
    InitDataExpiredError,
    MiniAppUserContext,
    authenticate_miniapp_request,
)
from utils.admin import is_admin
from utils.http_rate_limiter import HttpRateLimiter, get_trusted_client_ip

logger = logging.getLogger(__name__)

ADMIN_ASSETS_COOKIE_NAME = "j1k_admin_assets"
ADMIN_ASSETS_COOKIE_PATH = "/app/assets/"

# Users in RF often share exit_node / CGNAT IPs, so keep the pre-auth IP cap generous
# and enforce tighter limits per authenticated Telegram user (with higher headroom for admins).
_api_rate_limiter = HttpRateLimiter(rate_per_minute=600.0, burst=120, max_entries=2000)
_user_api_rate_limiter = HttpRateLimiter(rate_per_minute=120.0, burst=40, max_entries=5000)
_admin_api_rate_limiter = HttpRateLimiter(rate_per_minute=300.0, burst=80, max_entries=500)
_asset_rate_limiter = HttpRateLimiter(rate_per_minute=600.0, burst=150, max_entries=2000)


def _check_rate_limit(limiter: HttpRateLimiter, request: web.Request) -> web.Response | None:
    client_ip = get_trusted_client_ip(request)
    allowed, retry_after = limiter.check(client_ip)
    if not allowed:
        return web.json_response(
            {"ok": False, "error": "Too many requests"},
            status=429,
            headers={"Retry-After": str(retry_after)},
        )
    return None


def check_miniapp_rate_limit(request: web.Request) -> web.Response | None:
    return _check_rate_limit(_api_rate_limiter, request)


def check_miniapp_asset_rate_limit(request: web.Request) -> web.Response | None:
    return _check_rate_limit(_asset_rate_limiter, request)


def _extract_init_data(request: web.Request) -> str | None:
    init_data = request.headers.get("X-Telegram-Init-Data")
    if not init_data:
        auth_header = (request.headers.get("Authorization") or "").strip()
        if auth_header.lower().startswith(("tma ", "bearer ")):
            init_data = auth_header.split(" ", 1)[1].strip()
        elif auth_header:
            init_data = auth_header
    return init_data


def require_authenticated_user(
    request: web.Request,
) -> tuple[MiniAppUserContext | None, web.Response | None]:
    rate_err = check_miniapp_rate_limit(request)
    if rate_err is not None:
        return None, rate_err

    try:
        ctx = authenticate_miniapp_request(
            _extract_init_data(request),
            raise_on_expired=True,
        )
    except InitDataExpiredError:
        return None, web.json_response(
            {
                "ok": False,
                "error": "Сессия Telegram устарела. Переоткройте приложение.",
                "code": "init_data_expired",
            },
            status=401,
        )
    if ctx is None:
        return None, web.json_response(
            {"ok": False, "error": "Unauthorized"},
            status=401,
        )
    user_limiter = _admin_api_rate_limiter if ctx.is_admin else _user_api_rate_limiter
    allowed, retry_after = user_limiter.check(str(ctx.telegram_id))
    if not allowed:
        return None, web.json_response(
            {"ok": False, "error": "Too many requests"},
            status=429,
            headers={"Retry-After": str(retry_after)},
        )
    return ctx, None


async def require_admin_user(
    request: web.Request,
) -> tuple[MiniAppUserContext | None, web.Response | None]:
    ctx, err_resp = require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return None, err_resp

    if not ctx.is_admin:
        logger.warning(
            "Mini App admin access denied: telegram_id=%s path=%s",
            ctx.telegram_id,
            request.path,
        )
        return None, web.json_response(
            {"ok": False, "error": "Access denied"},
            status=403,
        )

    return ctx, None


def _is_https_request(request: web.Request) -> bool:
    if request.secure:
        return True
    xfp = (request.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
    return xfp == "https"


def _sign_admin_assets_token(telegram_id: int, exp: int, bot_token: str) -> str:
    payload = f"{int(telegram_id)}.{int(exp)}"
    sig = hmac.new(
        bot_token.encode("utf-8"),
        f"j1k_admin_assets:v1:{payload}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return f"{payload}.{sig}"


def _emit_admin_assets_cookie(
    response: web.StreamResponse,
    value: str,
    *,
    max_age: int,
    is_https: bool,
    clear: bool = False,
) -> None:
    """Emit admin assets Set-Cookie header with CHIPS Partitioned attribute on HTTPS."""
    cookie: SimpleCookie = SimpleCookie()
    cookie[ADMIN_ASSETS_COOKIE_NAME] = value
    morsel = cookie[ADMIN_ASSETS_COOKIE_NAME]
    morsel["path"] = ADMIN_ASSETS_COOKIE_PATH
    morsel["httponly"] = True
    morsel["max-age"] = "0" if clear else str(max_age)
    if clear:
        morsel["expires"] = "Thu, 01 Jan 1970 00:00:00 GMT"
    if is_https:
        morsel["secure"] = True
        morsel["samesite"] = "None"
    else:
        morsel["samesite"] = "Lax"
    header_val = morsel.OutputString()
    if is_https:
        # Python 3.12's http.cookies.Morsel rejects "partitioned" as a reserved key;
        # append CHIPS Partitioned directly so cross-site Telegram WebViews keep the cookie.
        header_val = f"{header_val}; Partitioned"
    response.headers.add("Set-Cookie", header_val)


def set_admin_assets_cookie(
    response: web.StreamResponse,
    request: web.Request,
    telegram_id: int,
    *,
    auth_date: int | None = None,
) -> None:
    """Issue an HttpOnly HMAC cookie matching initData lifetime for admin-only JS assets."""
    bot_token = get_settings().BOT_TOKEN
    if not bot_token:
        return
    now_ts = int(time.time())
    exp = (
        int(auth_date) + DEFAULT_INIT_DATA_MAX_AGE_SECONDS
        if auth_date is not None
        else now_ts + DEFAULT_INIT_DATA_MAX_AGE_SECONDS
    )
    if exp < now_ts:
        return
    if exp == now_ts:
        exp = now_ts + 1
    max_age = exp - now_ts
    token = _sign_admin_assets_token(telegram_id, exp, bot_token)
    _emit_admin_assets_cookie(
        response,
        token,
        max_age=max_age,
        is_https=_is_https_request(request),
    )


def clear_admin_assets_cookie(response: web.StreamResponse, request: web.Request) -> None:
    """Clear the admin JS asset cookie for non-admin sessions.

    Note: the cookie is scoped to Path=/app/assets/, so browsers will NOT send it
    back to /api/app/me — always emit the clearing Set-Cookie header so demoted
    admins drop any previously stored cookie.
    """
    _emit_admin_assets_cookie(
        response,
        "",
        max_age=0,
        is_https=_is_https_request(request),
        clear=True,
    )


def has_valid_admin_assets_cookie(request: web.Request) -> bool:
    """Verify signed admin JS asset cookie against current BOT_TOKEN and ADMIN_IDS."""
    raw = request.cookies.get(ADMIN_ASSETS_COOKIE_NAME) or ""
    parts = raw.split(".")
    if len(parts) != 3:
        return False
    tid_raw, exp_raw, sig = parts
    if (
        not (tid_raw.isascii() and tid_raw.isdigit())
        or not (exp_raw.isascii() and exp_raw.isdigit())
        or not sig
    ):
        return False
    tid = int(tid_raw)
    exp = int(exp_raw)
    if exp <= int(time.time()):
        return False
    bot_token = get_settings().BOT_TOKEN
    if not bot_token:
        return False
    expected = _sign_admin_assets_token(tid, exp, bot_token).rsplit(".", 1)[1]
    if not hmac.compare_digest(sig.encode("utf-8"), expected.encode("utf-8")):
        return False
    return bool(is_admin(tid))
