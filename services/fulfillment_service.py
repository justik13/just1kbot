"""Direct, linear fulfillment service for simple billing orders."""

from __future__ import annotations

from datetime import timedelta
import logging

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import STANDARD_DOWNGRADE_COOLDOWN_DAYS, VPN_ACCESS_GRACE_HOURS
from database.models import Order, User
from services.subscription import SubscriptionService
from services.white_internet_service import WhiteInternetService
from utils.datetime_helpers import now_utc

logger = logging.getLogger(__name__)


class FulfillmentService:
    @staticmethod
    async def _compensate_failed_fulfillment(
        session: AsyncSession, user: User, order: Order, msg: str
    ) -> None:
        """Compensate user balance when fulfillment cannot proceed on paid order."""
        from database.repositories import account_ledger_repo
        from services.order_service import OrderService
        from sqlalchemy.orm.attributes import flag_modified

        await OrderService.refund_reserved_mixed_debit(session, order)
        meta = dict(order.metadata_ or {})
        is_pure_wallet = order.payment_method == "wallet"
        if not is_pure_wallet and order.amount_rub and order.amount_rub > 0:
            await account_ledger_repo.create_order_credit(
                session,
                user_id=user.id,
                amount_rub=order.amount_rub,
                order_id=order.id,
                metadata={
                    "source": "wi_fulfill_fallback" if order.service_type == "white_internet" else "std_fulfill_fallback",
                    "reason": f"Компенсация заказа #{order.id}: {msg}",
                },
            )
        meta["mixed_fallback_credited"] = True
        meta["fulfillment_error"] = msg
        meta["fulfillment_fallback"] = msg
        meta["requires_manual_review"] = True
        order.metadata_ = meta
        flag_modified(order, "metadata_")
        await session.flush()

    @staticmethod
    async def fulfill_order(session: AsyncSession, order: Order) -> None:
        """Fulfill paid order linearly based on service_type."""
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
            return

        if order.service_type == "standard":
            from database.repositories import vless_subscription_repo

            vless_sub = await vless_subscription_repo.get_or_create_subscription(session, user.id)
            now = now_utc()
            meta = dict(order.metadata_ or {})
            if vless_sub.expires_at:
                meta["previous_subscription_end"] = vless_sub.expires_at.isoformat()
            if getattr(vless_sub, "device_limit", None) is not None:
                meta["previous_device_limit"] = vless_sub.device_limit
            order.metadata_ = meta

            op = meta.get("operation")
            if op == "upgrade":
                is_sub_active = bool(vless_sub.expires_at and vless_sub.expires_at > now)
                if not is_sub_active and (order.duration_days or 0) == 0:
                    msg = "Подписка истекла до оплаты улучшения"
                    await FulfillmentService._compensate_failed_fulfillment(
                        session, user, order, msg
                    )
                    logger.error(
                        "Standard upgrade failed for paid order %s (user %s): %s; compensated to balance",
                        order.id,
                        user.id,
                        msg,
                    )
                    return
                if order.device_limit and order.device_limit > (vless_sub.device_limit or 0):
                    vless_sub.device_limit = order.device_limit
                vless_sub.downgrade_cooldown_until = now + timedelta(
                    days=STANDARD_DOWNGRADE_COOLDOWN_DAYS
                )
            else:
                is_sub_active = bool(vless_sub.expires_at and vless_sub.expires_at > now)
                base = max(vless_sub.expires_at, now) if vless_sub.expires_at else now
                if order.duration_days > 0:
                    vless_sub.expires_at = base + timedelta(days=order.duration_days)
                if order.device_limit:
                    if not is_sub_active or order.device_limit >= (vless_sub.device_limit or 0):
                        vless_sub.device_limit = order.device_limit
                if op != "renew" and (order.device_limit or 0) > 2:
                    vless_sub.downgrade_cooldown_until = now + timedelta(
                        days=STANDARD_DOWNGRADE_COOLDOWN_DAYS
                    )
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
                force_sync=(meta.get("previous_device_limit") != vless_sub.device_limit),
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
                await FulfillmentService._compensate_failed_fulfillment(
                    session, user, order, msg
                )
                logger.error(
                    "WI fulfillment failed for paid order %s (user %s): %s; compensated to balance",
                    order.id,
                    user.id,
                    msg,
                )
                return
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

    @staticmethod
    async def _has_newer_limit_changing_order(
        session: AsyncSession,
        order: Order,
        *,
        service_type: str,
        limit_changing_wi_only: bool = False,
        wi_include_add_slot: bool = True,
    ) -> bool:
        """Return True when a newer active order supersedes previous device limits."""
        stmt = select(Order.id).where(
            Order.user_id == order.user_id,
            Order.service_type == service_type,
            Order.status.in_(("paid", "partially_refunded")),
            Order.id != order.id,
            Order.created_at > order.created_at,
        )
        if limit_changing_wi_only:
            if wi_include_add_slot:
                stmt = stmt.where(
                    or_(
                        Order.duration_days > 0,
                        Order.metadata_["operation"].astext == "add_device_slot",
                    )
                )
            else:
                stmt = stmt.where(Order.duration_days > 0)
        return (await session.scalar(stmt.limit(1))) is not None

    @staticmethod
    async def revoke_order(session: AsyncSession, order: Order) -> None:
        """Revoke order benefits upon external refund."""
        user = await session.get(User, order.user_id, with_for_update=True)
        if not user:
            return

        if order.service_type == "standard":
            from database.repositories import vless_subscription_repo

            vless_sub = await vless_subscription_repo.get_subscription_by_user_id(session, user.id)
            if not vless_sub:
                return
            meta = dict(order.metadata_ or {})
            op = meta.get("operation")
            prev_limit_before_revoke = getattr(vless_sub, "device_limit", None)
            if op == "upgrade":
                if (
                    "previous_device_limit" in meta
                    and not await FulfillmentService._has_newer_limit_changing_order(
                        session, order, service_type="standard"
                    )
                ):
                    try:
                        vless_sub.device_limit = int(meta["previous_device_limit"])
                    except (ValueError, TypeError):
                        pass
                vless_sub.version = (getattr(vless_sub, "version", 1) or 1) + 1
            elif order.duration_days > 0 and vless_sub.expires_at:
                now = now_utc()
                new_end = vless_sub.expires_at - timedelta(days=order.duration_days)
                cutoff = now - timedelta(hours=VPN_ACCESS_GRACE_HOURS + 1)
                if new_end <= now:
                    vless_sub.expires_at = cutoff
                else:
                    vless_sub.expires_at = new_end
                    if (
                        "previous_device_limit" in meta
                        and not await FulfillmentService._has_newer_limit_changing_order(
                            session, order, service_type="standard"
                        )
                    ):
                        try:
                            vless_sub.device_limit = int(meta["previous_device_limit"])
                        except (ValueError, TypeError):
                            pass
            await SubscriptionService._sync_access_state(
                session,
                user,
                vless_sub=vless_sub,
                force_sync=(
                    op != "upgrade"
                    and prev_limit_before_revoke != getattr(vless_sub, "device_limit", None)
                ),
            )
            if op == "upgrade":
                from services.vless_subscription_service import VlessSubscriptionService

                VlessSubscriptionService.ensure_synced_background(
                    user.id,
                    is_active=bool(vless_sub.is_active),
                    session=session,
                )
            logger.info(
                "Revoked standard order %s for user %s (expires_at=%s)",
                order.id,
                user.id,
                vless_sub.expires_at,
            )

        elif order.service_type == "white_internet":
            from config.enums import WhiteInternetProvisioningStatus, WhiteInternetStatus

            meta = dict(order.metadata_ or {})
            meta_op = meta.get("operation")
            target_sub_id = meta.get("subscription_id")

            def _sync_wi_revoke_quota_state(wi_sub) -> None:
                from config.constants import WHITE_INTERNET_MAX_QUOTA_BYTES

                max_extra_allowed = max(1, int(wi_sub.device_limit or 1)) * WHITE_INTERNET_MAX_QUOTA_BYTES
                if (wi_sub.extra_traffic_bytes or 0) > max_extra_allowed:
                    wi_sub.extra_traffic_bytes = max_extra_allowed
                elif (wi_sub.extra_traffic_bytes or 0) < 0:
                    wi_sub.extra_traffic_bytes = 0
                total_quota = int(wi_sub.base_traffic_bytes or 0) + int(wi_sub.extra_traffic_bytes or 0)
                used = max(
                    0,
                    int(wi_sub.traffic_used_bytes or 0)
                    - int(getattr(wi_sub, "traffic_overage_bytes", 0) or 0),
                )
                if wi_sub.status == WhiteInternetStatus.ACTIVE:
                    if total_quota - used <= 0:
                        wi_sub.status = WhiteInternetStatus.EXHAUSTED
                        wi_sub.status_reason = "traffic_exhausted"
                        wi_sub.provisioning_status = WhiteInternetProvisioningStatus.PENDING_DELETE
                    else:
                        wi_sub.provisioning_status = WhiteInternetProvisioningStatus.PENDING_UPDATE

            if meta_op == "add_device_slot" or (
                order.device_limit
                and (order.duration_days or 0) == 0
                and meta_op != "topup"
            ):
                from config.constants import (
                    WHITE_INTERNET_DEFAULT_DEVICE_LIMIT,
                    WHITE_INTERNET_EXTRA_DEVICE_TRAFFIC_BYTES,
                )
                from database.repositories.white_internet_repo import (
                    add_pending_revocation_uuids,
                    collect_displaced_wi_device_uuids,
                    get_subscription_by_user_id,
                )

                sub = await get_subscription_by_user_id(session, user.id)
                if sub:
                    if await FulfillmentService._has_newer_limit_changing_order(
                        session,
                        order,
                        service_type="white_internet",
                        limit_changing_wi_only=True,
                        wi_include_add_slot=False,
                    ):
                        logger.info(
                            "Skipped WI add_device_slot rollback for order %s: newer limit-changing order exists",
                            order.id,
                        )
                        return
                    before_limit = int(sub.device_limit or 1)
                    sub.device_limit = max(
                        WHITE_INTERNET_DEFAULT_DEVICE_LIMIT,
                        before_limit - 1,
                    )
                    if sub.pending_device_limit is not None:
                        sub.pending_device_limit = min(
                            int(sub.pending_device_limit),
                            int(sub.device_limit),
                        )
                    revoked_bytes = order.traffic_bytes or WHITE_INTERNET_EXTRA_DEVICE_TRAFFIC_BYTES
                    sub.base_traffic_bytes = max(
                        0,
                        (sub.base_traffic_bytes or 0) - revoked_bytes,
                    )
                    if int(sub.device_limit or 1) < before_limit:
                        displaced_uuids = await collect_displaced_wi_device_uuids(
                            session, user.id, int(sub.device_limit or 1)
                        )
                        if displaced_uuids:
                            await add_pending_revocation_uuids(session, sub.id, displaced_uuids)
                    _sync_wi_revoke_quota_state(sub)
                    sub.desired_version = (sub.desired_version or 0) + 1
                    await session.flush()
                    logger.info(
                        "Revoked White Internet device slot order %s for user %s (device_limit=%s, base_traffic_bytes=%s)",
                        order.id,
                        user.id,
                        sub.device_limit,
                        sub.base_traffic_bytes,
                    )
                return

            if meta_op == "topup" or (
                (order.traffic_bytes or 0) > 0 and (order.duration_days or 0) == 0
            ):
                from database.repositories.white_internet_repo import (
                    get_subscription_by_user_id,
                )

                sub = await get_subscription_by_user_id(session, user.id)
                if sub:
                    sub.extra_traffic_bytes = max(
                        0, (sub.extra_traffic_bytes or 0) - (order.traffic_bytes or 0)
                    )
                    _sync_wi_revoke_quota_state(sub)
                    sub.desired_version = (sub.desired_version or 0) + 1
                    await session.flush()
                    logger.info(
                        "Revoked White Internet topup order %s for user %s (-%s bytes, extra_traffic_bytes=%s)",
                        order.id,
                        user.id,
                        order.traffic_bytes,
                        sub.extra_traffic_bytes,
                    )
                return

            if meta_op == "renew" or (order.duration_days and order.duration_days > 0):
                from database.repositories.white_internet_repo import (
                    add_pending_revocation_uuids,
                    collect_displaced_wi_device_uuids,
                    get_subscription_by_user_id,
                )

                sub = await get_subscription_by_user_id(session, user.id)
                if sub and sub.expires_at:
                    now = now_utc()
                    new_expires = sub.expires_at - timedelta(days=order.duration_days)
                    if new_expires <= now:
                        await WhiteInternetService.deactivate_user_subscriptions(
                            session,
                            user.id,
                            reason="order_refunded",
                            target_subscription_id=target_sub_id,
                        )
                    else:
                        before_limit = int(sub.device_limit or 1)
                        sub.expires_at = new_expires
                        if (
                            "previous_device_limit" in meta
                            or "previous_base_traffic_bytes" in meta
                        ) and not await FulfillmentService._has_newer_limit_changing_order(
                            session,
                            order,
                            service_type="white_internet",
                            limit_changing_wi_only=True,
                        ):
                            if "previous_device_limit" in meta:
                                try:
                                    sub.device_limit = max(1, int(meta["previous_device_limit"]))
                                except (ValueError, TypeError):
                                    pass
                            if "previous_base_traffic_bytes" in meta:
                                try:
                                    sub.base_traffic_bytes = max(
                                        0, int(meta["previous_base_traffic_bytes"])
                                    )
                                except (ValueError, TypeError):
                                    pass
                        if (sub.device_limit or 1) < before_limit:
                            displaced_uuids = await collect_displaced_wi_device_uuids(
                                session, user.id, int(sub.device_limit or 1)
                            )
                            if displaced_uuids:
                                await add_pending_revocation_uuids(session, sub.id, displaced_uuids)
                        _sync_wi_revoke_quota_state(sub)
                        sub.desired_version = (sub.desired_version or 0) + 1
                        await session.flush()
                        logger.info(
                            "Revoked White Internet renewal order %s for user %s (expires_at rolled back to %s)",
                            order.id,
                            user.id,
                            sub.expires_at,
                        )
                    return

            await WhiteInternetService.deactivate_user_subscriptions(
                session,
                user.id,
                reason="order_refunded",
                target_subscription_id=target_sub_id,
            )
            logger.info("Revoked White Internet order %s (sub %s) for user %s", order.id, target_sub_id, user.id)
