"""HTTP authentication, browser session cookies, CSRF/Fetch Metadata, and admin guards for Mini App."""

from __future__ import annotations

from urllib.parse import urlsplit

from aiohttp import web

from config.settings import get_settings
from database.connection import session_scope
from services.miniapp_auth_service import (
    InitDataExpiredError,
    MiniAppUserContext,
    authenticate_miniapp_request,
)
from services.web_auth_service import (
    WEB_SESSION_COOKIE_NAME_DEV,
    WEB_SESSION_COOKIE_NAME_SECURE,
    WEB_SESSION_TTL_DAYS,
    authenticate_web_session_cookie,
    build_web_app_base_url,
    get_session_cookie_name,
)
from utils.http_rate_limiter import HttpRateLimiter, get_trusted_client_ip

_api_rate_limiter = HttpRateLimiter(rate_per_minute=120.0, burst=30)
_asset_rate_limiter = HttpRateLimiter(rate_per_minute=600.0, burst=150)
_auth_exchange_rate_limiter = HttpRateLimiter(rate_per_minute=10.0, burst=5)
_web_link_rate_limiter = HttpRateLimiter(rate_per_minute=6.0, burst=3)


def apply_api_security_headers(response: web.Response) -> web.Response:
    """Attach CORP, Fetch Metadata Vary, and no-store cache headers to API responses."""
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["Vary"] = "Sec-Fetch-Dest, Sec-Fetch-Mode, Sec-Fetch-Site"
    response.headers["Cache-Control"] = "no-store"
    return response


def _check_rate_limit(limiter: HttpRateLimiter, request: web.Request) -> web.Response | None:
    client_ip = get_trusted_client_ip(request)
    allowed, retry_after = limiter.check(client_ip)
    if not allowed:
        return apply_api_security_headers(
            web.json_response(
                {"ok": False, "error": "Too many requests"},
                status=429,
                headers={"Retry-After": str(retry_after)},
            )
        )
    return None


def check_miniapp_rate_limit(request: web.Request) -> web.Response | None:
    return _check_rate_limit(_api_rate_limiter, request)


def check_miniapp_asset_rate_limit(request: web.Request) -> web.Response | None:
    return _check_rate_limit(_asset_rate_limiter, request)


def check_web_auth_exchange_rate_limit(request: web.Request) -> web.Response | None:
    return _check_rate_limit(_auth_exchange_rate_limiter, request)


def check_web_link_rate_limit(request: web.Request) -> web.Response | None:
    return _check_rate_limit(_web_link_rate_limiter, request)


def _allow_local_http() -> bool:
    try:
        return bool(getattr(get_settings(), "ALLOW_LOCAL_HTTP", False))
    except Exception:
        return False


def is_local_http_request(request: web.Request) -> bool:
    host = (request.host or "").lower()
    return bool(
        _allow_local_http()
        and request.scheme == "http"
        and host.startswith(("localhost", "127.0.0.1"))
    )


def extract_web_session_cookie(request: web.Request) -> str | None:
    secure_cookie = request.cookies.get(WEB_SESSION_COOKIE_NAME_SECURE)
    if secure_cookie:
        return secure_cookie.strip()
    if is_local_http_request(request) or _allow_local_http():
        dev_cookie = request.cookies.get(WEB_SESSION_COOKIE_NAME_DEV)
        if dev_cookie:
            return dev_cookie.strip()
    return None


def set_web_session_cookie(
    response: web.Response,
    request: web.Request,
    raw_session: str,
) -> web.Response:
    is_local = is_local_http_request(request)
    response.set_cookie(
        get_session_cookie_name(allow_insecure_http=is_local),
        raw_session,
        max_age=WEB_SESSION_TTL_DAYS * 86400,
        path="/",
        httponly=True,
        secure=not is_local,
        samesite="Lax",
    )
    return response


def clear_web_session_cookie(
    response: web.Response,
    request: web.Request,
    *,
    include_clear_site_data: bool = False,
) -> web.Response:
    request.pop("_refresh_web_session_cookie", None)
    is_local = is_local_http_request(request)
    response.set_cookie(
        get_session_cookie_name(allow_insecure_http=is_local),
        "",
        max_age=0,
        path="/",
        httponly=True,
        secure=not is_local,
        samesite="Lax",
    )
    if include_clear_site_data and not is_local:
        response.headers["Clear-Site-Data"] = '"cookies", "storage"'
    return response


def _extract_origin_tuple(url: str) -> tuple[str, str] | None:
    parts = urlsplit(url.strip())
    if parts.scheme in {"http", "https"} and parts.netloc:
        return (parts.scheme.lower(), parts.netloc.lower())
    return None


def _allowed_browser_origins(request: web.Request) -> set[tuple[str, str]]:
    origins: set[tuple[str, str]] = set()
    try:
        settings = get_settings()
        domain = str(getattr(settings, "DOMAIN", "") or "").strip()
        allow_local = bool(getattr(settings, "ALLOW_LOCAL_HTTP", False))
    except Exception:
        domain = ""
        allow_local = False

    if domain:
        base_origin = _extract_origin_tuple(
            build_web_app_base_url(domain, allow_local_http=allow_local)
        )
        if base_origin is not None:
            origins.add(base_origin)
            origins.add(("https", base_origin[1]))
    if allow_local and request.host:
        origins.add((request.scheme.lower(), request.host.lower()))
    return origins


def check_browser_request_security(
    request: web.Request,
    *,
    require_csrf: bool,
) -> web.Response | None:
    """Enforce Fetch Metadata isolation and CSRF Origin/custom-header checks for browser requests."""
    sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        return apply_api_security_headers(
            web.json_response({"ok": False, "error": "Forbidden"}, status=403)
        )

    if require_csrf:
        if (request.headers.get("X-Requested-With") or "").strip().lower() != "fetch":
            return apply_api_security_headers(
                web.json_response({"ok": False, "error": "Forbidden"}, status=403)
            )
        origin_header = (request.headers.get("Origin") or "").strip()
        if not origin_header:
            origin_header = (request.headers.get("Referer") or "").strip()
        origin = _extract_origin_tuple(origin_header)
        if origin is None or origin not in _allowed_browser_origins(request):
            return apply_api_security_headers(
                web.json_response({"ok": False, "error": "Forbidden"}, status=403)
            )
    return None


def _extract_init_data(request: web.Request) -> str | None:
    init_data = (request.headers.get("X-Telegram-Init-Data") or "").strip()
    if not init_data:
        auth_header = (request.headers.get("Authorization") or "").strip()
        if auth_header.lower().startswith(("tma ", "bearer ")):
            init_data = auth_header.split(" ", 1)[1].strip()
        elif auth_header:
            init_data = auth_header
    return init_data or None


async def require_authenticated_user(
    request: web.Request,
    *,
    allow_web_session: bool = True,
) -> tuple[MiniAppUserContext | None, web.Response | None]:
    rate_err = check_miniapp_rate_limit(request)
    if rate_err is not None:
        return None, rate_err

    init_data = _extract_init_data(request)
    if init_data is not None:
        # Strict trust boundary: never fall back to a browser cookie if Telegram auth header is present.
        try:
            ctx = authenticate_miniapp_request(init_data, raise_on_expired=True)
        except InitDataExpiredError:
            return None, apply_api_security_headers(
                web.json_response(
                    {
                        "ok": False,
                        "error": "Сессия Telegram устарела. Переоткройте приложение.",
                        "code": "init_data_expired",
                    },
                    status=401,
                )
            )
        if ctx is None:
            return None, apply_api_security_headers(
                web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
            )
        return ctx, None

    if allow_web_session:
        sec_err = check_browser_request_security(
            request,
            require_csrf=request.method.upper() not in {"GET", "HEAD", "OPTIONS"},
        )
        if sec_err is not None:
            return None, sec_err

        raw_cookie = extract_web_session_cookie(request)
        if not raw_cookie:
            return None, apply_api_security_headers(
                web.json_response(
                    {"ok": False, "error": "Unauthorized", "code": "unauthorized"},
                    status=401,
                )
            )

        async with session_scope() as session:
            ctx = await authenticate_web_session_cookie(session, raw_cookie=raw_cookie)

        if ctx is None:
            resp = apply_api_security_headers(
                web.json_response(
                    {
                        "ok": False,
                        "error": "Сессия в браузере истекла. Получите новую ссылку для входа в Telegram-боте.",
                        "code": "web_session_expired",
                    },
                    status=401,
                )
            )
            clear_web_session_cookie(resp, request, include_clear_site_data=False)
            return None, resp

        if ctx.web_session_touched:
            request["_refresh_web_session_cookie"] = raw_cookie

        return ctx, None

    return None, apply_api_security_headers(
        web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    )


async def require_admin_user(
    request: web.Request,
) -> tuple[MiniAppUserContext | None, web.Response | None]:
    ctx, err_resp = await require_authenticated_user(request, allow_web_session=False)
    if err_resp is not None or ctx is None:
        return None, err_resp

    if ctx.auth_method != "telegram" or not ctx.is_admin:
        return None, apply_api_security_headers(
            web.json_response({"ok": False, "error": "Access denied"}, status=403)
        )

    return ctx, None
