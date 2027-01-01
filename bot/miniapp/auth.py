"""HTTP authentication, admin authorization, and rate-limit guards for Mini App."""

from __future__ import annotations

import logging

from aiohttp import web

from services.miniapp_auth_service import (
    InitDataExpiredError,
    MiniAppUserContext,
    authenticate_miniapp_request,
)
from utils.http_rate_limiter import HttpRateLimiter, get_trusted_client_ip

logger = logging.getLogger(__name__)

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
