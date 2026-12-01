import asyncio
import hashlib
import html
import ipaddress
import json
import logging
import os
from pathlib import Path
import time
import uuid

import redis.asyncio as aioredis
from aiohttp import ClientError as AiohttpClientError, web
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from bot.middlewares.correlation import set_request_id
from config.constants import YOOKASSA_IP_RANGES
from config.settings import get_settings
from database.connection import session_scope
from database.models import WebhookInbox
from utils.http_rate_limiter import get_trusted_client_ip

logger = logging.getLogger(__name__)
_healthcheck_redis = None

OFFICIAL_YOOKASSA_EVENTS = {
    "payment.waiting_for_capture",
    "payment.succeeded",
    "payment.canceled",
    "refund.succeeded",
}
REFUND_EVENTS = {"refund.succeeded"}


def _validate_webhook_object(obj: dict, event: str) -> tuple[str, str]:
    provider_object_id = obj.get("id")
    payment_external_id = (
        obj.get("payment_id") if event in REFUND_EVENTS else provider_object_id
    )

    if not provider_object_id or not payment_external_id:
        raise ValueError("identity")

    return str(provider_object_id), str(payment_external_id)


def _validate_webhook_payload(payload: object) -> tuple[str, dict, str, str]:
    if not isinstance(payload, dict):
        raise ValueError("structure")
    if payload.get("type") != "notification":
        raise ValueError("notification_type")

    event = payload.get("event")
    obj = payload.get("object")
    if event not in OFFICIAL_YOOKASSA_EVENTS:
        raise ValueError("unsupported_event")
    if not isinstance(event, str) or not isinstance(obj, dict):
        raise ValueError("structure")

    provider_object_id, payment_external_id = _validate_webhook_object(obj, event)
    return event, obj, provider_object_id, payment_external_id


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


async def send_rich_refund_admin_alert(
    bot,
    *,
    refund_alert_info: dict,
    request_id: str = "refund",
) -> None:
    """Send an unmissable, context-rich Telegram alert to ADMIN_IDS for any YooKassa refund."""
    if not bot or not refund_alert_info:
        return
    try:
        from bot.keyboards.notifications import get_admin_refund_alert_keyboard
        from database.models import AccountLedgerEntry, User, VlessSubscription, WhiteInternetSubscription
        from database.repositories.account_ledger_repo import get_account_balance
        from utils.datetime_helpers import now_utc
        from utils.telegram import safe_send_message

        order_id = refund_alert_info.get("order_id")
        user_id = refund_alert_info.get("user_id")
        service_type = str(refund_alert_info.get("service_type") or "unknown")
        status = str(refund_alert_info.get("status") or "unknown")
        order_amount_rub = refund_alert_info.get("order_amount_rub")
        refunded_amount_rub = refund_alert_info.get("refunded_amount_rub")
        payment_id = refund_alert_info.get("payment_id") or ""
        refund_id = refund_alert_info.get("refund_id") or ""
        order_not_found = bool(refund_alert_info.get("order_not_found"))
        extra_note = str(refund_alert_info.get("note") or "").strip()

        user_line = f"#{user_id}" if user_id is not None else "не найден"
        balance_line = "—"
        std_line = "нет"
        wi_line = "нет"
        ref_line = None

        if user_id is not None:
            try:
                async with session_scope() as session:
                    usr = await session.get(User, int(user_id))
                    if usr is not None:
                        uname = f"@{usr.username}" if usr.username else (usr.first_name or "без имени")
                        user_line = (
                            f"{html.escape(uname)} | TG: <code>{usr.telegram_id}</code> | "
                            f"<code>#{usr.id}</code>"
                        )
                    bal = await get_account_balance(session, user_id=int(user_id))
                    debt_suffix = f" | долг: <b>{int(bal.debt)} ₽</b>" if bal.debt > 0 else ""
                    balance_line = (
                        f"real: <b>{int(bal.real_available)} ₽</b> | "
                        f"bonus: <b>{int(bal.bonus_available)} ₽</b>{debt_suffix}"
                    )

                    now = now_utc()
                    vless_sub = await session.scalar(
                        select(VlessSubscription).where(VlessSubscription.user_id == int(user_id))
                    )
                    if vless_sub and vless_sub.expires_at:
                        exp_str = vless_sub.expires_at.strftime("%d.%m.%Y %H:%M")
                        state_lbl = "активен" if vless_sub.expires_at > now else "истёк"
                        std_line = f"{state_lbl}, до {exp_str} ({vless_sub.device_limit or 0} устр.)"

                    wi_sub = await session.scalar(
                        select(WhiteInternetSubscription)
                        .where(WhiteInternetSubscription.user_id == int(user_id))
                        .order_by(WhiteInternetSubscription.id.desc())
                        .limit(1)
                    )
                    if wi_sub:
                        exp_str = wi_sub.expires_at.strftime("%d.%m.%Y %H:%M") if wi_sub.expires_at else "—"
                        total_b = (wi_sub.base_traffic_bytes or 0) + (wi_sub.extra_traffic_bytes or 0)
                        used_b = max(0, (wi_sub.traffic_used_bytes or 0) - (wi_sub.traffic_overage_bytes or 0))
                        rem_gb = max(0, total_b - used_b) / (1024**3)
                        tot_gb = total_b / (1024**3)
                        wi_line = (
                            f"{html.escape(str(wi_sub.status))}, до {exp_str} "
                            f"({wi_sub.device_limit or 0} устр., {rem_gb:.1f}/{tot_gb:.1f} ГБ)"
                        )

                    if order_id:
                        from sqlalchemy import or_

                        ref_entry = await session.scalar(
                            select(AccountLedgerEntry)
                            .where(
                                AccountLedgerEntry.entry_type == "admin_adjustment",
                                AccountLedgerEntry.metadata_["source"].astext == "referral_bonus",
                                or_(
                                    AccountLedgerEntry.metadata_["topup_order_id"].astext == str(order_id),
                                    AccountLedgerEntry.metadata_["order_id"].astext == str(order_id),
                                ),
                            )
                            .limit(1)
                        )
                        if ref_entry is not None:
                            ref_line = (
                                f"начислено <b>+{int(ref_entry.amount)} ₽</b> "
                                f"рефереру <code>#{ref_entry.user_id}</code> (не списывалось авто)"
                            )
            except Exception as ctx_exc:
                logger.warning("[%s] Failed to load refund alert DB context: %s", request_id, ctx_exc)

        service_labels = {
            "standard": "Стандарт",
            "white_internet": "Белый интернет",
            "topup": "Пополнение",
        }
        svc_label = service_labels.get(service_type, service_type)
        ap_target = refund_alert_info.get("auto_purchase_target")
        if ap_target:
            svc_label = f"{svc_label} -> {service_labels.get(str(ap_target), str(ap_target))}"

        if order_not_found:
            status_label = "Заказ НЕ найден в БД!"
        elif status == "partially_refunded":
            status_label = "Частичный возврат"
        elif refund_alert_info.get("refund_received_on_canceled"):
            status_label = "Возврат по отменённому заказу"
        elif refund_alert_info.get("refunded_during_pending"):
            status_label = "Возврат по pending-заказу"
        else:
            status_label = "Полный возврат"

        lines = [
            "💸 <b>Возврат ЮKassa — требуется ручное решение</b>",
            f"<b>Статус:</b> {html.escape(status_label)}",
            f"<b>Пользователь:</b> {user_line}",
            f"<b>Заказ:</b> <code>{html.escape(str(order_id or '—'))}</code> ({html.escape(svc_label)})",
        ]
        if order_amount_rub is not None:
            lines.append(
                f"<b>Сумма:</b> возврат <b>{html.escape(str(refunded_amount_rub or order_amount_rub))} ₽</b> "
                f"из <b>{html.escape(str(order_amount_rub))} ₽</b>"
            )
        elif refunded_amount_rub is not None:
            lines.append(f"<b>Сумма возврата:</b> <b>{html.escape(str(refunded_amount_rub))} ₽</b>")
        if payment_id:
            lines.append(f"<b>Payment ID:</b> <code>{html.escape(str(payment_id))}</code>")
        if refund_id:
            lines.append(f"<b>Refund ID:</b> <code>{html.escape(str(refund_id))}</code>")
        lines.append(f"<b>Баланс:</b> {balance_line}")
        lines.append(f"<b>Стандарт:</b> {std_line}")
        lines.append(f"<b>БИ:</b> {wi_line}")
        if ref_line:
            lines.append(f"<b>Реф. бонус:</b> {ref_line}")
        if extra_note:
            lines.append(f"<b>Детали:</b> <code>{html.escape(extra_note)}</code>")
        lines.append(
            "\n<i>Доступ и баланс НЕ изменялись автоматически. "
            "Откройте карточку пользователя или заказ для ручного решения.</i>"
        )

        refund_text = "\n".join(lines)
        query_val = str(order_id or payment_id or refund_id or "")
        reply_markup = get_admin_refund_alert_keyboard(
            int(user_id) if user_id is not None else None,
            order_query=query_val,
        )
        for aid in get_settings().ADMIN_IDS:
            try:
                await safe_send_message(
                    bot,
                    aid,
                    refund_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            except Exception as exc:
                logger.warning("Failed to send refund notice to admin %s: %s", aid, exc)
    except Exception as exc:
        logger.warning("[%s] Failed to send rich refund admin notice: %s", request_id, exc)


def _build_refund_alert_info_from_order(order, *, fallback_refund_id: str | None = None, fallback_payment_id: str | None = None) -> dict:
    order_meta = order.metadata_ or {}
    ap = order_meta.get("auto_purchase") if isinstance(order_meta.get("auto_purchase"), dict) else None
    notes: list[str] = []
    if order_meta.get("refund_payment_id_mismatch"):
        notes.append(f"payment_id_mismatch={order_meta['refund_payment_id_mismatch']}")
    if order_meta.get("refund_amount_mismatch"):
        notes.append(str(order_meta["refund_amount_mismatch"]))
    if order_meta.get("late_payment_after_api_refund"):
        notes.append("late_payment_after_api_refund")
    return {
        "order_id": str(order.id),
        "user_id": order.user_id,
        "service_type": order.service_type,
        "auto_purchase_target": ap.get("service_type") if ap else None,
        "status": order.status,
        "order_amount_rub": order.amount_rub,
        "refunded_amount_rub": order_meta.get("refunded_amount_rub")
        or order_meta.get("partial_refund_amount_rub")
        or order.amount_rub,
        "payment_id": order.external_id or fallback_payment_id or "",
        "refund_id": order_meta.get("refund_external_id") or fallback_refund_id or "",
        "refund_received_on_canceled": bool(order_meta.get("refund_received_on_canceled")),
        "refunded_during_pending": bool(order_meta.get("refunded_during_pending")),
        "note": "; ".join(notes),
    }


async def _process_yookassa_payload_in_session(
    session,
    payload: dict,
    *,
    event: str,
    request_id: str,
    is_existing_event: bool,
    verified_refunded: bool = False,
    verified_partial_refund: bool = False,
    verified_refunded_amount_rub=None,
):
    from config.enums import WebhookInboxStatus
    from services.order_service import OrderService, extract_manual_review_alert

    obj = payload.get("object") or {}
    order = await OrderService.process_webhook_event(
        session,
        payload,
        verified_refunded=verified_refunded,
        verified_partial_refund=verified_partial_refund,
        verified_refunded_amount_rub=verified_refunded_amount_rub,
    )
    order_meta = (order.metadata_ or {}) if order else {}
    refund_alert_info = None

    if not order:
        if event == "refund.succeeded":
            # NEVER silently swallow an orphan refund into 503->DEAD: alert admin immediately!
            amount_obj = obj.get("amount") or {}
            metadata = obj.get("metadata") or {}
            refund_alert_info = {
                "order_id": metadata.get("order_id"),
                "user_id": None,
                "service_type": "unknown",
                "status": "not_found",
                "order_amount_rub": None,
                "refunded_amount_rub": amount_obj.get("value") if isinstance(amount_obj, dict) else None,
                "payment_id": obj.get("payment_id") or "",
                "refund_id": obj.get("id") or "",
                "order_not_found": True,
                "note": "Заказ не найден в БД при получении refund.succeeded",
            }
            inbox_status = WebhookInboxStatus.DEAD.value
        elif event in ("payment.succeeded", "payment.canceled"):
            inbox_status = WebhookInboxStatus.PENDING.value
        elif is_existing_event:
            inbox_status = WebhookInboxStatus.DEAD.value
        else:
            inbox_status = WebhookInboxStatus.PENDING.value
    elif getattr(order, "_webhook_amount_mismatch", False):
        logger.critical(
            "[%s] YooKassa webhook %s for order %s flagged payment_amount_mismatch (%s); marking inbox dead",
            request_id,
            event,
            order.id,
            order_meta.get("payment_amount_mismatch"),
        )
        inbox_status = WebhookInboxStatus.DEAD.value
    else:
        inbox_status = WebhookInboxStatus.SUCCEEDED.value

    notify_order_info = None
    if order and order.status == "paid" and getattr(order, "_newly_paid", False):
        from services.order_notifications import mark_notify_pending

        mark_notify_pending(order)
        notify_order_info = (order.id, order.user_id)
        await session.flush()

    if order is not None and (
        getattr(order, "_refund_alert_needed", False)
        or (event == "refund.succeeded" and order_meta.get("refund_payment_id_mismatch"))
    ):
        refund_alert_info = _build_refund_alert_info_from_order(
            order,
            fallback_refund_id=str(obj.get("id") or "") if event == "refund.succeeded" else None,
            fallback_payment_id=str(obj.get("payment_id") or obj.get("id") or ""),
        )

    admin_alert_info = (
        None
        if refund_alert_info is not None
        else extract_manual_review_alert(order, require_mismatch_key=True)
    )
    return order, inbox_status, notify_order_info, admin_alert_info, refund_alert_info


async def _dispatch_yookassa_notifications(
    bot,
    *,
    request_id: str,
    order,
    notify_order_info,
    admin_alert_info,
    refund_alert_info,
) -> None:
    if not bot:
        return
    if notify_order_info:
        n_order_id, n_user_id = notify_order_info
        try:
            from database.models import Order, User
            from services.order_notifications import is_notify_pending, mark_notified
            from services.workers.credit_notifications import notify_order_credited

            async with session_scope() as notify_session:
                loaded_order = await notify_session.scalar(
                    select(Order)
                    .where(Order.id == n_order_id)
                    .with_for_update(skip_locked=True)
                )
                db_order = loaded_order if isinstance(loaded_order, Order) else None
                if db_order is not None and not is_notify_pending(db_order):
                    db_order = None
                loaded_user = (
                    await notify_session.get(User, n_user_id)
                    if db_order is not None
                    else None
                )
                db_user = loaded_user if isinstance(loaded_user, User) else None
                if db_order and db_user:
                    delivered = await notify_order_credited(
                        bot, notify_session, db_order, db_user
                    )
                    if delivered:
                        mark_notified(db_order)
                        if order is not None:
                            mark_notified(order)
                        await notify_session.flush()
        except Exception as exc:
            logger.warning(
                "[%s] Could not deliver immediate credit notification for order %s: %s",
                request_id,
                n_order_id,
                exc,
            )

    if admin_alert_info:
        try:
            from bot import texts
            from bot.keyboards.notifications import get_admin_finances_keyboard
            from config.settings import get_settings
            from utils.telegram import safe_send_message

            admin_ids = get_settings().ADMIN_IDS
            alert_text = texts.ADMIN_ALERT_ORDER_REQUIRES_MANUAL_REVIEW.format(
                order_id=html.escape(str(admin_alert_info["order_id"])),
                amount_rub=html.escape(str(admin_alert_info["amount_rub"])),
                mismatch=html.escape(str(admin_alert_info["mismatch"])),
            )
            reply_markup = get_admin_finances_keyboard(str(admin_alert_info["order_id"]))
            for aid in admin_ids:
                try:
                    await safe_send_message(
                        bot,
                        aid,
                        alert_text,
                        reply_markup=reply_markup,
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    logger.warning("Failed to send manual review alert to admin %s: %s", aid, exc)
        except Exception as exc:
            logger.warning("[%s] Failed to send admin alerts: %s", request_id, exc)

    if refund_alert_info:
        await send_rich_refund_admin_alert(
            bot,
            refund_alert_info=refund_alert_info,
            request_id=request_id,
        )


async def yookassa_webhook_handler(request: web.Request) -> web.Response:
    """Authenticate, validate and durably persist only; workers own all effects."""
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
    max_body_bytes = 262144
    if request.content_length is not None and request.content_length > max_body_bytes:
        return web.Response(status=413, text="Payload too large")
    raw_body_bytes: bytes | None = None
    if getattr(request, "content", None) is not None:
        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in request.content.iter_chunked(65536):
            total_bytes += len(chunk)
            if total_bytes > max_body_bytes:
                return web.Response(status=413, text="Payload too large")
            chunks.append(chunk)
        raw_body_bytes = b"".join(chunks)
    try:
        payload = (
            json.loads(raw_body_bytes.decode("utf-8"))
            if raw_body_bytes is not None
            else await request.json()
        )
        event, obj, provider_object_id, payment_external_id = (
            _validate_webhook_payload(payload)
        )

        logger.info("[%s] Accepted YooKassa webhook event %s for object %s from IP %s", request_id, event, provider_object_id, peer_ip)
        metadata = obj.get("metadata") or {}
        public_order_id = metadata.get("order_id")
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
        and os.getenv("CI_TEST_MODE", "false").lower() not in {"1", "true", "yes", "on"}
    ):
        try:
            from integrations.payment_gateways.factory import get_payment_gateway

            gateway = get_payment_gateway("yookassa")
            try:
                status_res = await asyncio.wait_for(
                    gateway.check_payment_status(payment_external_id),
                    timeout=4.5,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "[%s] YooKassa status verification timed out (>4.5s) for %s, returning 503",
                    request_id,
                    payment_external_id,
                )
                return web.Response(status=503, text="Payment verification timed out")
            if status_res.is_temporary_error:
                logger.warning(
                    "[%s] YooKassa status verification temporary error for %s, returning 503",
                    request_id,
                    payment_external_id,
                )
                return web.Response(status=503, text="Payment verification temporarily unavailable")
            if status_res.status_str in ("pending", "waiting_for_capture"):
                logger.warning(
                    "[%s] YooKassa payment %s still %s via API on payment.succeeded webhook, returning 503",
                    request_id,
                    payment_external_id,
                    status_res.status_str,
                )
                return web.Response(status=503, text="Payment confirmation pending")
            payment_already_refunded = bool(status_res.is_refunded)
            payment_partially_refunded = bool(getattr(status_res, "is_partial_refund", False))
            verified_refunded_amount_rub = getattr(status_res, "refunded_amount_rub", None)
            if not (status_res.is_paid or payment_already_refunded or payment_partially_refunded):
                logger.warning(
                    "[%s] [SECURITY] YooKassa payment %s not confirmed paid by API (status=%s)",
                    request_id,
                    payment_external_id,
                    status_res.status_str,
                )
                return web.Response(status=400, text="Payment verification failed")
            if status_res.amount_rub is not None:
                from decimal import Decimal, InvalidOperation

                amount_obj = obj.get("amount") or {}
                raw_amt = amount_obj.get("value") if isinstance(amount_obj, dict) else None
                raw_cur = amount_obj.get("currency") if isinstance(amount_obj, dict) else None
                try:
                    payload_amt = Decimal(str(raw_amt)) if raw_amt is not None else None
                except (InvalidOperation, ValueError, TypeError):
                    payload_amt = None
                if (
                    payload_amt is None
                    or raw_cur != "RUB"
                    or payload_amt != status_res.amount_rub
                ):
                    logger.warning(
                        "[%s] [SECURITY] YooKassa payment %s amount/currency mismatch: webhook=%s %s api=%s RUB",
                        request_id,
                        payment_external_id,
                        payload_amt,
                        raw_cur,
                        status_res.amount_rub,
                    )
                    return web.Response(status=400, text="Payment amount verification failed")
        except (AiohttpClientError, OSError) as verify_exc:
            logger.warning(
                "[%s] YooKassa status verification error for %s: %s",
                request_id,
                payment_external_id,
                verify_exc,
            )
            return web.Response(status=503, text="Payment verification unavailable")
        except Exception:
            logger.exception(
                "[%s] Unexpected YooKassa status verification error for %s",
                request_id,
                payment_external_id,
            )
            return web.Response(status=500, text="Payment verification error")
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
            ) = await _process_yookassa_payload_in_session(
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
    await _dispatch_yookassa_notifications(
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

        # Проверка Redis
        try:
            r = _get_healthcheck_redis()
            await r.ping()
        except Exception as e:
            logger.warning("Healthcheck Redis failed: %s", e)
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


def _get_healthcheck_redis():
    global _healthcheck_redis
    if _healthcheck_redis is None:
        settings = get_settings()
        _healthcheck_redis = aioredis.from_url(
            settings.REDIS_URL,
            socket_timeout=2.0,
            socket_connect_timeout=2.0,
        )
    return _healthcheck_redis


async def _close_healthcheck_redis(app: web.Application) -> None:
    global _healthcheck_redis
    if _healthcheck_redis is not None:
        await _healthcheck_redis.aclose()
        _healthcheck_redis = None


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
    app.on_cleanup.append(_close_healthcheck_redis)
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
