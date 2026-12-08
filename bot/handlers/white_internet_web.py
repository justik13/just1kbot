"""HTTP subscription feed endpoint for legacy White Internet (/sub/wl/{token}) links."""

from __future__ import annotations

import logging
import os

from aiohttp import web

from bot.handlers.vless_web import serve_unified_subscription_feed, vless_report_handler
from config.constants import (
    DEFAULT_WHITE_INTERNET_SUB_PATH_PREFIX,
    WHITE_INTERNET_SUB_PATH_PREFIX,
)

logger = logging.getLogger(__name__)


async def white_internet_subscription_feed_handler(request: web.Request) -> web.Response:
    """Serve unified no-store Base64 subscription feed for legacy /sub/wl/{token} links."""
    return await serve_unified_subscription_feed(request, token_source="white_internet")


PING_HEADERS = {
    "Cache-Control": "no-store,no-cache,must-revalidate",
    "Pragma": "no-cache",
    "Content-Type": "text/plain;charset=utf-8",
}


async def white_internet_ping_handler(_request: web.Request) -> web.Response:
    """Lightweight synthetic healthcheck endpoint for subscription proxy verification."""
    return web.Response(
        status=200,
        text="pong",
        headers=PING_HEADERS,
    )


def setup_white_internet_web_routes(app: web.Application) -> None:
    """Register White Internet HTTP subscription feed routes with support for custom prefixes."""
    sub_prefix = (
        os.getenv("WHITE_INTERNET_SUB_PATH_PREFIX") or WHITE_INTERNET_SUB_PATH_PREFIX
    ).strip().rstrip("/")
    if not sub_prefix.startswith("/"):
        sub_prefix = f"/{sub_prefix}"
    app.router.add_get(f"{sub_prefix}/ping", white_internet_ping_handler)
    app.router.add_get(f"{sub_prefix}/{{token}}", white_internet_subscription_feed_handler)
    app.router.add_post(f"{sub_prefix}/{{token}}/report", vless_report_handler)
    if sub_prefix != DEFAULT_WHITE_INTERNET_SUB_PATH_PREFIX:
        app.router.add_get(f"{DEFAULT_WHITE_INTERNET_SUB_PATH_PREFIX}/ping", white_internet_ping_handler)
        app.router.add_get(f"{DEFAULT_WHITE_INTERNET_SUB_PATH_PREFIX}/{{token}}", white_internet_subscription_feed_handler)
        app.router.add_post(f"{DEFAULT_WHITE_INTERNET_SUB_PATH_PREFIX}/{{token}}/report", vless_report_handler)
    logger.info(
        "White Internet subscription feed routes registered: %s/{token}, %s/{token}/report, %s/ping",
        sub_prefix,
        sub_prefix,
        sub_prefix,
    )
