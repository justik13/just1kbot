"""Admin HTTP handler for user adjustments (balance, debt forgiveness, subscriptions, traffic, restrictions)."""

from __future__ import annotations

import html
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from aiohttp import web
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.miniapp.admin_common import (
    parse_json_model,
    parse_positive_int,
    queue_user_notification,
    queue_wi_deprovision_all,
    queue_wi_inline_sync,
    safe_admin_error_response,
)
from bot.miniapp.auth import MiniAppUserContext, require_admin_user
from bot.miniapp.schemas import AdminUserAdjustPayload
from config import constants
from config.enums import (
    AccountLedgerEntryType,
    AdminAuditAction,
    WhiteInternetStatus,
)
from database.connection import session_scope
from database.models import AccountLedgerEntry, Order, User
from database.repositories import vless_subscription_repo, white_internet_repo
from database.repositories.account_ledger_repo import (
    AccountLedgerError,
    create_admin_adjustment,
    create_order_refund_debit,
    forgive_real_debt,
    get_account_balance,
)
from database.repositories.vless_subscription_repo import get_or_create_subscription
from database.repositories.white_internet_repo import get_subscription_by_user_id
from services.audit_service import AuditService
from services.order_service import acquire_user_account_lock
from services.subscription import SubscriptionService
from services.vless_subscription_service import VlessSubscriptionService
from services.white_internet_service import WhiteInternetService
from utils.datetime_helpers import now_utc


async def _lock_active_user(session: AsyncSession, user_id: int) -> User | None:
    await acquire_user_account_lock(session, user_id)
    return (
        await session.execute(
            select(User)
            .where(User.id == user_id, User.is_deleted.is_(False))
            .with_for_update()
        )
    ).scalar_one_or_none()


async def _adjust_balance(
    session: AsyncSession,
    request: web.Request,
    ctx: MiniAppUserContext,
    user: User,
    payload: AdminUserAdjustPayload,
    note: str,
) -> web.Response:
    if payload.amount_rub is None:
        return web.json_response({"ok": False, "error": "Не указана сумма корректировки"}, status=400)
    await acquire_user_account_lock(session, user.id)
    bal_before = await get_account_balance(session, user_id=user.id, for_update=True)

    default_desc = "Бонусное пополнение (админ)" if payload.amount_rub > 0 else "Списание администратором"
    clean_idem = (payload.idempotency_key or "").strip()
    try:
        _entry, created = await create_admin_adjustment(
            session,
            user_id=user.id,
            signed_amount=payload.amount_rub,
            idempotency_key=f"miniapp:admin:{ctx.telegram_id}:{user.id}:{clean_idem or uuid4().hex}",
            metadata={
                "source": "miniapp_admin",
                "admin_telegram_id": ctx.telegram_id,
                "description": note or default_desc,
            },
        )
    except (AccountLedgerError, ValueError) as exc:
        return safe_admin_error_response(exc)
    bal_after = await get_account_balance(session, user_id=user.id)
    if created:
        await AuditService.log_action(
            session,
            admin_id=ctx.telegram_id,
            action=(
                AdminAuditAction.ADMIN_BALANCE_TOPUP
                if payload.amount_rub >= 0
                else AdminAuditAction.ADMIN_BALANCE_DEDUCT
            ),
            target_type="user",
            target_id=user.id,
            details={
                "amount_rub": payload.amount_rub,
                "before": {
                    "real_balance": int(bal_before.real_available),
                    "bonus_balance": int(bal_before.bonus_available),
                    "total_balance": int(bal_before.available),
                },
                "after": {
                    "real_balance": int(bal_after.real_available),
                    "bonus_balance": int(bal_after.bonus_available),
                    "total_balance": int(bal_after.available),
                },
                "note": note or default_desc,
            },
        )
        bot = request.app.get("bot")
        should_notify = True if payload.notify_user is None else bool(payload.notify_user)
        if should_notify and bot is not None and payload.amount_rub != 0:
            sign_word = "начислено" if payload.amount_rub > 0 else "списано"
            msg_text = (
                f"Администратор изменил ваш бонусный баланс: "
                f"{sign_word} {abs(payload.amount_rub)} ₽.\n"
                f"Текущий баланс: {int(bal_after.available)} ₽."
            )
            if payload.send_note_to_user and note:
                msg_text += f"\nКомментарий: {html.escape(note)}"
            queue_user_notification(
                session,
                bot,
                user_id=user.id,
                telegram_id=user.telegram_id,
                text=msg_text,
            )
    return web.json_response({
        "ok": True,
        "action": "balance",
        "real_balance": int(bal_after.real_available),
        "bonus_balance": int(bal_after.bonus_available),
        "total_balance": int(bal_after.available),
        "message": f"Баланс обновлён ({payload.amount_rub:+d} ₽)",
    })


async def _adjust_forgive_debt(
    session: AsyncSession,
    _request: web.Request,
    ctx: MiniAppUserContext,
    user: User,
    payload: AdminUserAdjustPayload,
    note: str,
) -> web.Response:
    await acquire_user_account_lock(session, user.id)
    bal_before = await get_account_balance(session, user_id=user.id, for_update=True)
    clean_idem = (payload.idempotency_key or "").strip()
    idem_key = (
        f"miniapp:admin:forgive_debt:{ctx.telegram_id}:{user.id}:{clean_idem}"
        if clean_idem
        else None
    )
    if idem_key is not None:
        existing_entry = await session.scalar(
            select(AccountLedgerEntry).where(AccountLedgerEntry.idempotency_key == idem_key)
        )
        if existing_entry is not None:
            existing_meta = (
                existing_entry.metadata_
                if isinstance(existing_entry.metadata_, dict)
                else {}
            )
            if "requested_amount_rub" in existing_meta:
                requested_mismatch = existing_meta["requested_amount_rub"] != payload.amount_rub
            else:
                requested_cap = (
                    Decimal(payload.amount_rub).quantize(Decimal("1.00"))
                    if payload.amount_rub is not None
                    else None
                )
                requested_mismatch = (
                    requested_cap is not None and requested_cap < existing_entry.amount
                )
            if (
                existing_entry.user_id != user.id
                or existing_entry.entry_type != AccountLedgerEntryType.PAYMENT_CREDIT
                or existing_entry.bucket != "real"
                or existing_meta.get("source") != "admin_debt_forgiveness"
                or existing_meta.get("admin_telegram_id") != ctx.telegram_id
                or (existing_meta.get("note") or None) != (note or None)
                or requested_mismatch
            ):
                return web.json_response(
                    {"ok": False, "error": "Конфликт повторного запроса"},
                    status=400,
                )
            forgiven_rub = int(existing_entry.amount)
            return web.json_response({
                "ok": True,
                "action": "forgive_debt",
                "forgiven_rub": forgiven_rub,
                "debt": int(bal_before.debt),
                "real_balance": int(bal_before.real_available),
                "total_balance": int(bal_before.available),
                "financial_hold": bool(user.financial_hold),
                "message": f"Долг погашен на {forgiven_rub} ₽",
            })

    if bal_before.debt <= 0:
        return web.json_response(
            {"ok": False, "error": "У пользователя нет задолженности"},
            status=400,
        )
    forgive_amount = bal_before.debt.quantize(Decimal("1.00"))
    if payload.amount_rub is not None:
        forgive_amount = min(forgive_amount, Decimal(payload.amount_rub).quantize(Decimal("1.00")))
    forgive_rub = int(forgive_amount)
    if forgive_rub < 1:
        return web.json_response(
            {"ok": False, "error": "Минимальная сумма списания долга — 1 ₽"},
            status=400,
        )
    try:
        await forgive_real_debt(
            session,
            user_id=user.id,
            amount_rub=forgive_rub,
            admin_telegram_id=ctx.telegram_id,
            note=note or None,
            idempotency_key=idem_key,
            requested_amount_rub=payload.amount_rub,
        )
    except (AccountLedgerError, ValueError) as exc:
        return safe_admin_error_response(exc)
    bal_after = await get_account_balance(session, user_id=user.id)

    # Auto-clear financial_hold if it was set due to refund_debt and debt is now zero
    locked_user = await session.scalar(
        select(User).where(User.id == user.id, User.is_deleted.is_(False)).with_for_update()
    )
    hold_cleared = False
    if (
        locked_user is not None
        and bal_after.debt == 0
        and locked_user.financial_hold
        and locked_user.financial_block_reason == "refund_debt"
    ):
        locked_user.financial_hold = False
        locked_user.financial_block_reason = None
        hold_cleared = True
        await session.flush()
        await SubscriptionService.sync_access_state(session, locked_user)
        locked_wi, wi_reactivated = await WhiteInternetService.reactivate_after_hold_cleared(
            session, user.id
        )
        if wi_reactivated and locked_wi is not None:
            await queue_wi_inline_sync(session, locked_wi, "forgive_debt_reactivate_wi")

    await AuditService.log_action(
        session,
        admin_id=ctx.telegram_id,
        action=AdminAuditAction.ADMIN_BALANCE_TOPUP,
        target_type="user",
        target_id=user.id,
        details={
            "action": "forgive_debt",
            "forgiven_rub": int(forgive_amount),
            "debt_before": int(bal_before.debt),
            "debt_after": int(bal_after.debt),
            "hold_cleared": hold_cleared,
            "note": note,
        },
    )
    return web.json_response({
        "ok": True,
        "action": "forgive_debt",
        "forgiven_rub": int(forgive_amount),
        "debt": int(bal_after.debt),
        "real_balance": int(bal_after.real_available),
        "total_balance": int(bal_after.available),
        "financial_hold": bool(locked_user.financial_hold) if locked_user is not None else bool(user.financial_hold),
        "message": (
            f"Долг погашен на {int(forgive_amount)} ₽, блокировка снята"
            if hold_cleared
            else f"Долг погашен на {int(forgive_amount)} ₽"
        ),
    })


async def _adjust_grant_standard(
    session: AsyncSession,
    request: web.Request,
    ctx: MiniAppUserContext,
    user: User,
    payload: AdminUserAdjustPayload,
    note: str,
) -> web.Response:
    if payload.days is None:
        return web.json_response({"ok": False, "error": "Укажите количество дней"}, status=400)
    if payload.days == 0 and payload.device_limit is None:
        return web.json_response({"ok": False, "error": "Укажите дни или лимит устройств"}, status=400)

    locked_user = await _lock_active_user(session, user.id)
    if locked_user is None:
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    if locked_user.financial_hold and payload.days > 0:
        return web.json_response(
            {"ok": False, "error": "На аккаунте установлена финансовая блокировка. Сначала снимите её."},
            status=400,
        )

    if payload.days < 0:
        try:
            res = await SubscriptionService.reduce_standard_subscription(
                session, user, days=payload.days, new_device_limit=payload.device_limit
            )
        except ValueError as exc:
            return safe_admin_error_response(exc)
        vless_sub = res["vless_sub"]
        await AuditService.log_action(
            session,
            admin_id=ctx.telegram_id,
            action=AdminAuditAction.REDUCE,
            target_type="user",
            target_id=user.id,
            details={
                "service": "standard",
                "days": payload.days,
                "before": {"expires_at": res["before_end"], "device_limit": res["before_limit"]},
                "after": {
                    "expires_at": vless_sub.expires_at.isoformat() if vless_sub.expires_at else None,
                    "device_limit": int(vless_sub.device_limit or 0),
                },
                "note": note,
            },
        )
        if payload.notify_user is True:
            queue_user_notification(
                session,
                request.app.get("bot"),
                user_id=user.id,
                telegram_id=user.telegram_id,
                text=f"Параметры вашей подписки «Стандарт» обновлены (сокращение на {abs(payload.days)} дн.).",
            )
        return web.json_response({
            "ok": True,
            "action": "grant_standard",
            "standard_end": vless_sub.expires_at.isoformat() if vless_sub.expires_at else None,
            "standard_device_limit": int(vless_sub.device_limit or 0),
            "message": f"Подписка «Стандарт» сокращена на {abs(payload.days)} дн.",
        })

    cur_vless = await get_or_create_subscription(session, user.id)
    before_end = cur_vless.expires_at.isoformat() if cur_vless.expires_at else None
    before_limit = int(getattr(cur_vless, "device_limit", 0) or 0)
    target_limit = payload.device_limit or (before_limit if before_limit >= 2 else 2)
    try:
        updated_user = await SubscriptionService.extend_subscription(
            session,
            user.telegram_id,
            days=payload.days,
            new_device_limit=target_limit,
            reason=note or "miniapp_admin_grant",
        )
    except ValueError as exc:
        return safe_admin_error_response(exc)
    if updated_user is None:
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)

    updated_vless = await vless_subscription_repo.get_subscription_by_user_id(session, updated_user.id)
    await AuditService.log_action(
        session,
        admin_id=ctx.telegram_id,
        action=(
            AdminAuditAction.ADMIN_SUB_EXTEND
            if payload.days > 0
            else AdminAuditAction.ADMIN_SUB_CHANGE
        ),
        target_type="user",
        target_id=user.id,
        details={
            "service": "standard",
            "days": payload.days,
            "device_limit": target_limit,
            "before": {"expires_at": before_end, "device_limit": before_limit},
            "after": {
                "expires_at": updated_vless.expires_at.isoformat() if updated_vless and updated_vless.expires_at else None,
                "device_limit": int(updated_vless.device_limit or 0) if updated_vless else 0,
            },
            "note": note,
        },
    )
    msg_done = (
        "Лимит устройств «Стандарт» обновлён"
        if payload.days == 0
        else f"Подписка «Стандарт» выдана/продлена на {payload.days} дн."
    )
    if payload.notify_user is True:
        dm_text = (
            f"Лимит устройств вашей подписки «Стандарт» обновлён: {target_limit}."
            if payload.days == 0
            else f"Ваша подписка «Стандарт» продлена на +{payload.days} дн."
        )
        queue_user_notification(
            session,
            request.app.get("bot"),
            user_id=user.id,
            telegram_id=user.telegram_id,
            text=dm_text,
        )
    return web.json_response({
        "ok": True,
        "action": "grant_standard",
        "standard_end": updated_vless.expires_at.isoformat() if updated_vless and updated_vless.expires_at else None,
        "standard_device_limit": int(updated_vless.device_limit or 0) if updated_vless else 0,
        "message": msg_done,
    })


async def _adjust_wi_traffic(
    session: AsyncSession,
    request: web.Request,
    ctx: MiniAppUserContext,
    user: User,
    payload: AdminUserAdjustPayload,
    note: str,
) -> web.Response:
    locked_user = await _lock_active_user(session, user.id)
    if locked_user is None:
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    wi_sub = await get_subscription_by_user_id(session, user.id)
    if wi_sub is None:
        return web.json_response({"ok": False, "error": "Подписка «Белый интернет» не найдена"}, status=404)

    before_used = int(wi_sub.traffic_used_bytes or 0)
    before_base = int(wi_sub.base_traffic_bytes or 0)
    before_extra = int(wi_sub.extra_traffic_bytes or 0)
    t_action = payload.traffic_action

    if t_action == "reset_used":
        try:
            updated_sub = await white_internet_repo.reset_traffic_used_atomic(session, wi_sub.id)
        except white_internet_repo.WhiteInternetError as exc:
            return safe_admin_error_response(exc)
        await queue_wi_inline_sync(session, updated_sub, "wi_traffic_reset")
        await AuditService.log_action(
            session,
            admin_id=ctx.telegram_id,
            action=AdminAuditAction.WHITE_INTERNET_TRAFFIC_RESET,
            target_type="user",
            target_id=user.id,
            details={
                "subscription_id": wi_sub.id,
                "before": {"traffic_used_bytes": before_used},
                "after": {"traffic_used_bytes": int(updated_sub.traffic_used_bytes or 0)},
                "note": note,
            },
        )
        if payload.notify_user is True:
            queue_user_notification(
                session,
                request.app.get("bot"),
                user_id=user.id,
                telegram_id=user.telegram_id,
                text="Счётчик трафика вашей подписки «Белый интернет» сброшен.",
            )
        return web.json_response({
            "ok": True,
            "action": "wi_traffic",
            "traffic_used_bytes": int(updated_sub.traffic_used_bytes or 0),
            "message": "Счётчик трафика «Белого интернета» сброшен",
        })

    if t_action not in ("add_gb", "deduct_extra_gb", "set_base_gb"):
        return web.json_response({"ok": False, "error": "Укажите traffic_action"}, status=400)
    if payload.gb is None or payload.gb < 1:
        return web.json_response({"ok": False, "error": "Укажите объём в ГБ (>= 1)"}, status=400)

    bytes_val = int(payload.gb) * 1024 * 1024 * 1024
    transitioned_to_exhausted = False
    actual_bytes: int | None = None
    actual_gb: int | None = None
    try:
        if t_action == "add_gb":
            updated_sub = await white_internet_repo.add_extra_traffic_atomic(
                session, wi_sub.id, bytes_val
            )
            audit_act = AdminAuditAction.WHITE_INTERNET_TRAFFIC_ADDED
            msg_ok = f"Добавлено +{payload.gb} ГБ трафика"
            dm_text = f"Вам добавлено +{payload.gb} ГБ трафика в подписке «Белый интернет»."
        elif t_action == "deduct_extra_gb":
            updated_sub, transitioned_to_exhausted = await white_internet_repo.deduct_extra_traffic_atomic(
                session, wi_sub.id, bytes_val
            )
            actual_bytes = max(0, before_extra - int(updated_sub.extra_traffic_bytes or 0))
            actual_gb = 0 if actual_bytes == 0 else max(1, round(actual_bytes / (1024**3)))
            audit_act = AdminAuditAction.WHITE_INTERNET_TRAFFIC_DEDUCTED
            msg_ok = (
                f"Списано −{actual_gb} ГБ доп. трафика"
                if actual_bytes > 0
                else "Дополнительный трафик отсутствует (списано 0 ГБ)"
            )
            dm_text = (
                f"Параметры трафика вашей подписки «Белый интернет» обновлены (−{actual_gb} ГБ доп. трафика)."
                if actual_bytes > 0
                else ""
            )
        else:
            updated_sub = await white_internet_repo.set_base_traffic_quota_atomic(
                session, wi_sub.id, bytes_val
            )
            audit_act = AdminAuditAction.WHITE_INTERNET_QUOTA_SET
            msg_ok = f"Базовая квота установлена: {payload.gb} ГБ"
            dm_text = f"Базовая квота трафика «Белый интернет» обновлена: {payload.gb} ГБ."
    except white_internet_repo.WhiteInternetError as exc:
        return safe_admin_error_response(exc)

    if transitioned_to_exhausted:
        await queue_wi_deprovision_all(session, user.id, updated_sub, context="admin_deduct_extra_exhausted")
    else:
        await queue_wi_inline_sync(session, updated_sub, "wi_traffic")
    audit_details: dict[str, object] = {
        "subscription_id": wi_sub.id,
        "gb": actual_gb if actual_gb is not None else payload.gb,
        "before": {
            "base_traffic_bytes": before_base,
            "extra_traffic_bytes": before_extra,
        },
        "after": {
            "base_traffic_bytes": int(updated_sub.base_traffic_bytes or 0),
            "extra_traffic_bytes": int(updated_sub.extra_traffic_bytes or 0),
        },
        "note": note,
    }
    if actual_bytes is not None:
        audit_details["requested_gb"] = payload.gb
        audit_details["actual_gb"] = actual_gb
        audit_details["actual_bytes"] = actual_bytes
    await AuditService.log_action(
        session,
        admin_id=ctx.telegram_id,
        action=audit_act,
        target_type="user",
        target_id=user.id,
        details=audit_details,
    )
    if payload.notify_user is True and dm_text:
        queue_user_notification(
            session,
            request.app.get("bot"),
            user_id=user.id,
            telegram_id=user.telegram_id,
            text=dm_text,
        )
    return web.json_response({
        "ok": True,
        "action": "wi_traffic",
        "base_traffic_bytes": int(updated_sub.base_traffic_bytes or 0),
        "extra_traffic_bytes": int(updated_sub.extra_traffic_bytes or 0),
        "message": msg_ok,
    })


async def _adjust_restrictions(
    session: AsyncSession,
    _request: web.Request,
    ctx: MiniAppUserContext,
    user: User,
    payload: AdminUserAdjustPayload,
    note: str,
) -> web.Response:
    locked_user = await _lock_active_user(session, user.id)
    if locked_user is None:
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)

    before_state = {
        "financial_hold": bool(locked_user.financial_hold),
        "topup_blocked": bool(locked_user.topup_blocked),
        "financial_block_reason": locked_user.financial_block_reason,
    }
    if payload.financial_hold is not None:
        locked_user.financial_hold = bool(payload.financial_hold)
        if not locked_user.financial_hold:
            locked_user.financial_block_reason = None
        elif note:
            locked_user.financial_block_reason = note
    if payload.topup_blocked is not None:
        locked_user.topup_blocked = bool(payload.topup_blocked)
    await session.flush()
    await SubscriptionService.sync_access_state(session, locked_user)

    wi_reactivated = False
    hold_cleared = before_state["financial_hold"] is True and locked_user.financial_hold is False
    if hold_cleared and not locked_user.financial_hold:
        locked_wi, wi_reactivated = await WhiteInternetService.reactivate_after_hold_cleared(
            session, user.id
        )
        if wi_reactivated and locked_wi is not None:
            await queue_wi_inline_sync(session, locked_wi, "restrictions_reactivate_wi")

    await AuditService.log_action(
        session,
        admin_id=ctx.telegram_id,
        action=(
            AdminAuditAction.PAYMENT_DISPUTE_OPENED
            if (locked_user.financial_hold or locked_user.topup_blocked)
            else AdminAuditAction.PAYMENT_DISPUTE_RESOLVED
        ),
        target_type="user",
        target_id=user.id,
        details={
            "before": before_state,
            "after": {
                "financial_hold": bool(locked_user.financial_hold),
                "topup_blocked": bool(locked_user.topup_blocked),
                "financial_block_reason": locked_user.financial_block_reason,
                "wi_reactivated": wi_reactivated,
            },
            "note": note,
        },
    )
    return web.json_response({
        "ok": True,
        "action": "restrictions",
        "financial_hold": bool(locked_user.financial_hold),
        "topup_blocked": bool(locked_user.topup_blocked),
        "wi_reactivated": wi_reactivated,
        "message": "Ограничения пользователя обновлены",
    })


async def _adjust_grant_wi(
    session: AsyncSession,
    request: web.Request,
    ctx: MiniAppUserContext,
    user: User,
    payload: AdminUserAdjustPayload,
    note: str,
) -> web.Response:
    if payload.days is None:
        return web.json_response({"ok": False, "error": "Укажите количество дней"}, status=400)
    if payload.days == 0 and payload.device_limit is None:
        return web.json_response({"ok": False, "error": "Укажите дни или лимит устройств"}, status=400)

    locked_user = await _lock_active_user(session, user.id)
    if locked_user is None:
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    if locked_user.financial_hold and payload.days > 0:
        return web.json_response(
            {"ok": False, "error": "На аккаунте установлена финансовая блокировка. Сначала снимите её."},
            status=400,
        )

    wi_sub = await get_subscription_by_user_id(session, user.id)
    if wi_sub is not None and wi_sub.status == WhiteInternetStatus.DISABLED and payload.days <= 0:
        return web.json_response(
            {
                "ok": False,
                "error": "Подписка «Белый интернет» отключена. Для активации укажите положительное число дней.",
            },
            status=400,
        )

    if wi_sub is None or (wi_sub.status == WhiteInternetStatus.DISABLED and payload.days > 0):
        if payload.days <= 0:
            return web.json_response(
                {"ok": False, "error": "Для новой активации укажите положительное число дней"},
                status=400,
            )
        ok, msg, created = await WhiteInternetService.purchase_subscription(
            session,
            user.id,
            device_limit=payload.device_limit or 1,
            duration_days=payload.days,
        )
        if not ok:
            return web.json_response({"ok": False, "error": msg}, status=400)
        await AuditService.log_action(
            session,
            admin_id=ctx.telegram_id,
            action=AdminAuditAction.WHITE_INTERNET_EXTEND,
            target_type="user",
            target_id=user.id,
            details={"days": payload.days, "device_limit": payload.device_limit or 1, "note": note},
        )
        if payload.notify_user is True:
            queue_user_notification(
                session,
                request.app.get("bot"),
                user_id=user.id,
                telegram_id=user.telegram_id,
                text=f"Вам активирована подписка «Белый интернет» на {payload.days} дн.",
            )
        return web.json_response({
            "ok": True,
            "action": "grant_wi",
            "wi_end": created.expires_at.isoformat() if created and created.expires_at else None,
            "message": f"Подписка «Белый интернет» активирована на {payload.days} дн.",
        })

    locked_wi = await white_internet_repo.get_subscription_with_lock(session, wi_sub.id)
    if locked_wi is None:
        return web.json_response({"ok": False, "error": "Подписка не найдена"}, status=404)
    wi_sub = locked_wi
    before_wi_end = wi_sub.expires_at.isoformat() if wi_sub.expires_at else None
    now = now_utc()

    if payload.days < 0:
        if not wi_sub.expires_at or wi_sub.expires_at <= now:
            return web.json_response(
                {"ok": False, "error": "Подписка «Белый интернет» уже истекла"},
                status=400,
            )
    elif payload.days > 0:
        try:
            wi_sub = await white_internet_repo.extend_subscription_atomic(session, wi_sub.id, payload.days)
        except (white_internet_repo.WhiteInternetError, ValueError) as exc:
            return safe_admin_error_response(exc)

    devlimit_res = (
        await WhiteInternetService.adjust_admin_device_limit_and_quota(
            session, user.id, wi_sub, payload.device_limit, now=now
        )
        if payload.device_limit is not None
        else {"changed": False, "transitioned_to_exhausted": False}
    )
    devlimit_changed = bool(devlimit_res["changed"])
    transitioned_to_exhausted = bool(devlimit_res["transitioned_to_exhausted"])
    if devlimit_changed:
        await AuditService.log_action(
            session,
            admin_id=ctx.telegram_id,
            action=AdminAuditAction.WHITE_INTERNET_DEVLIMIT_SET,
            target_type="user",
            target_id=user.id,
            details={
                "before": {"device_limit": devlimit_res["before_limit"]},
                "after": {"device_limit": payload.device_limit},
                "note": note,
            },
        )

    if payload.days == 0:
        if transitioned_to_exhausted:
            await queue_wi_deprovision_all(session, user.id, wi_sub, context="admin_devlimit_exhausted")
        elif devlimit_changed:
            await queue_wi_inline_sync(session, wi_sub, "grant_wi_devlimit")
        if payload.notify_user is True:
            queue_user_notification(
                session,
                request.app.get("bot"),
                user_id=user.id,
                telegram_id=user.telegram_id,
                text=f"Лимит устройств вашей подписки «Белый интернет» обновлён: {wi_sub.device_limit}.",
            )
        return web.json_response({
            "ok": True,
            "action": "grant_wi",
            "wi_end": wi_sub.expires_at.isoformat() if wi_sub.expires_at else None,
            "message": "Лимит устройств «Белый интернет» обновлён",
        })

    if payload.days < 0:
        new_end = wi_sub.expires_at - timedelta(days=abs(payload.days))
        if new_end <= now:
            wi_sub.expires_at = now
            wi_sub.status = WhiteInternetStatus.EXPIRED
            wi_sub.auto_renew_enabled = False
            wi_sub.pending_device_limit = None
            wi_sub.pending_from = None
            wi_sub.notified_3d = True
            wi_sub.notified_1d = True
            wi_sub.notified_2h = True
            wi_sub.notified_expired = True
            wi_sub.desired_version = (wi_sub.desired_version or 1) + 1
            await session.flush()
            await queue_wi_deprovision_all(session, user.id, wi_sub, context="admin_reduce_expired")
        else:
            wi_sub.expires_at = new_end
            if devlimit_changed:
                wi_sub.pending_device_limit = None
                wi_sub.pending_from = None
            elif wi_sub.pending_device_limit is not None:
                wi_sub.pending_from = new_end
            await session.flush()
            if transitioned_to_exhausted:
                await queue_wi_deprovision_all(session, user.id, wi_sub, context="admin_devlimit_exhausted")
            elif devlimit_changed:
                await queue_wi_inline_sync(session, wi_sub, "grant_wi_reduce_devlimit")
        await AuditService.log_action(
            session,
            admin_id=ctx.telegram_id,
            action=AdminAuditAction.REDUCE,
            target_type="user",
            target_id=user.id,
            details={
                "service": "white_internet",
                "days": payload.days,
                "before": {"expires_at": before_wi_end},
                "after": {"expires_at": wi_sub.expires_at.isoformat() if wi_sub.expires_at else None},
                "note": note,
            },
        )
        if payload.notify_user is True:
            queue_user_notification(
                session,
                request.app.get("bot"),
                user_id=user.id,
                telegram_id=user.telegram_id,
                text=f"Параметры вашей подписки «Белый интернет» обновлены (сокращение на {abs(payload.days)} дн.).",
            )
        return web.json_response({
            "ok": True,
            "action": "grant_wi",
            "wi_end": wi_sub.expires_at.isoformat() if wi_sub.expires_at else None,
            "message": f"Подписка «Белый интернет» сокращена на {abs(payload.days)} дн.",
        })

    if transitioned_to_exhausted:
        await queue_wi_deprovision_all(session, user.id, wi_sub, context="admin_extend_devlimit_exhausted")
    else:
        await queue_wi_inline_sync(session, wi_sub, "grant_wi_extend")
    await AuditService.log_action(
        session,
        admin_id=ctx.telegram_id,
        action=AdminAuditAction.WHITE_INTERNET_EXTEND,
        target_type="user",
        target_id=user.id,
        details={
            "days": payload.days,
            "before": {"expires_at": before_wi_end},
            "after": {"expires_at": wi_sub.expires_at.isoformat() if wi_sub.expires_at else None},
            "note": note,
        },
    )
    if payload.notify_user is True:
        queue_user_notification(
            session,
            request.app.get("bot"),
            user_id=user.id,
            telegram_id=user.telegram_id,
            text=f"Ваша подписка «Белый интернет» продлена на +{payload.days} дн.",
        )
    return web.json_response({
        "ok": True,
        "action": "grant_wi",
        "wi_end": wi_sub.expires_at.isoformat() if wi_sub.expires_at else None,
        "message": f"Подписка «Белый интернет» продлена на {payload.days} дн.",
    })


async def _adjust_disable_standard(
    session: AsyncSession,
    request: web.Request,
    ctx: MiniAppUserContext,
    user: User,
    payload: AdminUserAdjustPayload,
    note: str,
) -> web.Response:
    locked_user = await _lock_active_user(session, user.id)
    if locked_user is None:
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    vless_sub = await vless_subscription_repo.get_subscription_by_user_id(session, user.id)
    if vless_sub is None:
        return web.json_response({"ok": False, "error": "Подписка «Стандарт» не найдена"}, status=404)

    now = now_utc()
    if not vless_sub.is_active and (not vless_sub.expires_at or vless_sub.expires_at <= now):
        return web.json_response(
            {"ok": False, "error": "Подписка «Стандарт» уже отключена"},
            status=400,
        )

    before_end = vless_sub.expires_at.isoformat() if vless_sub.expires_at else None
    vless_sub.expires_at = now - timedelta(hours=constants.VPN_ACCESS_GRACE_HOURS + 1)
    vless_sub.is_active = False
    vless_sub.auto_renew_enabled = False
    vless_sub.pending_device_limit = None
    vless_sub.pending_from = None
    vless_sub.notified_3d = True
    vless_sub.notified_1d = True
    vless_sub.notified_2h = True
    vless_sub.notified_expired = True
    vless_sub.version = (getattr(vless_sub, "version", 1) or 1) + 1
    await session.flush()
    VlessSubscriptionService.ensure_synced_background(user.id, is_active=False, session=session)

    await AuditService.log_action(
        session,
        admin_id=ctx.telegram_id,
        action=AdminAuditAction.ADMIN_SUB_DISABLE,
        target_type="user",
        target_id=user.id,
        details={
            "service": "standard",
            "action": "disable_standard",
            "before": {"expires_at": before_end},
            "after": {"expires_at": vless_sub.expires_at.isoformat()},
            "note": note,
        },
    )
    if payload.notify_user is True:
        queue_user_notification(
            session,
            request.app.get("bot"),
            user_id=user.id,
            telegram_id=user.telegram_id,
            text="Ваша подписка «Стандарт» отключена администратором.",
        )
    return web.json_response({
        "ok": True,
        "action": "disable_standard",
        "standard_end": vless_sub.expires_at.isoformat(),
        "message": "Подписка «Стандарт» отключена",
    })


async def _adjust_disable_wi(
    session: AsyncSession,
    request: web.Request,
    ctx: MiniAppUserContext,
    user: User,
    payload: AdminUserAdjustPayload,
    note: str,
) -> web.Response:
    locked_user = await _lock_active_user(session, user.id)
    if locked_user is None:
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    wi_sub = await get_subscription_by_user_id(session, user.id)
    if wi_sub is None:
        return web.json_response({"ok": False, "error": "Подписка «Белый интернет» не найдена"}, status=404)

    if wi_sub.status == WhiteInternetStatus.DISABLED:
        return web.json_response(
            {"ok": False, "error": "Подписка «Белый интернет» уже отключена"},
            status=400,
        )

    before_status = str(wi_sub.status)
    await WhiteInternetService.deactivate_user_subscriptions(
        session,
        user.id,
        reason=note or "admin_disabled",
    )
    wi_sub = await get_subscription_by_user_id(session, user.id) or wi_sub
    wi_sub.auto_renew_enabled = False
    wi_sub.pending_device_limit = None
    wi_sub.pending_from = None
    await session.flush()
    await AuditService.log_action(
        session,
        admin_id=ctx.telegram_id,
        action=AdminAuditAction.WHITE_INTERNET_DISABLED,
        target_type="user",
        target_id=user.id,
        details={
            "service": "white_internet",
            "action": "disable_wi",
            "before": {"status": before_status},
            "after": {"status": WhiteInternetStatus.DISABLED.value},
            "note": note,
        },
    )
    if payload.notify_user is True:
        queue_user_notification(
            session,
            request.app.get("bot"),
            user_id=user.id,
            telegram_id=user.telegram_id,
            text="Ваша подписка «Белый интернет» отключена администратором.",
        )
    return web.json_response({
        "ok": True,
        "action": "disable_wi",
        "wi_status": WhiteInternetStatus.DISABLED.value,
        "message": "Подписка «Белый интернет» отключена",
    })


async def _adjust_refund_debit(
    session: AsyncSession,
    _request: web.Request,
    ctx: MiniAppUserContext,
    user: User,
    payload: AdminUserAdjustPayload,
    note: str,
) -> web.Response:
    locked_user = await _lock_active_user(session, user.id)
    if locked_user is None:
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    if payload.order_id is None or payload.amount_rub is None:
        return web.json_response(
            {"ok": False, "error": "Не указаны ID заказа или сумма списания"},
            status=400,
        )
    try:
        order_uuid = UUID(payload.order_id.strip())
    except ValueError:
        return web.json_response({"ok": False, "error": "Некорректный ID заказа"}, status=400)

    order = await session.scalar(
        select(Order).where(Order.id == order_uuid, Order.user_id == user.id).with_for_update()
    )
    if order is None:
        return web.json_response({"ok": False, "error": "Заказ пользователя не найден"}, status=404)
    if order.status not in ("refunded", "partially_refunded"):
        return web.json_response(
            {"ok": False, "error": "Списание возврата доступно только для возвращённых заказов"},
            status=400,
        )

    bal_before = await get_account_balance(session, user_id=user.id, for_update=True, locked_user=locked_user)
    clean_idem = (payload.idempotency_key or "").strip()
    refund_ref = f"admin_{clean_idem}" if clean_idem else f"admin_{ctx.telegram_id}_{uuid4().hex[:12]}"
    try:
        _entry, created = await create_order_refund_debit(
            session,
            user_id=user.id,
            amount_rub=Decimal(payload.amount_rub),
            order_id=order.id,
            refund_id=refund_ref,
            metadata={
                "source": "admin_manual_refund_debit",
                "admin_telegram_id": ctx.telegram_id,
                "description": note or "Списание возврата (админ)",
            },
        )
    except (AccountLedgerError, ValueError) as exc:
        return safe_admin_error_response(exc)

    bal_after = await get_account_balance(session, user_id=user.id)
    if created:
        await AuditService.log_action(
            session,
            admin_id=ctx.telegram_id,
            action=AdminAuditAction.ADMIN_REFUND_DEBIT,
            target_type="user",
            target_id=user.id,
            details={
                "action": "refund_debit",
                "order_id": str(order.id),
                "debited_rub": payload.amount_rub,
                "before": {
                    "real_balance": int(bal_before.real_available),
                    "debt": int(bal_before.debt),
                },
                "after": {
                    "real_balance": int(bal_after.real_available),
                    "debt": int(bal_after.debt),
                },
                "note": note,
            },
        )
    return web.json_response({
        "ok": True,
        "action": "refund_debit",
        "order_id": str(order.id),
        "debited_rub": int(payload.amount_rub),
        "real_balance": int(bal_after.real_available),
        "debt": int(bal_after.debt),
        "total_balance": int(bal_after.available),
        "message": f"Списано {int(payload.amount_rub)} ₽ по возврату заказа",
    })


_ADJUST_HANDLERS = {
    "balance": _adjust_balance,
    "forgive_debt": _adjust_forgive_debt,
    "grant_standard": _adjust_grant_standard,
    "disable_standard": _adjust_disable_standard,
    "wi_traffic": _adjust_wi_traffic,
    "restrictions": _adjust_restrictions,
    "grant_wi": _adjust_grant_wi,
    "disable_wi": _adjust_disable_wi,
    "refund_debit": _adjust_refund_debit,
}


async def api_admin_user_adjust_handler(request: web.Request) -> web.Response:
    """Admin action: adjust user balance or grant/extend Standard or White Internet access."""
    ctx, err_resp = await require_admin_user(request)
    if err_resp is not None:
        return err_resp
    if ctx is None:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    target_user_id, id_err = parse_positive_int(request, "user_id", label="user id")
    if id_err is not None or target_user_id is None:
        return id_err  # type: ignore[return-value]

    payload, parse_err = await parse_json_model(request, AdminUserAdjustPayload)
    if parse_err is not None or payload is None:
        return parse_err  # type: ignore[return-value]

    handler = _ADJUST_HANDLERS.get(payload.action)
    if handler is None:
        return web.json_response({"ok": False, "error": "Неизвестное действие"}, status=400)

    note = (payload.note or "").strip()
    async with session_scope() as session:
        user = await session.get(User, target_user_id)
        if user is None or getattr(user, "is_deleted", False):
            return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
        return await handler(session, request, ctx, user, payload, note)
