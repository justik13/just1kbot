import asyncio
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import time
import uuid

from aiohttp import web
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from bot.middlewares.correlation import get_current_request_id, set_request_id
from config.constants import YOOKASSA_IP_RANGES
from config.settings import get_settings
from database.connection import session_scope
from database.models import WebhookInbox
from integrations.payment_gateways.yookassa import (
    validate_yookassa_webhook_payload as _validate_webhook_payload,
)
from services.order_service import process_yookassa_payload_in_session
from services.workers.credit_notifications import dispatch_yookassa_notifications
from utils.http_rate_limiter import get_trusted_client_ip

logger = logging.getLogger(__name__)


def _is_ci_test_mode() -> bool:
    return os.getenv("CI_TEST_MODE", "false").lower() in {"1", "true", "yes", "on"}


def _is_yookassa_ip(ip: str) -> bool:
    try:
        client_ip = ipaddress.ip_address(ip)
        try:
            allowed_ranges = get_settings().yookassa_allowed_ip_ranges
        except Exception:
            allowed_ranges = YOOKASSA_IP_RANGES
        for cidr in allowed_ranges:
            try:
                if client_ip in ipaddress.ip_network(cidr, strict=False):
                    return True
            except ValueError:
                continue
        return False
    except ValueError:
        return False


def _get_real_ip(request: web.Request) -> str:
    """Resolve the client IP honouring TRUSTED_PROXIES.

    X-Real-IP / X-Forwarded-For are only trusted when the direct peer is an
    explicitly configured reverse proxy; every other peer is taken verbatim
    from the socket so private networks cannot spoof the YooKassa allowlist.
    """
    return get_trusted_client_ip(request)


async def yookassa_webhook_handler(request: web.Request) -> web.Response:
    """Authenticate, validate and durably persist only; workers own all effects."""
    request_id = get_current_request_id()
    if not request_id:
        request_id = uuid.uuid4().hex[:8]
        set_request_id(request_id)
    peer_ip = _get_real_ip(request)
    if not peer_ip or not _is_yookassa_ip(peer_ip):
        logger.warning(
            "[%s] [SECURITY] Rejected YooKassa webhook from unverified IP: %s. "
            "If YooKassa added new webhook IP ranges, configure them via YOOKASSA_EXTRA_IPS in .env.",
            request_id,
            peer_ip,
        )
        return web.Response(status=404, text="Not Found")
    try:
        payload = await request.json()
    except web.HTTPRequestEntityTooLarge:
        return web.Response(status=413, text="Payload too large")
    except Exception as exc:
        logger.warning(
            "[%s] Rejected invalid YooKassa webhook payload from %s: %s",
            request_id,
            peer_ip,
            exc,
        )
        return web.Response(status=400, text="Invalid webhook")
    try:
        event, obj, provider_object_id, payment_external_id = (
            _validate_webhook_payload(payload)
        )

        logger.info("[%s] Accepted YooKassa webhook event %s for object %s from IP %s", request_id, event, provider_object_id, peer_ip)
        metadata = obj.get("metadata") or {}
        public_order_id = metadata.get("order_id")
        if provider_object_id:
            event_key = hashlib.sha256(f"{event}:{provider_object_id}".encode()).hexdigest()
        else:
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            event_key = hashlib.sha256(canonical.encode()).hexdigest()
    except Exception as exc:
        logger.warning(
            "[%s] Rejected invalid YooKassa webhook payload from %s: %s",
            request_id,
            peer_ip,
            exc,
        )
        return web.Response(status=400, text="Invalid webhook")
    try:
        async with session_scope() as pre_session:
            from config.enums import WebhookInboxStatus

            existing_status = await pre_session.scalar(
                select(WebhookInbox.status).where(
                    WebhookInbox.provider == "yookassa",
                    WebhookInbox.event_key == event_key,
                )
            )
            if existing_status and existing_status not in (
                WebhookInboxStatus.PENDING.value,
                WebhookInboxStatus.RETRY.value,
            ):
                logger.info(
                    "[%s] YooKassa webhook event %s already processed (status=%s), skipping",
                    request_id,
                    event_key,
                    existing_status,
                )
                return web.Response(status=200, text="OK")
    except Exception:
        logger.exception("[%s] webhook inbox pre-check failed", request_id)
        return web.Response(status=500, text="Database unavailable")

    payment_already_refunded = False
    payment_partially_refunded = False
    verified_refunded_amount_rub = None
    if (
        event == "payment.succeeded"
        and payment_external_id
        and not _is_ci_test_mode()
    ):
        from integrations.payment_gateways.factory import get_payment_gateway

        gateway = get_payment_gateway("yookassa")
        v_res = await gateway.verify_succeeded_webhook(payment_external_id, obj)
        if v_res.outcome == "retry_timeout":
            logger.warning(
                "[%s] YooKassa status verification timed out (>4.5s) for %s, returning 503",
                request_id,
                payment_external_id,
            )
            return web.Response(status=503, text="Payment verification timed out")
        if v_res.outcome == "retry_temp":
            logger.warning(
                "[%s] YooKassa status verification temporary error for %s, returning 503",
                request_id,
                payment_external_id,
            )
            return web.Response(status=503, text="Payment verification temporarily unavailable")
        if v_res.outcome == "retry_pending":
            logger.warning(
                "[%s] YooKassa payment %s still %s via API on payment.succeeded webhook, returning 503",
                request_id,
                payment_external_id,
                v_res.status_str,
            )
            return web.Response(status=503, text="Payment confirmation pending")
        if v_res.outcome == "retry_network":
            logger.warning(
                "[%s] YooKassa status verification error for %s: %s",
                request_id,
                payment_external_id,
                v_res.detail,
            )
            return web.Response(status=503, text="Payment verification unavailable")
        if v_res.outcome == "retry_error":
            logger.error(
                "[%s] Unexpected YooKassa status verification error for %s: %s",
                request_id,
                payment_external_id,
                v_res.detail,
            )
            return web.Response(status=500, text="Payment verification error")
        if v_res.outcome == "reject_status":
            logger.warning(
                "[%s] [SECURITY] YooKassa payment %s not confirmed paid by API (status=%s)",
                request_id,
                payment_external_id,
                v_res.status_str,
            )
            return web.Response(status=400, text="Payment verification failed")
        if v_res.outcome == "reject_amount":
            logger.warning(
                "[%s] [SECURITY] YooKassa payment %s amount/currency mismatch (%s vs api=%s RUB)",
                request_id,
                payment_external_id,
                v_res.detail,
                v_res.api_amount_rub,
            )
            return web.Response(status=400, text="Payment amount verification failed")
        payment_already_refunded = v_res.is_refunded
        payment_partially_refunded = v_res.is_partial_refund
        verified_refunded_amount_rub = v_res.refunded_amount_rub
    elif (
        event == "payment.canceled"
        and payment_external_id
        and not _is_ci_test_mode()
    ):
        from integrations.payment_gateways.factory import get_payment_gateway

        gateway = get_payment_gateway("yookassa")
        c_res = await gateway.verify_canceled_webhook(payment_external_id)
        if c_res.outcome == "retry_timeout":
            logger.warning(
                "[%s] YooKassa status verification timed out (>4.5s) for canceled %s, returning 503",
                request_id,
                payment_external_id,
            )
            return web.Response(status=503, text="Payment verification timed out")
        if c_res.outcome == "retry_temp":
            logger.warning(
                "[%s] YooKassa status verification temporary error for canceled %s (status=%s), returning 503",
                request_id,
                payment_external_id,
                c_res.status_str,
            )
            return web.Response(status=503, text="Payment verification temporarily unavailable")
        if c_res.outcome == "retry_pending":
            logger.warning(
                "[%s] YooKassa payment %s still %s via API on payment.canceled webhook, returning 503",
                request_id,
                payment_external_id,
                c_res.status_str,
            )
            return web.Response(status=503, text="Payment cancellation confirmation pending")
        if c_res.outcome == "retry_network":
            logger.warning(
                "[%s] YooKassa status verification network error for canceled %s: %s",
                request_id,
                payment_external_id,
                c_res.detail,
            )
            return web.Response(status=503, text="Payment verification unavailable")
        if c_res.outcome == "retry_error":
            logger.error(
                "[%s] Unexpected YooKassa status verification error for canceled %s: %s",
                request_id,
                payment_external_id,
                c_res.detail,
            )
            return web.Response(status=500, text="Payment verification error")
        if c_res.outcome == "reject_status":
            logger.warning(
                "[%s] [SECURITY] YooKassa payment %s not confirmed canceled by API (status=%s)",
                request_id,
                payment_external_id,
                c_res.status_str,
            )
            return web.Response(status=400, text="Payment cancellation verification failed")
    try:
        async with session_scope() as session:
            from config.enums import WebhookInboxStatus

            existing_event = await session.scalar(
                select(WebhookInbox)
                .where(
                    WebhookInbox.provider == "yookassa",
                    WebhookInbox.event_key == event_key,
                )
                .with_for_update()
            )
            if existing_event and existing_event.status not in (
                WebhookInboxStatus.PENDING.value,
                WebhookInboxStatus.RETRY.value,
            ):
                logger.info(
                    "[%s] YooKassa webhook event %s already processed (inbox_id=%s, status=%s), skipping",
                    request_id,
                    event_key,
                    existing_event.id,
                    existing_event.status,
                )
                return web.Response(status=200, text="OK")

            (
                order,
                inbox_status,
                notify_order_info,
                admin_alert_info,
                refund_alert_info,
            ) = await process_yookassa_payload_in_session(
                session,
                payload,
                event=event,
                request_id=request_id,
                is_existing_event=bool(existing_event),
                verified_refunded=payment_already_refunded,
                verified_partial_refund=payment_partially_refunded,
                verified_refunded_amount_rub=verified_refunded_amount_rub,
            )

            if existing_event:
                existing_event.status = inbox_status
                if public_order_id:
                    existing_event.public_order_id = public_order_id
            else:
                await session.execute(
                    insert(WebhookInbox)
                    .values(
                        provider="yookassa",
                        event_key=event_key,
                        event_type=event,
                        provider_object_id=str(provider_object_id),
                        payment_external_id=str(payment_external_id),
                        public_order_id=public_order_id,
                        payload=payload,
                        status=inbox_status,
                    )
                    .on_conflict_do_nothing(
                        constraint="uq_webhook_inbox_provider_event_key"
                    )
                )
    except Exception:
        logger.exception("[%s] webhook inbox commit failed", request_id)
        return web.Response(status=500, text="Database unavailable")

    bot = request.app.get("bot")
    await dispatch_yookassa_notifications(
        bot,
        request_id=request_id,
        order=order,
        notify_order_info=notify_order_info,
        admin_alert_info=admin_alert_info,
        refund_alert_info=refund_alert_info,
    )
    if inbox_status == WebhookInboxStatus.PENDING.value:
        return web.Response(status=503, text="order_pending_retry")
    return web.Response(status=200, text="OK")


_healthcheck_cache: tuple[float, int, str] | None = None
_HEALTHCHECK_CACHE_TTL = 5.0  # seconds
_healthcheck_lock: asyncio.Lock | None = None
_healthcheck_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_healthcheck_lock() -> asyncio.Lock:
    global _healthcheck_lock, _healthcheck_lock_loop
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if _healthcheck_lock is None or _healthcheck_lock_loop is not current_loop:
        _healthcheck_lock = asyncio.Lock()
        _healthcheck_lock_loop = current_loop
    return _healthcheck_lock


# ──────────────────────────────────────────────────────────────
# Healthcheck with 5-second in-memory TTL cache & single-flight lock
# ──────────────────────────────────────────────────────────────
async def healthcheck_handler(
    request: web.Request,
) -> web.Response:
    global _healthcheck_cache
    now = time.monotonic()
    if _healthcheck_cache is not None:
        cached_time, status_code, body = _healthcheck_cache
        if now - cached_time < _HEALTHCHECK_CACHE_TTL:
            return web.Response(status=status_code, text=body)

    async with _get_healthcheck_lock():
        now = time.monotonic()
        if _healthcheck_cache is not None:
            cached_time, status_code, body = _healthcheck_cache
            if now - cached_time < _HEALTHCHECK_CACHE_TTL:
                return web.Response(status=status_code, text=body)

        # Проверка DB
        try:
            async with session_scope() as session:
                await session.execute(text("SELECT 1"))
        except Exception as e:
            logger.warning("Healthcheck DB failed: %s", e)
            _healthcheck_cache = (now, 503, "Unhealthy")
            return web.Response(status=503, text="Unhealthy")

        # Проверка Workers Heartbeat (если файл настроен или существует)
        content = await asyncio.to_thread(_read_worker_heartbeat)
        if content is not None:
            if content.startswith("STOPPED"):
                logger.warning("Healthcheck Workers failed: reported STOPPED")
                _healthcheck_cache = (now, 503, "Unhealthy (Workers Stopped)")
                return web.Response(status=503, text="Unhealthy (Workers Stopped)")
            try:
                ts = int(content)
                now_wall = int(time.time())
                if now_wall - ts > 180:
                    logger.warning("Healthcheck Workers failed: stale heartbeat (age=%ss)", int(now_wall - ts))
                    _healthcheck_cache = (now, 503, "Unhealthy (Workers Stale)")
                    return web.Response(status=503, text="Unhealthy (Workers Stale)")
            except ValueError:
                pass

        _healthcheck_cache = (now, 200, "OK")
        return web.Response(status=200, text="OK")


def _read_worker_heartbeat() -> str | None:
    heartbeat_path = os.environ.get("JUST1KBOT_HEARTBEAT_FILE", "/run/just1kbot/heartbeat")
    heartbeat_file = Path(heartbeat_path)
    if heartbeat_file.exists():
        try:
            return heartbeat_file.read_text(encoding="utf-8").strip()
        except Exception as e:
            logger.warning("Healthcheck Workers heartbeat read error: %s", e)
    return None


def setup_webhook_routes(app: web.Application):
    app.router.add_post(
        "/webhook/yookassa",
        yookassa_webhook_handler,
    )
    app.router.add_post(
        "/yookassa/webhook",
        yookassa_webhook_handler,
    )
    app.router.add_get("/health", healthcheck_handler)
    logger.info("YooKassa webhook route registered: POST /webhook/yookassa & POST /yookassa/webhook")
    logger.info("Healthcheck endpoint registered: GET /health")

    # Register White Internet subscription feed routes
    from bot.handlers.white_internet_web import setup_white_internet_web_routes
    setup_white_internet_web_routes(app)

    # Register standard VLESS subscription feed routes
    from bot.handlers.vless_web import setup_vless_web_routes
    setup_vless_web_routes(app)

    # Register Telegram Mini App frontend and admin API routes
    from bot.miniapp import setup_miniapp_routes
    setup_miniapp_routes(app)
