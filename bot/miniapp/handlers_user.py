"""Thin HTTP handlers for Mini App user dashboard, billing, devices, and referrals."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import html
import logging
import time
from typing import Any, TypeVar
from urllib.parse import unquote
import uuid

from aiohttp import web
from cachetools import TTLCache
from pydantic import BaseModel, ValidationError
from sqlalchemy import and_, func, or_, select

from bot.miniapp.auth import (
    apply_api_security_headers,
    check_browser_request_security,
    check_web_auth_exchange_rate_limit,
    check_web_link_rate_limit,
    clear_web_session_cookie,
    extract_web_session_cookie,
    is_local_http_request,
    require_authenticated_user,
)
from bot.miniapp.schemas import (
    AutoRenewPayload,
    DevicePriorityPayload,
    StandardCheckoutPayload,
    StandardDowngradePayload,
    StandardQuotePayload,
    TopupPayload,
    WebAuthExchangePayload,
    WiCheckoutPayload,
    WiDowngradePayload,
)
from bot.texts.backend import PRIVACY_POLICY_URL, TOS_AGREEMENT_URL
from config.constants import (
    DEFAULT_FALLBACK_BOT_USERNAME,
    MIN_TOPUP_RUB,
    REFERRAL_ACTIVE_MIN_TOPUP_RUB,
    REFERRAL_TIERS,
    REFERRAL_WELCOME_DISCOUNT_PERCENT,
    STANDARD_PLANS,
    VPN_ACCESS_GRACE_HOURS,
    WHITE_INTERNET_BASE_PRICE_RUB,
    WHITE_INTERNET_BASE_TRAFFIC_BYTES,
    WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB,
    WHITE_INTERNET_MAX_DEVICE_LIMIT,
    WHITE_INTERNET_TOPUP_PACKS,
)
from config.enums import WhiteInternetStatus
from config.settings import get_settings
from config.tariffs import (
    calculate_standard_price,
    calculate_wi_add_slot_quote,
    calculate_wi_tier_price,
)
from database.connection import session_scope
from database.models import Order, User
from database.repositories import (
    user_devices_repo,
    vless_subscription_repo,
    white_internet_repo,
)
from database.repositories.account_ledger_repo import (
    get_account_balance,
    get_account_history,
)
from database.repositories.system_settings_repo import get_system_setting
from database.repositories.users_repo import (
    get_real_paid_totals_batch,
    get_referral_bonus_totals_for_user,
    get_referral_leaderboard,
    get_user_active_referrals_count,
    get_user_referral_rank,
    get_user_referrals_paginated,
    is_eligible_for_referral_first_discount,
)
from database.repositories.vless_subscription_repo import get_or_create_subscription
from database.repositories.white_internet_repo import get_subscription_by_user_id
from integrations.payment_gateways.factory import get_payment_gateway
from services import ny_event_service, order_service, web_auth_service
from services.order_service import OrderService
from services.referral_bonus import get_referral_tier
from services.subscription import SubscriptionService
from services.vless_subscription_service import VlessSubscriptionService
from services.white_internet_service import WhiteInternetService
from utils.datetime_helpers import now_utc
from utils.links import (
    build_backup_sub_url as _build_backup_sub_url,
    build_sub_url as _build_sub_url,
    get_support_url,
)

logger = logging.getLogger(__name__)
SchemaT = TypeVar("SchemaT", bound=BaseModel)
_DEVICE_DELETE_COOLDOWN: TTLCache[int, float] = TTLCache(maxsize=5000, ttl=5)
_ORDER_CHECK_COOLDOWN: TTLCache[tuple[int, str], float] = TTLCache(maxsize=5000, ttl=5)


async def _parse_json_model(
    request: web.Request,
    model_cls: type[SchemaT],
) -> tuple[SchemaT | None, web.Response | None]:
    try:
        raw_body = await request.json()
    except Exception:
        return None, web.json_response({"ok": False, "error": "Invalid JSON body"}, status=400)

    if not isinstance(raw_body, dict):
        return None, web.json_response({"ok": False, "error": "JSON object expected"}, status=400)

    try:
        return model_cls.model_validate(raw_body), None
    except ValidationError as exc:
        first_err = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(part) for part in first_err.get("loc", ()))
        msg = first_err.get("msg", "Validation error")
        detail = f"{loc}: {msg}" if loc else msg
        return None, web.json_response({"ok": False, "error": detail}, status=400)


async def _ensure_user(session, ctx) -> User:
    if getattr(ctx, "auth_method", "telegram") == "web_session":
        user = await session.scalar(
            select(User).where(
                User.telegram_id == ctx.telegram_id,
                User.is_deleted.is_(False),
            )
        )
        if user is None:
            raise PermissionError(f"Active user not found for web session telegram_id={ctx.telegram_id}")
        return user
    user = await SubscriptionService.process_onboarding(
        session,
        telegram_id=ctx.telegram_id,
        username=ctx.username or None,
        first_name=ctx.first_name or None,
    )
    if user is None:
        raise RuntimeError(f"Failed to onboard user telegram_id={ctx.telegram_id}")
    return user


def _calc_payment_split(amount_rub: int, real_avail: int, bonus_avail: int, use_balance: bool) -> dict[str, int]:
    min_card = int(MIN_TOPUP_RUB)
    if amount_rub <= 0:
        return {"bonus_used": 0, "real_used": 0, "card_to_pay": 0, "change_left": 0}
    if not use_balance:
        card_to_pay = max(min_card, amount_rub)
        return {
            "bonus_used": 0,
            "real_used": 0,
            "card_to_pay": card_to_pay,
            "change_left": max(0, card_to_pay - amount_rub),
        }
    total_avail = max(0, bonus_avail) + max(0, real_avail)
    missing = max(0, amount_rub - total_avail)
    total_wallet_used = min(amount_rub, total_avail)
    bonus_used = min(total_wallet_used, max(0, bonus_avail))
    real_used = max(0, total_wallet_used - bonus_used)
    if missing == 0:
        return {
            "bonus_used": bonus_used,
            "real_used": real_used,
            "card_to_pay": 0,
            "change_left": 0,
        }
    card_to_pay = max(min_card, missing)
    return {
        "bonus_used": bonus_used,
        "real_used": real_used,
        "card_to_pay": card_to_pay,
        "change_left": max(0, card_to_pay - missing),
    }


async def _get_referral_summary(
    session, user: User, *, bot_username: str | None = None
) -> dict[str, Any]:
    resolved_bot = (
        bot_username
        or get_settings().BOT_USERNAME
        or DEFAULT_FALLBACK_BOT_USERNAME
    ).lstrip("@")
    invited_count = int(
        await session.scalar(
            select(func.count(User.id)).where(
                User.referred_by == user.telegram_id,
                User.is_deleted.is_(False),
            )
        )
        or 0
    )
    active_count = await get_user_active_referrals_count(session, user.telegram_id)
    tier = get_referral_tier(active_count)

    invited_by_label: str | None = None
    if user.referred_by:
        inviter = await session.scalar(
            select(User).where(User.telegram_id == user.referred_by)
        )
        if inviter:
            invited_by_label = (
                f"@{inviter.username}"
                if inviter.username
                else (inviter.first_name or f"ID {inviter.telegram_id}")
            )
        else:
            invited_by_label = f"ID {user.referred_by}"

    invited_rows, _total, _page = await get_user_referrals_paginated(
        session, user.telegram_id, page=1, per_page=50
    )
    total_earned_rub, earned_by_ref_uid = await get_referral_bonus_totals_for_user(
        session, user.id
    )
    row_ids = [int(r.id) for r in invited_rows]
    paid_by_uid = await get_real_paid_totals_batch(session, row_ids)
    min_active_rub = int(REFERRAL_ACTIVE_MIN_TOPUP_RUB)

    invited_users = [
        {
            "label": (
                f"@{r.username}"
                if r.username
                else (r.first_name or f"ID {r.telegram_id}")
            ),
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "paid_rub": paid_by_uid.get(int(r.id), 0),
            "is_active": paid_by_uid.get(int(r.id), 0) >= min_active_rub,
            "earned_rub": earned_by_ref_uid.get(int(r.id), 0),
        }
        for r in invited_rows
    ]

    top_leaders = await get_referral_leaderboard(session, limit=5)
    user_rank, _ = await get_user_referral_rank(session, user.telegram_id)
    leaderboard = [
        {
            "rank": idx,
            "label": f"ID ****{str(leader_tg)[-4:]}",
            "count": count,
            "is_you": leader_tg == user.telegram_id,
        }
        for idx, (leader_tg, count) in enumerate(top_leaders, start=1)
    ]

    tiers_list = [
        {
            "min_active": int(threshold),
            "rate_pct": int(rate * 100),
            "name": name,
        }
        for threshold, rate, name in sorted(REFERRAL_TIERS, key=lambda t: t[0])
    ]

    return {
        "link": f"https://t.me/{resolved_bot}?start=ref_{user.telegram_id}",
        "invited_count": invited_count,
        "active_count": active_count,
        "total_earned_rub": total_earned_rub,
        "tier_name": tier.name,
        "rate_pct": int(tier.rate * 100),
        "tiers": tiers_list,
        "needed_for_next": tier.needed_for_next,
        "next_tier_name": tier.next_tier_name,
        "next_rate_pct": int(tier.next_rate * 100) if tier.next_rate is not None else None,
        "active_min_topup_rub": min_active_rub,
        "welcome_discount_pct": int(REFERRAL_WELCOME_DISCOUNT_PERCENT * 100),
        "invited_by": invited_by_label,
        "invited_users": invited_users,
        "leaderboard": leaderboard,
        "user_rank": user_rank,
    }


def _resolve_bot_username(request: web.Request) -> str:
    app_name = request.app.get("bot_username") if hasattr(request, "app") else None
    raw = app_name or get_settings().BOT_USERNAME or DEFAULT_FALLBACK_BOT_USERNAME
    return str(raw).lstrip("@")


_LEDGER_ENTRY_LABELS: dict[str, str] = {
    "payment_credit": "Пополнение счёта",
    "purchase_debit": "Оплата доступа",
    "admin_adjustment": "Начисление на счёт",
    "refund_debit": "Возврат средств",
}


def _serialize_ledger_entry(entry) -> dict[str, Any]:
    meta = entry.metadata_ if isinstance(entry.metadata_, dict) else {}
    raw_desc = str(meta.get("description") or "").strip()
    source = str(meta.get("source") or meta.get("source_type") or "").strip()
    if raw_desc:
        description = raw_desc
    elif source == "referral_bonus":
        description = "Реферальный бонус"
    elif entry.entry_type == "payment_credit" and source == "admin_debt_forgiveness":
        description = "Погашение долга"
    elif entry.entry_type == "admin_adjustment":
        description = "Бонусное начисление" if Decimal(entry.amount) > 0 else "Коррекция баланса"
    else:
        description = _LEDGER_ENTRY_LABELS.get(entry.entry_type, "Операция по счёту")
    return {
        "id": entry.id,
        "type": entry.entry_type,
        "bucket": entry.bucket,
        "amount_rub": int(entry.amount),
        "description": description,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
    }


async def api_user_dashboard_handler(request: web.Request) -> web.Response:
    """Return complete user cabinet state: balance, subscriptions, devices, referrals, history."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    now = now_utc()
    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        bal = await get_account_balance(session, user_id=user.id)
        vless_sub = await get_or_create_subscription(session, user.id)
        wi_sub = await get_subscription_by_user_id(session, user.id)

        std_active = SubscriptionService.check_vpn_access(user, vless_sub=vless_sub)
        std_limit = int(getattr(vless_sub, "device_limit", 0) or 0) if vless_sub else 0
        wi_has_period = bool(
            wi_sub
            and not user.financial_hold
            and wi_sub.status
            in (
                WhiteInternetStatus.ACTIVE,
                WhiteInternetStatus.EXHAUSTED,
            )
            and wi_sub.expires_at
            and wi_sub.expires_at > now
        )
        wi_active = bool(
            wi_has_period
            and wi_sub is not None
            and wi_sub.status == WhiteInternetStatus.ACTIVE
        )
        wi_limit = int(wi_sub.device_limit or 1) if wi_has_period and wi_sub else 0

        add_slot_price = None
        add_slot_gb = None
        if wi_has_period and wi_sub and wi_sub.device_limit < WHITE_INTERNET_MAX_DEVICE_LIMIT:
            raw_price, raw_gb = calculate_wi_add_slot_quote(
                wi_sub.expires_at, now=now
            )
            add_slot_price = int(raw_price)
            add_slot_gb = int(raw_gb)

        welcome_discount_eligible = await is_eligible_for_referral_first_discount(
            session, user.id
        )

        devices = await user_devices_repo.list_user_devices(
            session,
            user.id,
            wi_device_limit=wi_limit,
            std_device_limit=std_limit if std_active else 0,
        )
        referrals = await _get_referral_summary(
            session, user, bot_username=_resolve_bot_username(request)
        )
        referrals["welcome_discount_eligible"] = bool(welcome_discount_eligible)
        history_rows = await get_account_history(session, user_id=user.id, limit=30)

        std_pending_limit = getattr(vless_sub, "pending_device_limit", None) if vless_sub else None
        std_pending_from = getattr(vless_sub, "pending_from", None) if vless_sub else None
        eff_std_renew_limit = max(2, min(10, int(std_pending_limit or std_limit or 2)))
        std_autorenew_price = calculate_standard_price(eff_std_renew_limit, 30)

        pending_limit = wi_sub.pending_device_limit if wi_sub else None
        pending_from = wi_sub.pending_from if wi_sub else None
        eff_wi_renew_limit = max(
            1,
            min(
                WHITE_INTERNET_MAX_DEVICE_LIMIT,
                int(pending_limit or (wi_sub.device_limit if wi_sub else 1) or 1),
            ),
        )
        wi_autorenew_price = int(calculate_wi_tier_price(eff_wi_renew_limit))
        wi_available_bytes = (
            max(
                0,
                int(wi_sub.traffic_limit_bytes or 0)
                - max(
                    0,
                    int(wi_sub.traffic_used_bytes or 0)
                    - int(getattr(wi_sub, "traffic_overage_bytes", 0) or 0),
                ),
            )
            if wi_sub
            else 0
        )
        support_url = get_support_url()

        maint_val = await get_system_setting(session, "payments_maintenance_enabled", "false")
        payments_maintenance = str(maint_val).strip().lower() in ("1", "true", "yes", "on")

        raw_mtproto = await get_system_setting(session, "mtproto_proxy_url", "")
        tg_proxy_url = str(raw_mtproto).strip() if raw_mtproto and str(raw_mtproto).strip() else None

        effective_sub_token = vless_sub.token
        if wi_has_period and not std_active and wi_sub and wi_sub.token:
            effective_sub_token = wi_sub.token

        ny_event = await ny_event_service.get_user_ny_event_state(
            session,
            user,
            bot_username=_resolve_bot_username(request),
            debt_rub=bal.debt,
            devices_count=len(devices),
            active_friends=referrals.get("active_count"),
            now=now,
        )

        current_cycle = now.strftime("%Y-%m")
        monthly_traffic_bytes = (
            max(0, int(user.monthly_vless_bytes or 0))
            + max(0, int(user.monthly_wi_bytes or 0))
            if getattr(user, "traffic_cycle", None) == current_cycle
            else 0
        )

        pending_cutoff = now - timedelta(hours=2)
        paid_cutoff = now - timedelta(minutes=15)
        recent_order = await session.scalar(
            select(Order)
            .where(
                Order.user_id == user.id,
                Order.external_id.isnot(None),
                or_(
                    and_(Order.status == "pending", Order.created_at >= pending_cutoff),
                    and_(
                        Order.status == "paid",
                        Order.paid_at.isnot(None),
                        Order.paid_at >= paid_cutoff,
                    ),
                ),
            )
            .order_by(Order.created_at.desc())
            .limit(1)
        )
        latest_pending_order: dict[str, Any] | None = None
        if recent_order is not None:
            p_meta = recent_order.metadata_ if isinstance(recent_order.metadata_, dict) else {}
            p_auto = p_meta.get("auto_purchase") if isinstance(p_meta.get("auto_purchase"), dict) else {}
            latest_pending_order = {
                "order_id": str(recent_order.id),
                "status": recent_order.status,
                "service_type": recent_order.service_type,
                "target_service_type": p_auto.get("service_type") or recent_order.service_type,
                "amount_rub": int(recent_order.amount_rub or 0),
                "auto_purchase_status": p_meta.get("auto_purchase_status"),
                "auto_purchase_error": p_meta.get("auto_purchase_error"),
            }

        return web.json_response({
            "ok": True,
            "server_now": now.isoformat(),
            "user_profile": {
                "telegram_id": int(user.telegram_id),
                "first_name": user.first_name or "",
                "username": user.username or "",
                "created_at": user.created_at.isoformat() if user.created_at else None,
                "total_traffic_bytes": max(0, int(user.total_traffic_bytes or 0))
                + max(0, int(user.total_wi_traffic_bytes or 0)),
                "monthly_traffic_bytes": monthly_traffic_bytes,
            },
            "ny_event": ny_event,
            "grace_hours": VPN_ACCESS_GRACE_HOURS,
            "financial_hold": bool(getattr(user, "financial_hold", False)),
            "topup_blocked": bool(getattr(user, "topup_blocked", False)),
            "payments_maintenance": payments_maintenance,
            "support": {
                "support_url": support_url,
                "tos_url": TOS_AGREEMENT_URL,
                "privacy_url": PRIVACY_POLICY_URL,
                "tg_proxy_url": tg_proxy_url,
            },
            "balance": {
                "real": int(bal.real_available),
                "bonus": int(bal.bonus_available),
                "total": int(bal.available),
                "debt": int(bal.debt),
            },
            "subscription_url": _build_sub_url(effective_sub_token),
            "subscription_backup_url": _build_backup_sub_url(effective_sub_token),
            "standard": {
                "active": std_active,
                "in_grace": bool(
                    std_active
                    and vless_sub
                    and vless_sub.expires_at
                    and vless_sub.expires_at <= now
                ),
                "expires_at": vless_sub.expires_at.isoformat() if vless_sub and vless_sub.expires_at else None,
                "device_limit": int(std_limit),
                "auto_renew_enabled": bool(getattr(vless_sub, "auto_renew_enabled", False)) if vless_sub else False,
                "pending_device_limit": std_pending_limit,
                "pending_from": std_pending_from.isoformat() if std_pending_from else None,
                "autorenew_price_rub": std_autorenew_price,
            },
            "wi": {
                "active": wi_active,
                "has_period": wi_has_period,
                "status": wi_sub.status if wi_sub else "none",
                "expires_at": wi_sub.expires_at.isoformat() if wi_sub and wi_sub.expires_at else None,
                "device_limit": int(wi_sub.device_limit or 0) if wi_sub else 0,
                "traffic_used_bytes": int(wi_sub.traffic_used_bytes or 0) if wi_sub else 0,
                "traffic_limit_bytes": int(wi_sub.traffic_limit_bytes or 0) if wi_sub else 0,
                "available_traffic_bytes": wi_available_bytes,
                "auto_renew_enabled": bool(getattr(wi_sub, "auto_renew_enabled", False)) if wi_sub else False,
                "pending_device_limit": pending_limit,
                "pending_from": pending_from.isoformat() if pending_from else None,
                "add_slot_price_rub": add_slot_price,
                "add_slot_gb": add_slot_gb,
                "autorenew_price_rub": wi_autorenew_price,
            },
            "pricing": {
                "min_topup_rub": int(MIN_TOPUP_RUB),
                "standard_devices_min": 2,
                "standard_devices_max": 10,
                "standard_durations": [7, 30, 90],
                "standard_plans": {
                    str(days): {"base_rub": int(base), "step_rub": int(step)}
                    for days, (base, step) in sorted(STANDARD_PLANS.items())
                },
                "wi_base_price_rub": int(WHITE_INTERNET_BASE_PRICE_RUB),
                "wi_base_traffic_gb": max(1, int(WHITE_INTERNET_BASE_TRAFFIC_BYTES // (1024**3))),
                "wi_extra_device_price_rub": int(WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB),
                "wi_max_devices": WHITE_INTERNET_MAX_DEVICE_LIMIT,
                "wi_topup_packs": [
                    {"gb": int(gb), "price_rub": int(price)}
                    for gb, price in sorted(WHITE_INTERNET_TOPUP_PACKS.items())
                ],
            },
            "devices": devices,
            "referrals": referrals,
            "history": [_serialize_ledger_entry(e) for e in history_rows],
            "latest_pending_order": latest_pending_order,
        })


async def api_user_standard_quote_handler(request: web.Request) -> web.Response:
    """Calculate Standard tariff price or change quote for target devices and duration."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    payload, parse_err = await _parse_json_model(request, StandardQuotePayload)
    if parse_err is not None or payload is None:
        return parse_err  # type: ignore[return-value]

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        bal = await get_account_balance(session, user_id=user.id)
        quote = await OrderService.quote_standard_change(
            session,
            user.id,
            payload.device_limit,
            payload.duration_days,
            operation=payload.operation,
        )
        amount_rub = int(quote.get("due_rub") or 0)
        split = _calc_payment_split(amount_rub, int(bal.real_available), int(bal.bonus_available), True)
        return web.json_response({"ok": True, "price_rub": amount_rub, "amount_rub": amount_rub, **quote, **split})


def _safe_user_error_response(exc: Exception, *, default_msg: str = "Не удалось выполнить операцию") -> web.Response:
    """Return user-safe error JSON without leaking internal DB/network exception details."""
    safe_types = (
        order_service.AccountDebtBlockedError,
        order_service.FinancialHoldBlockedError,
        order_service.PaymentRetryRequiredError,
    )
    is_safe = type(exc) is ValueError or isinstance(exc, safe_types)
    msg = str(exc) if is_safe else default_msg
    return web.json_response({"ok": False, "error": msg}, status=400)


async def _execute_checkout(
    request: web.Request,
    ctx: Any,
    action_label: str,
    **checkout_kwargs: Any,
) -> web.Response:
    try:
        async with session_scope() as session:
            user = await _ensure_user(session, ctx)
            extra_kwargs = dict(checkout_kwargs)
            if getattr(ctx, "auth_method", "telegram") == "web_session" and "return_url" not in extra_kwargs:
                settings = get_settings()
                base_url = web_auth_service.build_web_app_base_url(
                    settings.DOMAIN,
                    allow_local_http=settings.ALLOW_LOCAL_HTTP,
                )
                extra_kwargs["return_url"] = f"{base_url}/app?startapp=paid"
            try:
                res = await OrderService.checkout_order(
                    session,
                    user_id=user.id,
                    bot_username=_resolve_bot_username(request),
                    **extra_kwargs,
                )
            except order_service.PaymentCreationAmbiguousError as exc:
                logger.warning("%s ambiguous gateway state for %s: %s", action_label, ctx.telegram_id, exc)
                return web.json_response(
                    {
                        "ok": False,
                        "error": "Платёжный шлюз долго отвечает. Если деньги списались, они зачислятся на баланс автоматически.",
                    },
                    status=503,
                )
            return web.json_response({"ok": True, **res})
    except order_service.ServiceUnavailableError as exc:
        logger.warning("%s unavailable for %s: %s", action_label, ctx.telegram_id, exc)
        return web.json_response({"ok": False, "error": str(exc)}, status=503)
    except Exception as exc:
        logger.warning("%s error for %s: %s", action_label, ctx.telegram_id, exc)
        return _safe_user_error_response(exc)


async def api_user_standard_checkout_handler(request: web.Request) -> web.Response:
    """Purchase or extend Standard subscription with bonus-first balance + card/SBP fallback."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    payload, parse_err = await _parse_json_model(request, StandardCheckoutPayload)
    if parse_err is not None or payload is None:
        return parse_err  # type: ignore[return-value]

    return await _execute_checkout(
        request,
        ctx,
        "Standard checkout",
        service_type="standard",
        operation=payload.operation,
        device_limit=payload.device_limit,
        duration_days=payload.duration_days,
        use_balance=payload.use_balance,
        idempotency_key=payload.idempotency_key,
    )


async def api_user_standard_downgrade_handler(request: web.Request) -> web.Response:
    """Schedule deferred Standard device-limit downgrade at period end."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    payload, parse_err = await _parse_json_model(request, StandardDowngradePayload)
    if parse_err is not None or payload is None:
        return parse_err  # type: ignore[return-value]

    try:
        async with session_scope() as session:
            user = await _ensure_user(session, ctx)
            res = await OrderService.schedule_standard_downgrade(
                session, user.id, payload.target_device_limit
            )
            return web.json_response({"ok": True, **res})
    except order_service.ServiceUnavailableError as exc:
        logger.warning("Standard downgrade unavailable for %s: %s", ctx.telegram_id, exc)
        return web.json_response({"ok": False, "error": str(exc)}, status=503)
    except Exception as exc:
        logger.warning("Standard downgrade error for %s: %s", ctx.telegram_id, exc)
        return _safe_user_error_response(exc)


async def api_user_standard_downgrade_cancel_handler(request: web.Request) -> web.Response:
    """Cancel scheduled deferred Standard device-limit downgrade."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    try:
        async with session_scope() as session:
            user = await _ensure_user(session, ctx)
            res = await OrderService.cancel_standard_downgrade(session, user.id)
            return web.json_response({"ok": True, **res})
    except Exception as exc:
        logger.warning("Standard downgrade cancel error for %s: %s", ctx.telegram_id, exc)
        return _safe_user_error_response(exc)


async def api_user_wi_checkout_handler(request: web.Request) -> web.Response:
    """Buy, renew, add device slot, or top up traffic for the high-resilience option."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    payload, parse_err = await _parse_json_model(request, WiCheckoutPayload)
    if parse_err is not None or payload is None:
        return parse_err  # type: ignore[return-value]

    op_map = {
        "buy": "purchase",
        "renew": "renew",
        "add_slot": "add_device_slot",
        "topup": "topup",
    }
    return await _execute_checkout(
        request,
        ctx,
        "WI checkout",
        service_type="white_internet",
        operation=op_map[payload.action],
        device_limit=payload.device_limit,
        gb=payload.gb,
        use_balance=payload.use_balance,
        idempotency_key=payload.idempotency_key,
    )


async def api_user_wi_downgrade_handler(request: web.Request) -> web.Response:
    """Schedule deferred device-limit downgrade for the high-resilience option."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    payload, parse_err = await _parse_json_model(request, WiDowngradePayload)
    if parse_err is not None or payload is None:
        return parse_err  # type: ignore[return-value]

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        ok, msg, _sub = await WhiteInternetService.schedule_wi_downgrade(
            session, user.id, payload.target_device_limit
        )
        if not ok:
            return web.json_response({"ok": False, "error": msg}, status=400)
        return web.json_response({"ok": True, "message": msg})


async def api_user_wi_downgrade_cancel_handler(request: web.Request) -> web.Response:
    """Cancel scheduled deferred downgrade before expiration date."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        ok, msg, _sub = await WhiteInternetService.cancel_wi_downgrade(session, user.id)
        if not ok:
            return web.json_response({"ok": False, "error": msg}, status=400)
        return web.json_response({"ok": True, "message": msg})


async def api_user_topup_handler(request: web.Request) -> web.Response:
    """Create a balance top-up payment (minimum 20 RUB)."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    payload, parse_err = await _parse_json_model(request, TopupPayload)
    if parse_err is not None or payload is None:
        return parse_err  # type: ignore[return-value]

    return await _execute_checkout(
        request,
        ctx,
        "Topup",
        service_type="topup",
        amount_rub=Decimal(payload.amount_rub),
        use_balance=False,
        idempotency_key=payload.idempotency_key,
    )


def _serialize_order_check_response(order: Order) -> dict[str, Any]:
    meta = order.metadata_ if isinstance(order.metadata_, dict) else {}
    return {
        "ok": True,
        "order_id": str(order.id),
        "status": order.status,
        "service_type": order.service_type,
        "amount_rub": int(order.amount_rub or 0),
        "auto_purchase_status": meta.get("auto_purchase_status"),
        "auto_purchase_error": meta.get("auto_purchase_error"),
        "purchase_order_id": meta.get("purchase_order_id"),
    }


async def api_user_order_check_handler(request: web.Request) -> web.Response:
    """Check pending external payment status and settle immediately if paid."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    raw_order_id = unquote(request.match_info.get("order_id", "")).strip()
    try:
        order_uuid = uuid.UUID(raw_order_id)
    except ValueError:
        return web.json_response({"ok": False, "error": "Некорректный идентификатор заказа"}, status=400)

    cooldown_key = (ctx.telegram_id, str(order_uuid))
    now_mono = time.monotonic()
    last_check = _ORDER_CHECK_COOLDOWN.get(cooldown_key)
    on_cooldown = last_check is not None and (now_mono - last_check) < 5.0
    if not on_cooldown:
        _ORDER_CHECK_COOLDOWN[cooldown_key] = now_mono

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        order = await session.scalar(
            select(Order).where(Order.id == order_uuid, Order.user_id == user.id)
        )
        if order is None:
            return web.json_response({"ok": False, "error": "Заказ не найден"}, status=404)
        if on_cooldown or order.status != "pending" or not order.external_id:
            return web.json_response(_serialize_order_check_response(order))
        user_id = user.id
        external_id = order.external_id
        payment_method = order.payment_method
        service_type = order.service_type
        order_amount_rub = int(order.amount_rub or 0)

    try:
        gateway = get_payment_gateway(payment_method)
        status_res = await gateway.check_payment_status(external_id)
    except Exception as exc:
        logger.warning("Mini App order %s gateway check error: %s", order_uuid, exc)
        return web.json_response({
            "ok": True,
            "order_id": str(order_uuid),
            "status": "pending",
            "service_type": service_type,
            "amount_rub": order_amount_rub,
            "auto_purchase_status": None,
            "auto_purchase_error": None,
            "purchase_order_id": None,
        })

    any_refund = bool(
        getattr(status_res, "is_refunded", False)
        or getattr(status_res, "is_partial_refund", False)
    )
    mismatch_reason = getattr(status_res, "mismatch_reason", None)
    if not (
        status_res.is_paid
        or status_res.is_canceled
        or any_refund
        or mismatch_reason
    ):
        return web.json_response({
            "ok": True,
            "order_id": str(order_uuid),
            "status": "pending",
            "service_type": service_type,
            "amount_rub": order_amount_rub,
            "auto_purchase_status": None,
            "auto_purchase_error": None,
            "purchase_order_id": None,
        })

    admin_alert_info = None
    refund_alert_info = None
    notify_order_info: tuple[uuid.UUID, int] | None = None
    try:
        from services.order_notifications import build_refund_alert_info_from_order

        async with session_scope() as session:
            await order_service.acquire_user_account_lock(session, user_id)
            await session.scalar(
                select(User.id).where(User.id == user_id).with_for_update()
            )
            locked = await session.scalar(
                select(Order)
                .where(Order.id == order_uuid, Order.user_id == user_id)
                .with_for_update()
            )
            if locked is None:
                return web.json_response({"ok": False, "error": "Заказ не найден"}, status=404)
            target_order = locked
            if locked.status == "pending":
                apply_res = await order_service.OrderService.apply_gateway_status(
                    session,
                    locked,
                    status_res,
                    external_id=external_id,
                    source="miniapp_order_check",
                )
                target_order = apply_res.order
                if apply_res.refund_alert_needed:
                    refund_alert_info = build_refund_alert_info_from_order(
                        target_order, fallback_payment_id=external_id
                    )
                if apply_res.newly_paid:
                    notify_order_info = (target_order.id, target_order.user_id)
                admin_alert_info = apply_res.manual_review_alert
            response_payload = _serialize_order_check_response(target_order)
    except Exception as exc:
        logger.warning("Mini App order %s check fulfillment error: %s", order_uuid, exc)
        return web.json_response({"ok": False, "error": "Внутренняя ошибка сервера"}, status=500)

    bot = request.app.get("bot") if hasattr(request, "app") else None
    if notify_order_info and bot:
        n_order_id, n_user_id = notify_order_info
        try:
            from services.order_notifications import is_notify_pending, mark_notified
            from services.workers.credit_notifications import notify_order_credited

            async with session_scope() as notify_session:
                db_order = await notify_session.scalar(
                    select(Order).where(Order.id == n_order_id).with_for_update()
                )
                db_user = await notify_session.get(User, n_user_id)
                if db_order and db_user and is_notify_pending(db_order):
                    delivered = await notify_order_credited(
                        bot, notify_session, db_order, db_user
                    )
                    if delivered:
                        mark_notified(db_order)
                        await notify_session.flush()
        except Exception as exc:
            logger.warning(
                "Could not deliver immediate credit notification on order check %s: %s",
                n_order_id,
                exc,
            )
    if refund_alert_info and bot:
        from services.workers.credit_notifications import send_rich_refund_admin_alert

        await send_rich_refund_admin_alert(
            bot,
            refund_alert_info=refund_alert_info,
            request_id=f"check-{str(order_uuid)[:8]}",
        )
    elif admin_alert_info and bot:
        try:
            from bot import texts
            from utils.telegram import safe_send_message

            alert_text = texts.ADMIN_ALERT_ORDER_REQUIRES_MANUAL_REVIEW.format(
                order_id=html.escape(str(admin_alert_info["order_id"])),
                amount_rub=html.escape(str(admin_alert_info["amount_rub"])),
                mismatch=html.escape(str(admin_alert_info["mismatch"])),
            )
            for aid in get_settings().ADMIN_IDS:
                try:
                    await safe_send_message(bot, aid, alert_text, parse_mode="HTML")
                except Exception as exc:
                    logger.warning(
                        "Failed to send order check mismatch alert to admin %s: %s",
                        aid,
                        exc,
                    )
        except Exception as exc:
            logger.warning("Failed to send order check mismatch alerts: %s", exc)

    return web.json_response(response_payload)


async def api_user_auto_renew_handler(request: web.Request) -> web.Response:
    """Toggle balance auto-renewal flag for Standard or WI."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    payload, parse_err = await _parse_json_model(request, AutoRenewPayload)
    if parse_err is not None or payload is None:
        return parse_err  # type: ignore[return-value]

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        if payload.scope == "wi":
            wi_sub = await get_subscription_by_user_id(session, user.id)
            if wi_sub is None:
                return web.json_response({"ok": False, "error": "Подписка не найдена"}, status=404)
            await OrderService.set_auto_renew(
                session, user.id, white_internet=payload.enabled
            )
            return web.json_response({"ok": True, "scope": "wi", "enabled": payload.enabled})

        await OrderService.set_auto_renew(session, user.id, standard=payload.enabled)
        return web.json_response({"ok": True, "scope": "standard", "enabled": payload.enabled})


async def api_user_device_delete_handler(request: web.Request) -> web.Response:
    """Remove a bound HWID device and rotate internal client UUIDs without changing public token."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    hwid = unquote(request.match_info.get("hwid", "")).strip()
    if not hwid or len(hwid) > 128:
        return web.json_response({"ok": False, "error": "Invalid HWID"}, status=400)

    last_del = _DEVICE_DELETE_COOLDOWN.get(ctx.telegram_id)
    now_mono = time.monotonic()
    if last_del is not None and (now_mono - last_del) < 1.0:
        return web.json_response(
            {
                "ok": False,
                "error": "Подождите секунду перед следующим действием.",
            },
            status=429,
        )
    _DEVICE_DELETE_COOLDOWN[ctx.telegram_id] = now_mono

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        deleted = await user_devices_repo.delete_user_device(session, user.id, hwid)
        if deleted is None:
            return web.json_response({"ok": False, "error": "Устройство не найдено"}, status=404)

        deleted_uuid = getattr(deleted, "device_uuid", None)
        vless_sub = await vless_subscription_repo.get_subscription_by_user_id(session, user.id)
        wi_sub = await white_internet_repo.get_subscription_by_user_id(session, user.id)
        if wi_sub is not None:
            wi_sub = await white_internet_repo.get_subscription_with_lock(session, wi_sub.id) or wi_sub

        if deleted_uuid:
            sub_id = vless_sub.id if vless_sub else None
            if vless_sub is not None:
                await vless_subscription_repo.add_pending_revocation_uuids(session, vless_sub.id, [deleted_uuid])
                await vless_subscription_repo.clear_active_pending_revocations(session, vless_sub)
            sub_ver = getattr(vless_sub, "version", None) if vless_sub else None

            VlessSubscriptionService.deprovision_background(
                deleted_uuid,
                version=sub_ver,
                sub_id=sub_id,
                session=session,
                services=("vless",),
            )
            VlessSubscriptionService.ensure_synced_background(user.id, session=session)

            if wi_sub is not None:
                await WhiteInternetService.revoke_device_uuids(
                    session,
                    wi_sub,
                    [deleted_uuid],
                    context="user_device_delete",
                    reason="device_delete",
                    sync_remaining=True,
                    clear_active_revocations=True,
                )
        else:
            if vless_sub is not None:
                await vless_subscription_repo.clear_active_pending_revocations(session, vless_sub)
            if wi_sub is not None:
                await white_internet_repo.clear_active_pending_revocations(session, wi_sub)

        return web.json_response({"ok": True})


async def api_user_devices_reset_handler(request: web.Request) -> web.Response:
    """Remove all bound HWID devices for user and deprovision all internal client UUIDs."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    last_del = _DEVICE_DELETE_COOLDOWN.get(ctx.telegram_id)
    now_mono = time.monotonic()
    if last_del is not None and (now_mono - last_del) < 1.0:
        return web.json_response(
            {
                "ok": False,
                "error": "Подождите секунду перед следующим действием.",
            },
            status=429,
        )
    _DEVICE_DELETE_COOLDOWN[ctx.telegram_id] = now_mono

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        deleted_devices = await user_devices_repo.delete_all_user_devices(session, user.id)
        if not deleted_devices:
            return web.json_response({"ok": True, "deleted_count": 0})

        deleted_uuids = [
            getattr(d, "device_uuid", None)
            for d in deleted_devices
            if getattr(d, "device_uuid", None)
        ]

        if deleted_uuids:
            vless_sub = await vless_subscription_repo.get_subscription_by_user_id(session, user.id)
            sub_id = vless_sub.id if vless_sub else None
            if vless_sub is not None:
                await vless_subscription_repo.add_pending_revocation_uuids(
                    session, vless_sub.id, deleted_uuids
                )
            sub_ver = getattr(vless_sub, "version", None) if vless_sub else None

            for u in deleted_uuids:
                VlessSubscriptionService.deprovision_background(
                    u,
                    version=sub_ver,
                    sub_id=sub_id,
                    session=session,
                    services=("vless",),
                )
            VlessSubscriptionService.ensure_synced_background(user.id, session=session)

            wi_sub = await white_internet_repo.get_subscription_by_user_id(session, user.id)
            if wi_sub is not None:
                await WhiteInternetService.revoke_device_uuids(
                    session,
                    wi_sub,
                    deleted_uuids,
                    context="user_devices_reset",
                    reason="devices_reset",
                    sync_remaining=False,
                )

        return web.json_response({"ok": True, "deleted_count": len(deleted_devices)})


async def api_user_device_priority_handler(request: web.Request) -> web.Response:
    """Update manual high-resilience slot priority for a bound HWID device."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    hwid = unquote(request.match_info.get("hwid", "")).strip()
    if not hwid or len(hwid) > 128:
        return web.json_response({"ok": False, "error": "Invalid HWID"}, status=400)

    payload, parse_err = await _parse_json_model(request, DevicePriorityPayload)
    if parse_err is not None or payload is None:
        return parse_err  # type: ignore[return-value]

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        updated = await user_devices_repo.set_device_bi_priority(
            session,
            user.id,
            hwid,
            payload.priority,
            replace_hwid=payload.replace_hwid,
        )
        if not updated:
            return web.json_response({"ok": False, "error": "Устройство не найдено"}, status=404)

        wi_sub = await white_internet_repo.get_subscription_by_user_id(session, user.id)
        if wi_sub is not None and wi_sub.status == WhiteInternetStatus.ACTIVE:
            wi_sub = await white_internet_repo.get_subscription_with_lock(session, wi_sub.id) or wi_sub
            wi_limit = max(1, int(getattr(wi_sub, "device_limit", 1) or 1))
            devs = await user_devices_repo.list_user_devices(
                session, user.id, wi_device_limit=wi_limit
            )
            assigned_uuids = [
                str(d["device_uuid"])
                for d in devs
                if d.get("is_bi_assigned") and d.get("device_uuid")
            ]
            displaced_uuids = [
                str(d["device_uuid"])
                for d in devs
                if not d.get("is_bi_assigned") and d.get("device_uuid") and d["device_uuid"] != wi_sub.uuid
            ]
            for u_on in assigned_uuids:
                await white_internet_repo.pop_pending_revoked_uuid(session, wi_sub.id, u_on)
            if displaced_uuids:
                await white_internet_repo.add_pending_revocation_uuids(
                    session, wi_sub.id, displaced_uuids
                )
            wi_sub.desired_version = (wi_sub.desired_version or 1) + 1
            await session.flush()
            await WhiteInternetService.queue_inline_sync(
                session,
                wi_sub,
                reason="bi_priority",
                force=True,
            )

        return web.json_response({"ok": True, "priority": payload.priority})


async def api_user_device_std_priority_handler(request: web.Request) -> web.Response:
    """Update manual Standard slot priority for a bound HWID device."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    hwid = unquote(request.match_info.get("hwid", "")).strip()
    if not hwid or len(hwid) > 128:
        return web.json_response({"ok": False, "error": "Invalid HWID"}, status=400)

    payload, parse_err = await _parse_json_model(request, DevicePriorityPayload)
    if parse_err is not None or payload is None:
        return parse_err  # type: ignore[return-value]

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        updated = await user_devices_repo.set_device_std_priority(
            session,
            user.id,
            hwid,
            payload.priority,
            replace_hwid=payload.replace_hwid,
        )
        if not updated:
            return web.json_response({"ok": False, "error": "Устройство не найдено"}, status=404)

        vless_sub = await vless_subscription_repo.get_subscription_by_user_id(session, user.id)
        if vless_sub is not None and SubscriptionService.check_vpn_access(user, vless_sub=vless_sub):
            std_limit = max(1, await SubscriptionService.get_effective_device_limit(session, user) or 2)
            devs = await user_devices_repo.list_user_devices(
                session, user.id, std_device_limit=std_limit
            )
            assigned_uuids = [
                str(d["device_uuid"])
                for d in devs
                if d.get("is_std_assigned") and d.get("device_uuid")
            ]
            displaced_uuids = [
                str(d["device_uuid"])
                for d in devs
                if not d.get("is_std_assigned") and d.get("device_uuid")
            ]
            for u_on in assigned_uuids:
                await vless_subscription_repo.pop_pending_revoked_uuid(session, vless_sub.id, u_on)
            if displaced_uuids:
                await vless_subscription_repo.add_pending_revocation_uuids(
                    session, vless_sub.id, displaced_uuids
                )
            vless_sub.version = (vless_sub.version or 1) + 1
            await session.flush()
            VlessSubscriptionService.ensure_synced_background(user.id, session=session)

        return web.json_response({"ok": True, "priority": payload.priority})


async def api_user_ny_event_view_handler(request: web.Request) -> web.Response:
    """Record that the user opened the seasonal year-in-review story."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        recorded = await ny_event_service.mark_wrapped_viewed(session, user)

    return web.json_response({"ok": True, "recorded": recorded})


async def api_user_ny_event_open_box_handler(request: web.Request) -> web.Response:
    """Atomically draw and credit the user's one-time seasonal bonus gift box."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    try:
        async with session_scope() as session:
            user = await _ensure_user(session, ctx)
            result = await ny_event_service.open_ny_gift_box(session, user)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)

    return web.json_response({"ok": True, **result})


async def api_me_handler(request: web.Request) -> web.Response:
    """Return authenticated Telegram Mini App user role."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    display_name = " ".join(part for part in (ctx.first_name, ctx.last_name) if part).strip()
    is_admin_effective = bool(ctx.is_admin and ctx.auth_method == "telegram")
    return apply_api_security_headers(
        web.json_response({
            "ok": True,
            "auth_method": ctx.auth_method,
            "user": {
                "telegram_id": ctx.telegram_id,
                "name": display_name or (f"@{ctx.username}" if ctx.username else str(ctx.telegram_id)),
                "username": ctx.username,
                "is_admin": is_admin_effective,
                "auth_method": ctx.auth_method,
            },
        })
    )


async def api_user_web_link_handler(request: web.Request) -> web.Response:
    """Issue a one-time 10-minute browser login URL (Telegram Mini App only)."""
    ctx, err_resp = await require_authenticated_user(request, allow_web_session=False)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    link_rate_err = check_web_link_rate_limit(request)
    if link_rate_err is not None:
        return link_rate_err

    settings = get_settings()
    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        res = await web_auth_service.issue_web_login_link(
            session,
            user_id=user.id,
            domain=settings.DOMAIN,
            allow_local_http=settings.ALLOW_LOCAL_HTTP,
        )

    return apply_api_security_headers(web.json_response({"ok": True, **res}))


async def api_auth_exchange_handler(request: web.Request) -> web.Response:
    """Exchange a one-time browser login token for a 60-day HttpOnly session cookie."""
    rate_err = check_web_auth_exchange_rate_limit(request)
    if rate_err is not None:
        return rate_err

    sec_err = check_browser_request_security(request, require_csrf=True)
    if sec_err is not None:
        return sec_err

    payload, parse_err = await _parse_json_model(request, WebAuthExchangePayload)
    if parse_err is not None or payload is None:
        return apply_api_security_headers(parse_err)  # type: ignore[arg-type]

    previous_cookie = extract_web_session_cookie(request)
    async with session_scope() as session:
        exchanged = await web_auth_service.exchange_web_login_token(
            session,
            raw_token=payload.token,
            user_agent=request.headers.get("User-Agent"),
            previous_cookie_token=previous_cookie,
        )

    if exchanged is None:
        return apply_api_security_headers(
            web.json_response(
                {
                    "ok": False,
                    "error": "Ссылка для входа недействительна или уже использована.",
                    "code": "web_token_invalid",
                },
                status=401,
            )
        )

    raw_session, web_sess, _user = exchanged
    is_local = is_local_http_request(request)
    cookie_name = web_auth_service.get_session_cookie_name(allow_insecure_http=is_local)
    resp = apply_api_security_headers(
        web.json_response(
            {
                "ok": True,
                "expires_at": web_sess.expires_at.isoformat(),
                "device_label": web_sess.device_label,
            }
        )
    )
    resp.set_cookie(
        cookie_name,
        raw_session,
        max_age=web_auth_service.WEB_SESSION_TTL_DAYS * 86400,
        path="/",
        httponly=True,
        secure=not is_local,
        samesite="Lax",
    )
    return resp


async def api_user_web_sessions_list_handler(request: web.Request) -> web.Response:
    """List active browser sessions for the authenticated user."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        sessions = await web_auth_service.list_user_web_sessions(
            session,
            user_id=user.id,
            current_session_id=ctx.web_session_id,
        )

    return apply_api_security_headers(
        web.json_response(
            {
                "ok": True,
                "auth_method": ctx.auth_method,
                "sessions": sessions,
            }
        )
    )


async def api_user_web_sessions_logout_handler(request: web.Request) -> web.Response:
    """Revoke the current browser session and clear client cookie/storage."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    revoked = False
    if ctx.auth_method == "web_session" and ctx.web_session_id is not None:
        async with session_scope() as session:
            user = await _ensure_user(session, ctx)
            revoked = await web_auth_service.revoke_current_web_session(
                session,
                session_id=ctx.web_session_id,
                user_id=user.id,
            )

    resp = apply_api_security_headers(web.json_response({"ok": True, "revoked": revoked}))
    if ctx.auth_method == "web_session":
        clear_web_session_cookie(resp, request, include_clear_site_data=True)
    return resp


async def api_user_web_sessions_logout_all_handler(request: web.Request) -> web.Response:
    """Revoke all active browser sessions for the user."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    async with session_scope() as session:
        user = await _ensure_user(session, ctx)
        revoked_count = await web_auth_service.revoke_all_web_sessions(
            session,
            user_id=user.id,
        )

    resp = apply_api_security_headers(
        web.json_response({"ok": True, "revoked_count": revoked_count})
    )
    if ctx.auth_method == "web_session":
        clear_web_session_cookie(resp, request, include_clear_site_data=True)
    return resp


async def api_user_ny_event_friend_pass_handler(request: web.Request) -> web.Response:
    """Create or return the user's single 7-day Standard guest pass link for a friend."""
    ctx, err_resp = await require_authenticated_user(request)
    if err_resp is not None or ctx is None:
        return err_resp  # type: ignore[return-value]

    bot_username = _resolve_bot_username(request)
    try:
        async with session_scope() as session:
            user = await _ensure_user(session, ctx)
            result = await ny_event_service.create_friend_gift_pass(
                session, user, bot_username=bot_username
            )
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)

    return web.json_response({"ok": True, **result})
