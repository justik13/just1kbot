"""Direct, linear fulfillment service for simple billing orders."""

from __future__ import annotations

from datetime import timedelta
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Order, User
from services.subscription import SubscriptionService
from services.white_internet_service import WhiteInternetService
from utils.datetime_helpers import now_utc

logger = logging.getLogger(__name__)


class FulfillmentFailedError(RuntimeError):
    """Raised when fulfillment cannot proceed so the enclosing savepoint rolls back cleanly."""


class FulfillmentService:
    @staticmethod
    async def fulfill_order(session: AsyncSession, order: Order) -> None:
        """Fulfill paid order linearly based on service_type.

        Raises FulfillmentFailedError if benefits cannot be granted so the caller's
        savepoint rolls back cleanly with zero ledger mutation.
        """
        if (order.metadata_ or {}).get("benefits_fulfilled"):
            logger.warning(
                "Order %s already fulfilled (benefits_fulfilled=True); skipping duplicate fulfillment",
                order.id,
            )
            return

        user = await session.get(User, order.user_id, with_for_update=True)
        if not user:
            logger.error(
                "Cannot fulfill order %s: user %s not found",
                order.id,
                order.user_id,
            )
            raise FulfillmentFailedError("Пользователь не найден")

        if order.service_type == "standard":
            from database.repositories import vless_subscription_repo

            vless_sub = await vless_subscription_repo.get_or_create_subscription(session, user.id)
            now = now_utc()
            meta = dict(order.metadata_ or {})
            if vless_sub.expires_at:
                meta["previous_subscription_end"] = vless_sub.expires_at.isoformat()
            prev_limit = int(getattr(vless_sub, "device_limit", 0) or 0)
            if getattr(vless_sub, "device_limit", None) is not None:
                meta["previous_device_limit"] = prev_limit
            order.metadata_ = meta

            op = meta.get("operation")
            if op == "upgrade":
                is_sub_active = bool(vless_sub.expires_at and vless_sub.expires_at > now)
                if not is_sub_active and (order.duration_days or 0) == 0:
                    raise FulfillmentFailedError("Подписка истекла до оплаты улучшения")
                if order.device_limit and order.device_limit > prev_limit:
                    vless_sub.device_limit = order.device_limit
                vless_sub.pending_device_limit = None
                vless_sub.pending_from = None
            else:
                is_sub_active = bool(vless_sub.expires_at and vless_sub.expires_at > now)
                base = max(vless_sub.expires_at, now) if vless_sub.expires_at else now
                if order.duration_days > 0:
                    vless_sub.expires_at = base + timedelta(days=order.duration_days)
                if order.device_limit:
                    target_limit = int(order.device_limit)
                    if not is_sub_active:
                        vless_sub.device_limit = target_limit
                        vless_sub.pending_device_limit = None
                        vless_sub.pending_from = None
                    elif target_limit > prev_limit:
                        vless_sub.device_limit = target_limit
                        vless_sub.pending_device_limit = None
                        vless_sub.pending_from = None
                    elif target_limit < prev_limit and meta.get("apply_pending_downgrade"):
                        vless_sub.device_limit = target_limit
                        vless_sub.pending_device_limit = None
                        vless_sub.pending_from = None
                if vless_sub.pending_device_limit is not None and vless_sub.expires_at is not None:
                    vless_sub.pending_from = vless_sub.expires_at

                if (
                    vless_sub.device_limit
                    and prev_limit > 0
                    and vless_sub.device_limit < prev_limit
                ):
                    displaced = await vless_subscription_repo.collect_displaced_std_device_uuids(
                        session, user.id, int(vless_sub.device_limit)
                    )
                    if displaced:
                        await vless_subscription_repo.add_pending_revocation_uuids(
                            session, vless_sub.id, displaced
                        )

            await vless_subscription_repo.clear_active_pending_revocations(session, vless_sub)

            vless_sub.notified_3d = False
            vless_sub.notified_1d = False
            vless_sub.notified_2h = False
            vless_sub.notified_expired = False
            user.notification_retry_count = 0
            user.last_notification_attempt = None
            await SubscriptionService._sync_access_state(
                session,
                user,
                vless_sub=vless_sub,
                force_sync=(prev_limit != vless_sub.device_limit),
            )
            logger.info(
                "Fulfilled standard order %s for user %s: +%s days (until %s, op=%s)",
                order.id,
                user.id,
                order.duration_days,
                vless_sub.expires_at,
                op,
            )

        elif order.service_type == "white_internet":
            from database.repositories.white_internet_repo import (
                get_subscription_by_user_id,
            )

            sub = await get_subscription_by_user_id(session, user.id)
            meta = dict(order.metadata_ or {})
            meta_op = meta.get("operation")
            if sub and sub.expires_at:
                meta["previous_subscription_end"] = sub.expires_at.isoformat()
            if sub and getattr(sub, "device_limit", None) is not None:
                meta["previous_device_limit"] = sub.device_limit
            if sub and getattr(sub, "base_traffic_bytes", None) is not None:
                meta["previous_base_traffic_bytes"] = int(sub.base_traffic_bytes)
            order.metadata_ = meta

            ok = False
            msg = ""
            created_sub = None
            if meta_op == "add_device_slot" or (
                order.device_limit
                and (order.duration_days or 0) == 0
                and meta_op != "topup"
            ):
                ok, msg, _ = await WhiteInternetService.purchase_device_slot(
                    session,
                    user.id,
                    actor_telegram_id=user.telegram_id,
                    extra_bytes=order.traffic_bytes if order.traffic_bytes else None,
                )
            elif meta_op == "topup" or (
                (order.traffic_bytes or 0) > 0 and (order.duration_days or 0) == 0
            ):
                pack_gb = max(1, order.traffic_bytes // (1024**3))
                ok, msg, _ = await WhiteInternetService.topup_quota(
                    session,
                    user.id,
                    pack_gb,
                    actor_telegram_id=user.telegram_id,
                )
            else:
                if sub and sub.status in ("ACTIVE", "EXPIRED", "EXHAUSTED"):
                    ok, msg, created_sub = await WhiteInternetService.renew_subscription(
                        session,
                        user.id,
                        target_device_limit=order.device_limit,
                    )
                else:
                    ok, msg, created_sub = await WhiteInternetService.purchase_subscription(
                        session,
                        user.id,
                        device_limit=order.device_limit or 1,
                    )
                if ok and created_sub and hasattr(created_sub, "id"):
                    meta["subscription_id"] = created_sub.id
                    order.metadata_ = meta
                    await session.flush()

            if not ok:
                logger.error(
                    "WI fulfillment failed for order %s (user %s): %s",
                    order.id,
                    user.id,
                    msg,
                )
                raise FulfillmentFailedError(msg or "Не удалось активировать подписку")
            logger.info("Fulfilled White Internet order %s for user %s", order.id, user.id)

        elif order.service_type == "topup":
            logger.info(
                "Fulfilled topup order %s for user %s (+%s RUB)",
                order.id,
                user.id,
                order.amount_rub,
            )
        else:
            logger.warning(
                "Unknown service_type=%r for order %s; skipping fulfillment",
                order.service_type,
                order.id,
            )
            return

        final_meta = dict(order.metadata_ or {})
        final_meta["benefits_fulfilled"] = True
        order.metadata_ = final_meta
        if hasattr(order, "_sa_instance_state"):
            from sqlalchemy.orm.attributes import flag_modified

            flag_modified(order, "metadata_")
