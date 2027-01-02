"""HTTP router and safe static asset serving for modular Mini App frontend."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
import re

from aiohttp import web

from bot.miniapp.admin_nodes_handlers import (
    api_admin_incy_get_handler,
    api_admin_incy_put_handler,
    api_admin_nodes_add_handler,
    api_admin_nodes_check_handler,
    api_admin_nodes_delete_handler,
    api_admin_nodes_lifecycle_handler,
    api_admin_nodes_list_handler,
    api_admin_nodes_patch_handler,
    api_admin_nodes_refresh_handler,
    api_admin_nodes_toggle_handler,
    api_admin_subscription_order_get_handler,
    api_admin_subscription_order_put_handler,
)
from bot.miniapp.admin_ops_handlers import (
    api_admin_audit_logs_handler,
    api_admin_broadcast_cancel_handler,
    api_admin_broadcast_preview_handler,
    api_admin_broadcast_start_handler,
    api_admin_broadcasts_list_handler,
    api_admin_finances_handler,
    api_admin_mass_bonus_handler,
    api_admin_mass_extend_handler,
    api_admin_ny_event_details_handler,
    api_admin_ny_event_post_handler,
    api_admin_order_ack_review_handler,
    api_admin_overview_handler,
    api_admin_payments_maintenance_get_handler,
    api_admin_payments_maintenance_post_handler,
    api_admin_promo_discount_post_handler,
    api_admin_servers_incidents_handler,
    api_admin_servers_status_config_get_handler,
    api_admin_servers_status_config_put_handler,
)
from bot.miniapp.admin_user_adjust_handlers import api_admin_user_adjust_handler
from bot.miniapp.admin_users_handlers import (
    api_admin_user_details_handler,
    api_admin_user_device_delete_handler,
    api_admin_user_devices_reset_handler,
    api_admin_user_message_handler,
    api_admin_user_token_rotate_handler,
    api_admin_users_handler,
)
from bot.miniapp.auth import (
    check_miniapp_asset_rate_limit,
    check_miniapp_rate_limit,
    has_valid_admin_assets_cookie,
)
from services.guides_content import GUIDES_DATA_PATH
from bot.miniapp.handlers_user import (
    api_me_handler,
    api_user_auto_renew_handler,
    api_user_dashboard_handler,
    api_user_device_delete_handler,
    api_user_device_priority_handler,
    api_user_device_std_priority_handler,
    api_user_devices_reset_handler,
    api_user_ny_event_friend_pass_handler,
    api_user_ny_event_open_box_handler,
    api_user_ny_event_view_handler,
    api_user_order_check_handler,
    api_user_servers_status_handler,
    api_user_standard_checkout_handler,
    api_user_standard_downgrade_cancel_handler,
    api_user_standard_downgrade_handler,
    api_user_standard_quote_handler,
    api_user_topup_handler,
    api_user_wi_checkout_handler,
    api_user_wi_downgrade_cancel_handler,
    api_user_wi_downgrade_handler,
)

logger = logging.getLogger(__name__)

FRONTEND_DIR = (Path(__file__).resolve().parents[2] / "frontend" / "miniapp").resolve()
GUIDES_ASSETS_DIR = (Path(__file__).resolve().parents[2] / "bot" / "templates" / "vless_landing" / "assets").resolve()

_MIME_TYPES = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".mp4": "video/mp4",
}

_NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}

_ASSET_CACHE_HEADERS = {
    "Cache-Control": "no-cache, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}

_IMMUTABLE_ASSET_HEADERS = {
    "Cache-Control": "public, max-age=31536000, immutable",
}

_ADMIN_ONLY_JS_ASSETS = frozenset({
    "js/admin_labels.js",
    "js/views/admin_broadcasts.js",
    "js/views/admin_finances.js",
    "js/views/admin_overview.js",
    "js/views/admin_status.js",
    "js/views/admin_subscription_bi_presets.js",
    "js/views/admin_subscription_modals.js",
    "js/views/admin_subscription_order.js",
    "js/views/admin_users.js",
    "js/views/node_detail.js",
    "js/views/nodes.js",
    "js/views/subscription_settings.js",
    "js/views/user_detail.js",
    "js/views/user_detail_actions.js",
    "js/views/user_detail_history.js",
})


def _is_admin_only_js_asset(canonical_rel: str) -> bool:
    return canonical_rel in _ADMIN_ONLY_JS_ASSETS or (
        canonical_rel.startswith("js/views/admin_") and canonical_rel.endswith(".js")
    )

_PRIVATE_NO_STORE_HEADERS = {
    "Cache-Control": "private, no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


def _compute_miniapp_asset_version() -> str:
    """Compute startup content hash across Mini App frontend assets for cache-busting."""
    if not FRONTEND_DIR.is_dir():
        return "2.8.0"
    digest = hashlib.sha256()
    for path in sorted(FRONTEND_DIR.rglob("*")):
        if path.is_file() and path.suffix.lower() in {".html", ".css", ".js", ".jpg", ".jpeg", ".png"}:
            digest.update(path.relative_to(FRONTEND_DIR).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    if GUIDES_DATA_PATH.is_file():
        digest.update(b"guides_data.json\0")
        digest.update(GUIDES_DATA_PATH.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:10]


_MINIAPP_ASSET_VERSION = _compute_miniapp_asset_version()
_ASSET_VERSION_RE = re.compile(r"\?v=\d+\.\d+\.\d+")
_REWRITTEN_TEXT_ASSET_CACHE: dict[Path, str] = {}


def _rewrite_asset_version(text: str) -> str:
    return _ASSET_VERSION_RE.sub(f"?v={_MINIAPP_ASSET_VERSION}", text)


def _get_rewritten_text_asset(target: Path) -> str:
    cached = _REWRITTEN_TEXT_ASSET_CACHE.get(target)
    if cached is not None:
        return cached
    rewritten = _rewrite_asset_version(target.read_text(encoding="utf-8"))
    _REWRITTEN_TEXT_ASSET_CACHE[target] = rewritten
    return rewritten


async def miniapp_index_handler(request: web.Request) -> web.Response:
    """Serve Mini App HTML entrypoint."""
    rate_err = check_miniapp_rate_limit(request)
    if rate_err is not None:
        return rate_err

    index_path = FRONTEND_DIR / "index.html"
    if not index_path.is_file():
        return web.Response(status=404, text="Mini App frontend not found")

    content = _get_rewritten_text_asset(index_path)
    return web.Response(
        text=content,
        content_type="text/html",
        charset="utf-8",
        headers=_NO_CACHE_HEADERS,
    )


async def miniapp_asset_handler(request: web.Request) -> web.Response:
    """Serve modular JS/CSS assets strictly from FRONTEND_DIR (or guide images) without traversal."""
    rate_err = check_miniapp_asset_rate_limit(request)
    if rate_err is not None:
        return rate_err

    rel_path = (request.match_info.get("asset_path") or "").lstrip("/")
    if not rel_path or ".." in rel_path.split("/"):
        return web.Response(status=404, text="Not Found")

    is_admin_asset = False
    if rel_path == "guides_data.json":
        target = GUIDES_DATA_PATH
        if not target.is_file():
            return web.Response(status=404, text="Not Found")
    elif rel_path.startswith("guides/"):
        guide_rel = rel_path[len("guides/"):]
        if not guide_rel or "/" in guide_rel:
            return web.Response(status=404, text="Not Found")
        target = (GUIDES_ASSETS_DIR / guide_rel).resolve()
        if GUIDES_ASSETS_DIR not in target.parents or not target.is_file():
            return web.Response(status=404, text="Not Found")
    else:
        target = (FRONTEND_DIR / rel_path).resolve()
        if FRONTEND_DIR not in target.parents or not target.is_file():
            return web.Response(status=404, text="Not Found")
        canonical_rel = target.relative_to(FRONTEND_DIR).as_posix()
        if _is_admin_only_js_asset(canonical_rel):
            if not has_valid_admin_assets_cookie(request):
                return web.Response(status=404, text="Not Found", headers=_PRIVATE_NO_STORE_HEADERS)
            is_admin_asset = True

    content_type = _MIME_TYPES.get(target.suffix.lower())
    if not content_type:
        return web.Response(status=404, text="Not Found")

    version_matched = (request.query.get("v") or "").strip() == _MINIAPP_ASSET_VERSION
    if is_admin_asset:
        headers = _PRIVATE_NO_STORE_HEADERS
    elif rel_path.startswith("guides/"):
        headers = {"Cache-Control": "public, max-age=604800"}
    elif version_matched and rel_path != "index.html":
        headers = _IMMUTABLE_ASSET_HEADERS
    else:
        headers = _ASSET_CACHE_HEADERS

    if not rel_path.startswith("guides/") and target.suffix.lower() in {".js", ".css", ".html"}:
        rewritten = _get_rewritten_text_asset(target)
        is_html = target.suffix.lower() == ".html"
        resp_headers = dict(_NO_CACHE_HEADERS if is_html else headers)
        if not is_html and not is_admin_asset and not version_matched:
            etag = f'"{_MINIAPP_ASSET_VERSION}"'
            resp_headers["ETag"] = etag
            if_none_match = (request.headers.get("If-None-Match") or "").strip()
            if if_none_match and (etag in if_none_match or f"W/{etag}" in if_none_match):
                return web.Response(status=304, headers=resp_headers)
        return web.Response(
            text=rewritten,
            content_type=content_type,
            charset="utf-8",
            headers=resp_headers,
        )
    return web.FileResponse(target, headers=headers)


def setup_miniapp_routes(app: web.Application) -> None:
    """Register Mini App frontend shell, modular static assets, user and admin JSON APIs."""
    app.router.add_get("/app", miniapp_index_handler)
    app.router.add_get("/app/", miniapp_index_handler)
    app.router.add_get("/app/assets/{asset_path:.+}", miniapp_asset_handler)

    app.router.add_get("/api/app/me", api_me_handler)

    # Admin overview
    app.router.add_get("/api/app/admin/overview", api_admin_overview_handler)

    # Admin nodes & users
    app.router.add_get("/api/app/admin/nodes", api_admin_nodes_list_handler)
    app.router.add_get("/api/app/admin/servers-incidents", api_admin_servers_incidents_handler)
    app.router.add_get(
        "/api/app/admin/servers-status-config",
        api_admin_servers_status_config_get_handler,
    )
    app.router.add_put(
        "/api/app/admin/servers-status-config",
        api_admin_servers_status_config_put_handler,
    )
    app.router.add_post("/api/app/admin/nodes/refresh", api_admin_nodes_refresh_handler)
    app.router.add_get("/api/app/admin/incy-settings", api_admin_incy_get_handler)
    app.router.add_put("/api/app/admin/incy-settings", api_admin_incy_put_handler)
    app.router.add_get(
        "/api/app/admin/subscription-order",
        api_admin_subscription_order_get_handler,
    )
    app.router.add_put(
        "/api/app/admin/subscription-order",
        api_admin_subscription_order_put_handler,
    )
    app.router.add_post("/api/app/admin/nodes/add", api_admin_nodes_add_handler)
    app.router.add_post("/api/app/admin/nodes/{server_id}/check", api_admin_nodes_check_handler)
    app.router.add_post("/api/app/admin/nodes/{server_id}/lifecycle", api_admin_nodes_lifecycle_handler)
    app.router.add_patch("/api/app/admin/nodes/{server_id}", api_admin_nodes_patch_handler)
    app.router.add_post("/api/app/admin/nodes/{server_id}/toggle", api_admin_nodes_toggle_handler)
    app.router.add_delete("/api/app/admin/nodes/{server_id}", api_admin_nodes_delete_handler)
    app.router.add_get("/api/app/admin/users", api_admin_users_handler)
    app.router.add_get("/api/app/admin/users/{user_id}/details", api_admin_user_details_handler)
    app.router.add_delete("/api/app/admin/users/{user_id}/devices/{hwid}", api_admin_user_device_delete_handler)
    app.router.add_post("/api/app/admin/users/{user_id}/devices/reset", api_admin_user_devices_reset_handler)
    app.router.add_post("/api/app/admin/users/{user_id}/token/rotate", api_admin_user_token_rotate_handler)
    app.router.add_post("/api/app/admin/users/{user_id}/adjust", api_admin_user_adjust_handler)
    app.router.add_post("/api/app/admin/users/{user_id}/message", api_admin_user_message_handler)

    # Admin broadcasts, mass operations, finances, audit logs
    app.router.add_get("/api/app/admin/settings/payments-maintenance", api_admin_payments_maintenance_get_handler)
    app.router.add_post("/api/app/admin/settings/payments-maintenance", api_admin_payments_maintenance_post_handler)
    app.router.add_post("/api/app/admin/settings/ny-event", api_admin_ny_event_post_handler)
    app.router.add_post("/api/app/admin/settings/promo-discount", api_admin_promo_discount_post_handler)
    app.router.add_get("/api/app/admin/ny-event/details", api_admin_ny_event_details_handler)
    app.router.add_get("/api/app/admin/broadcasts", api_admin_broadcasts_list_handler)
    app.router.add_post("/api/app/admin/broadcasts/preview", api_admin_broadcast_preview_handler)
    app.router.add_post("/api/app/admin/broadcasts", api_admin_broadcast_start_handler)
    app.router.add_post(
        "/api/app/admin/broadcasts/{broadcast_id}/cancel",
        api_admin_broadcast_cancel_handler,
    )
    app.router.add_post("/api/app/admin/mass/bonus", api_admin_mass_bonus_handler)
    app.router.add_post("/api/app/admin/mass/extend", api_admin_mass_extend_handler)
    app.router.add_get("/api/app/admin/finances", api_admin_finances_handler)
    app.router.add_post("/api/app/admin/orders/{order_id}/ack-review", api_admin_order_ack_review_handler)
    app.router.add_get("/api/app/admin/audit-logs", api_admin_audit_logs_handler)

    # User cabinet APIs
    app.router.add_get("/api/app/user/dashboard", api_user_dashboard_handler)
    app.router.add_post("/api/app/user/standard/quote", api_user_standard_quote_handler)
    app.router.add_post("/api/app/user/standard/checkout", api_user_standard_checkout_handler)
    app.router.add_post("/api/app/user/standard/downgrade", api_user_standard_downgrade_handler)
    app.router.add_delete("/api/app/user/standard/downgrade", api_user_standard_downgrade_cancel_handler)
    app.router.add_post("/api/app/user/wi/checkout", api_user_wi_checkout_handler)
    app.router.add_post("/api/app/user/wi/downgrade", api_user_wi_downgrade_handler)
    app.router.add_delete("/api/app/user/wi/downgrade", api_user_wi_downgrade_cancel_handler)
    app.router.add_post("/api/app/user/topup", api_user_topup_handler)
    app.router.add_post("/api/app/user/orders/{order_id}/check", api_user_order_check_handler)
    app.router.add_post("/api/app/user/auto-renew", api_user_auto_renew_handler)
    app.router.add_delete("/api/app/user/devices/{hwid}", api_user_device_delete_handler)
    app.router.add_post("/api/app/user/devices/reset", api_user_devices_reset_handler)
    app.router.add_post("/api/app/user/devices/{hwid}/priority", api_user_device_priority_handler)
    app.router.add_post("/api/app/user/devices/{hwid}/std-priority", api_user_device_std_priority_handler)
    app.router.add_post("/api/app/user/ny-event/view", api_user_ny_event_view_handler)
    app.router.add_post("/api/app/user/ny-event/open-box", api_user_ny_event_open_box_handler)
    app.router.add_post("/api/app/user/ny-event/friend-pass", api_user_ny_event_friend_pass_handler)
    app.router.add_get("/api/app/user/servers-status", api_user_servers_status_handler)

    logger.info("Registered modular Mini App routes: /app, /app/assets/*, /api/app/*")
