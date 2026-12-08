"""Business logic orchestration for White Internet subscriptions, quotas, and client integration."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot import texts
from config.constants import (
    CANONICAL_XHTTP_PROFILE,
    CANONICAL_XHTTP_TURBOFLARE_PROFILE,
    DEFAULT_WHITE_INTERNET_PATH,
    WHITE_INTERNET_BASE_DURATION_DAYS,
    WHITE_INTERNET_BASE_TRAFFIC_BYTES,
    WHITE_INTERNET_MAX_DEVICE_LIMIT,
    WHITE_INTERNET_MAX_EXPIRY_DAYS,
    WHITE_INTERNET_MAX_QUOTA_BYTES,
    WHITE_INTERNET_TLS_FINGERPRINT,
    WHITE_INTERNET_TOPUP_PACKS,
    resolve_client_fingerprint,
)
from config.enums import (
    WhiteInternetProvisioningStatus,
    WhiteInternetStatus,
)
from config.tariffs import calculate_wi_add_slot_quote, calculate_wi_tier_price
from database.models import Server, WhiteInternetSubscription
from database.repositories import servers_repo, white_internet_repo
from database.repositories.account_ledger_repo import lock_checkout_user
from services.xray_node_client import SyncResult, XrayNodeClient, _sanitize_url
from utils.admin import is_admin
from utils.datetime_helpers import now_utc

logger = logging.getLogger(__name__)

_BACKGROUND_TASKS: set[asyncio.Task] = set()


_effective_device_limit = white_internet_repo._effective_device_limit


async def _deprovision_old_node_safe(
    api_url: str, api_key: str, client_uuid: str, version: int
) -> None:
    try:
        async with XrayNodeClient() as client:
            await client.sync_client(
                api_url,
                api_key,
                client_uuid=client_uuid,
                is_active=False,
                version=version,
                service="white_internet",
            )
    except Exception as exc:
        logger.warning("Failed to deprovision old hub node %s: %s", _sanitize_url(api_url), exc)


def _dispatch_deprovision(
    server: Server | None,
    client_uuid: str,
    version: int,
    *,
    session: AsyncSession | None = None,
    context: str = "",
) -> None:
    if not server or not server.api_url or not server.api_key:
        return

    async def _runner() -> None:
        await _deprovision_old_node_safe(
            server.api_url,
            server.api_key,
            client_uuid=client_uuid,
            version=version,
        )

    if session is not None and hasattr(session, "info") and isinstance(session.info, dict):
        from database.connection import queue_post_commit_task

        queue_post_commit_task(session, _runner)
        return

    try:
        task = asyncio.create_task(_runner())
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
    except Exception as exc:
        logger.warning("Failed to schedule deprovision task (%s): %s", context, exc)


def _normalize_base_path(path: str | None) -> str:
    cleaned = (path or "").strip().rstrip("/")
    if cleaned.endswith("/default"):
        cleaned = cleaned[:-8].rstrip("/")
    if not cleaned:
        cleaned = DEFAULT_WHITE_INTERNET_PATH.rstrip("/")
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    return cleaned


class WhiteInternetService:
    """Service managing the White Internet product lifecycle."""

    @staticmethod
    async def get_hub_nodes(session: AsyncSession) -> list[Server]:
        return await servers_repo.get_wi_capable_ru_hubs(session)

    @staticmethod
    async def dispatch_revoke_uuids(
        session: AsyncSession,
        wi_sub: WhiteInternetSubscription,
        uuids: list[str] | tuple[str, ...],
        *,
        context: str,
    ) -> None:
        """Queue post-commit deprovisioning of specific UUIDs on all WI revocation ru_hubs."""
        clean_uuids = list(dict.fromkeys(str(u) for u in uuids if u))
        if not clean_uuids:
            return
        wi_hubs = await servers_repo.get_wi_revocation_ru_hubs(session)
        version = wi_sub.desired_version
        for hub in wi_hubs:
            for rev_u in clean_uuids:
                _dispatch_deprovision(
                    hub,
                    rev_u,
                    version,
                    session=session,
                    context=context,
                )

    @classmethod
    async def revoke_device_uuids(
        cls,
        session: AsyncSession,
        wi_sub: WhiteInternetSubscription,
        uuids: list[str] | tuple[str, ...],
        *,
        context: str,
        reason: str,
        sync_remaining: bool = True,
        clear_active_revocations: bool = False,
        bump_version: bool = True,
    ) -> None:
        """Persist pending WI UUID revocations and queue ru_hub revocation + optional inline sync."""
        clean_uuids = list(dict.fromkeys(str(u) for u in uuids if u))
        if not clean_uuids:
            return
        wi_sub = await white_internet_repo.get_subscription_with_lock(session, wi_sub.id) or wi_sub
        await white_internet_repo.add_pending_revocation_uuids(session, wi_sub.id, clean_uuids)
        if clear_active_revocations:
            await white_internet_repo.clear_active_pending_revocations(session, wi_sub)

        now = now_utc()
        is_live = wi_sub.status in (WhiteInternetStatus.ACTIVE, WhiteInternetStatus.PENDING) and (
            wi_sub.expires_at is None or wi_sub.expires_at > now
        )
        if bump_version and is_live:
            wi_sub.desired_version = (wi_sub.desired_version or 1) + 1
        if is_live:
            wi_sub.provisioning_status = WhiteInternetProvisioningStatus.PENDING_UPDATE
        await session.flush()

        await cls.dispatch_revoke_uuids(session, wi_sub, clean_uuids, context=context)

        if sync_remaining and is_live:
            await cls.queue_inline_sync(
                session,
                wi_sub,
                reason=reason,
                force=True,
            )

    @staticmethod
    async def _check_topup_quota_cap(
        session: AsyncSession,
        sub: WhiteInternetSubscription,
        pack_gb: int,
    ) -> tuple[bool, str | None]:
        pack_bytes = pack_gb * (1024**3)
        effective_devices = _effective_device_limit(sub)
        max_quota_allowed = effective_devices * WHITE_INTERNET_MAX_QUOTA_BYTES
        current_available = await white_internet_repo.get_available_quota_bytes(session, sub.id)
        if current_available + pack_bytes > max_quota_allowed:
            return (
                False,
                texts.WL_CAP_EXCEEDED.format(
                    gb=pack_gb,
                    limit=max_quota_allowed // (1024**3),
                    available=current_available // (1024**3),
                ),
            )
        return True, None

    @classmethod
    async def prepare_checkout_quote(
        cls,
        session: AsyncSession,
        user_id: int,
        *,
        device_limit: int | None = None,
        gb: int | None = None,
        operation: str | None = None,
        allow_early_downgrade: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Validate WI checkout preconditions and return base quote before gateway/ledger."""
        ref_now = now or now_utc()
        wi_sub = await white_internet_repo.get_subscription_by_user_id(session, user_id)
        op = operation or ("renew" if wi_sub else "purchase")
        if wi_sub is not None:
            if (
                wi_sub.status == WhiteInternetStatus.DISABLED
                and op in ("add_device_slot", "topup", "topup_gb")
            ):
                raise ValueError(texts.WL_SUB_DISABLED)
            if (
                getattr(wi_sub, "provisioning_status", None)
                == WhiteInternetProvisioningStatus.PENDING_DELETE
                and not (op == "renew" and wi_sub.status == WhiteInternetStatus.EXPIRED)
            ):
                raise ValueError(texts.WL_DEACTIVATION_PENDING)

        final_devices = device_limit
        traffic_bytes = 0

        if op == "add_device_slot":
            if wi_sub is None:
                raise ValueError(texts.WL_NO_SUB)
            if wi_sub.status == WhiteInternetStatus.PENDING:
                raise ValueError(texts.WL_SUB_NOT_READY)
            if wi_sub.status == WhiteInternetStatus.EXPIRED or (
                wi_sub.expires_at and wi_sub.expires_at <= ref_now
            ):
                raise ValueError(texts.WL_SUB_EXPIRED)
            cur_wi_limit = max(1, int(getattr(wi_sub, "device_limit", 1) or 1))
            if cur_wi_limit >= WHITE_INTERNET_MAX_DEVICE_LIMIT:
                raise ValueError(texts.WL_DEVICE_LIMIT_MAX_REACHED)
            base_cost, gb_added = calculate_wi_add_slot_quote(wi_sub.expires_at, now=ref_now)
            return {
                "op": op,
                "base_cost": base_cost,
                "final_devices": min(WHITE_INTERNET_MAX_DEVICE_LIMIT, cur_wi_limit + 1),
                "final_duration": 0,
                "traffic_bytes": gb_added * (1024**3),
                "description": "Доп. устройство высокой устойчивости",
                "welcome_eligible": False,
            }

        if op in ("topup", "topup_gb"):
            op = "topup"
            if gb is None or int(gb) not in WHITE_INTERNET_TOPUP_PACKS:
                raise ValueError(f"Unsupported traffic pack: {gb}")
            if wi_sub is None:
                raise ValueError(texts.WL_NO_SUB)
            if wi_sub.status == WhiteInternetStatus.PENDING:
                raise ValueError(texts.WL_SUB_NOT_READY)
            if wi_sub.status == WhiteInternetStatus.EXPIRED or (
                wi_sub.expires_at and wi_sub.expires_at <= ref_now
            ):
                raise ValueError(texts.WL_SUB_EXPIRED)
            pack_gb = int(gb)
            cap_ok, cap_err = await cls._check_topup_quota_cap(session, wi_sub, pack_gb)
            if not cap_ok:
                raise ValueError(cap_err or texts.WL_CAP_EXCEEDED)
            return {
                "op": op,
                "base_cost": WHITE_INTERNET_TOPUP_PACKS[pack_gb],
                "final_devices": final_devices,
                "final_duration": 0,
                "traffic_bytes": pack_gb * (1024**3),
                "description": f"Доп. пакет трафика {pack_gb} ГБ",
                "welcome_eligible": False,
            }

        if wi_sub is not None and wi_sub.status == WhiteInternetStatus.DISABLED:
            op = "purchase"
        elif wi_sub is not None and op == "purchase":
            if (
                wi_sub.status in (WhiteInternetStatus.PENDING, WhiteInternetStatus.ACTIVE)
                and wi_sub.expires_at
                and wi_sub.expires_at > ref_now
            ):
                raise ValueError(texts.WL_ALREADY_ACTIVE)
            op = "renew"

        if op == "renew":
            if wi_sub is None:
                op = "purchase"
            else:
                if wi_sub.status == WhiteInternetStatus.PENDING:
                    raise ValueError(texts.WL_SUB_NOT_READY)
                base_time = (
                    wi_sub.expires_at
                    if (wi_sub.expires_at and wi_sub.expires_at > ref_now)
                    else ref_now
                )
                if base_time + timedelta(
                    days=WHITE_INTERNET_BASE_DURATION_DAYS
                ) > ref_now + timedelta(days=WHITE_INTERNET_MAX_EXPIRY_DAYS):
                    raise ValueError(texts.WL_RENEWAL_HORIZON_EXCEEDED)

        is_active_period = bool(
            wi_sub is not None
            and wi_sub.expires_at is not None
            and wi_sub.expires_at > ref_now
            and wi_sub.status not in (WhiteInternetStatus.EXPIRED, WhiteInternetStatus.DISABLED)
        )
        if op == "renew" and wi_sub is not None:
            cur_limit = max(1, min(WHITE_INTERNET_MAX_DEVICE_LIMIT, int(wi_sub.device_limit or 1)))
            if device_limit is not None:
                d_limit = max(1, min(WHITE_INTERNET_MAX_DEVICE_LIMIT, int(device_limit)))
                if is_active_period and not allow_early_downgrade and d_limit < cur_limit:
                    raise ValueError(
                        "Снизить число слотов можно со следующего периода в разделе «Слоты и трафик»."
                    )
            elif (not is_active_period or allow_early_downgrade) and wi_sub.pending_device_limit is not None:
                d_limit = max(
                    1,
                    min(WHITE_INTERNET_MAX_DEVICE_LIMIT, int(wi_sub.pending_device_limit)),
                )
            else:
                d_limit = cur_limit
        else:
            d_limit = max(1, min(WHITE_INTERNET_MAX_DEVICE_LIMIT, int(device_limit or 1)))

        return {
            "op": op,
            "base_cost": calculate_wi_tier_price(d_limit),
            "final_devices": d_limit,
            "final_duration": WHITE_INTERNET_BASE_DURATION_DAYS,
            "traffic_bytes": traffic_bytes,
            "description": f"Доп. опция высокой устойчивости ({d_limit} устр., 30 дн.)",
            "welcome_eligible": op == "purchase" or (op == "renew" and not is_active_period),
        }

    @classmethod
    async def queue_inline_sync(
        cls,
        session: AsyncSession,
        sub: WhiteInternetSubscription,
        *,
        reason: str,
        hub_nodes: list[Server] | None = None,
        force: bool = False,
    ) -> None:
        """Queue post-commit inline sync to WI ru_hub nodes."""
        if sub.status not in (WhiteInternetStatus.ACTIVE, WhiteInternetStatus.PENDING):
            return
        pending_statuses = (
            WhiteInternetProvisioningStatus.PENDING_CREATE,
            WhiteInternetProvisioningStatus.PENDING_UPDATE,
        )
        if not force and sub.provisioning_status not in pending_statuses:
            return
        hubs = hub_nodes if hub_nodes is not None else await cls.get_hub_nodes(session)
        target_hubs = [
            (h.id, h.api_url, h.api_key, h.xray_instance_epoch)
            for h in hubs
            if h.api_url and h.api_key
        ]
        if not target_hubs:
            return

        from database.connection import queue_post_commit_task, session_scope

        sub_id_snap = sub.id
        ver_snap = int(sub.desired_version or 1)
        idem_key = f"{reason}:{sub_id_snap}:{ver_snap}:{force}"

        async def _post_commit_sync() -> None:
            async with session_scope() as read_sess:
                bg_sub = await white_internet_repo.get_subscription_by_id(read_sess, sub_id_snap)
                if bg_sub is None or bg_sub.status not in (
                    WhiteInternetStatus.ACTIVE,
                    WhiteInternetStatus.PENDING,
                ):
                    return
                if not force and bg_sub.provisioning_status not in pending_statuses:
                    return
                sync_inputs = await cls._collect_inline_sync_inputs(read_sess, bg_sub)
                if sync_inputs is None:
                    return
                target_version, all_uuids, displaced_dev_uuids = sync_inputs

            synced_states, all_ok = await cls._sync_hubs_http(
                target_hubs,
                all_uuids,
                displaced_dev_uuids,
                target_version,
                idempotency_key=idem_key,
            )

            async with session_scope() as write_sess:
                locked_sub = await white_internet_repo.get_subscription_with_lock(
                    write_sess, sub_id_snap
                )
                if locked_sub is None:
                    return
                active_hubs = await cls.get_hub_nodes(write_sess)
                await cls._apply_inline_sync_results(
                    write_sess,
                    locked_sub,
                    target_version,
                    synced_states,
                    all_ok,
                    active_hubs=active_hubs,
                )

        queue_post_commit_task(session, _post_commit_sync)

    @classmethod
    async def purchase_subscription(
        cls,
        session: AsyncSession,
        user_id: int,
        device_limit: int = 1,
        duration_days: int = WHITE_INTERNET_BASE_DURATION_DAYS,
    ):
        user = await lock_checkout_user(session, user_id)
        if user is None:
            return False, texts.WL_USER_NOT_FOUND, None
        existing = await white_internet_repo.get_subscription_by_user_id(session, user_id)
        now = now_utc()
        if existing is not None:
            if (
                getattr(existing, "provisioning_status", None)
                == WhiteInternetProvisioningStatus.PENDING_DELETE
            ):
                return False, texts.WL_DEACTIVATION_PENDING, existing
            elif existing.status == WhiteInternetStatus.DISABLED:
                # Re-activate disabled subscription in-place to preserve legacy /sub/wl/{token}
                pass
            elif existing.status in (
                WhiteInternetStatus.PENDING,
                WhiteInternetStatus.ACTIVE,
                WhiteInternetStatus.EXHAUSTED,
            ) and existing.expires_at and existing.expires_at > now:
                return False, texts.WL_ALREADY_ACTIVE, existing
            else:
                # Existing expired subscription routes to renew_subscription to preserve UUID and token
                if not existing.token:
                    existing.token = secrets.token_hex(32)
                return await cls.renew_subscription(
                    session,
                    user_id,
                    target_device_limit=device_limit,
                    duration_days=duration_days,
                )

        # Pre-Debit Validation: verify mandatory tariff quota BEFORE touching ledger
        if not WHITE_INTERNET_BASE_TRAFFIC_BYTES or WHITE_INTERNET_BASE_TRAFFIC_BYTES <= 0:
            raise ValueError(
                "White Internet tariff missing mandatory base_quota_bytes"
            )

        hub_nodes = await cls.get_hub_nodes(session)
        if not hub_nodes:
            logger.warning("No available hub node for white internet purchase")
            return False, texts.WL_NO_SERVERS_AVAILABLE, None

        clamped_devices = max(1, min(WHITE_INTERNET_MAX_DEVICE_LIMIT, int(device_limit)))
        base_bytes = clamped_devices * WHITE_INTERNET_BASE_TRAFFIC_BYTES

        if existing is not None:
            sub = await white_internet_repo.get_subscription_with_lock(session, existing.id) or existing
            if not sub.token:
                sub.token = secrets.token_hex(32)
            if not sub.uuid:
                sub.uuid = str(uuid.uuid4())
            sub.status = WhiteInternetStatus.PENDING
            sub.status_reason = None
            sub.started_at = now
            sub.expires_at = now + timedelta(days=duration_days)
            sub.base_traffic_bytes = base_bytes
            sub.extra_traffic_bytes = 0
            sub.device_limit = clamped_devices
            sub.pending_device_limit = None
            sub.pending_from = None
            sub.notified_3d = False
            sub.notified_1d = False
            sub.notified_2h = False
            sub.notified_expired = False
            sub.notified_90p = False
            sub.traffic_used_bytes = 0
            sub.traffic_uplink_bytes = 0
            sub.traffic_downlink_bytes = 0
            sub.traffic_overage_bytes = 0
            sub.desired_version = (existing.desired_version or 1) + 1
            sub.provisioning_status = WhiteInternetProvisioningStatus.PENDING_UPDATE
            await white_internet_repo.clear_active_pending_revocations(session, sub)
        else:
            sub = await white_internet_repo.create_white_internet_subscription(
                session,
                user_id=user.id,
                token=secrets.token_hex(32),
                uuid=str(uuid.uuid4()),
                duration_days=duration_days,
                base_bytes=base_bytes,
                device_limit=clamped_devices,
            )
        await session.flush()

        await cls.queue_inline_sync(
            session, sub, reason="purchase", hub_nodes=hub_nodes, force=True
        )
        logger.info(
            "White Internet subscription purchased: user_id=%s, sub_id=%s, days=%s, devices=%s",
            user.id,
            sub.id,
            duration_days,
            clamped_devices,
        )
        return True, texts.WL_BUY_SUCCESS, sub

    @classmethod
    async def renew_subscription(
        cls,
        session: AsyncSession,
        user_id: int,
        target_device_limit: int | None = None,
        duration_days: int = WHITE_INTERNET_BASE_DURATION_DAYS,
    ):
        user = await lock_checkout_user(session, user_id)
        if user is None:
            return False, texts.WL_USER_NOT_FOUND, None
        sub = await white_internet_repo.get_subscription_by_user_id(session, user_id)
        if sub is None:
            return False, texts.WL_SUB_NOT_FOUND, None
        if sub.status == WhiteInternetStatus.DISABLED:
            return False, texts.WL_SUB_DISABLED, None
        if sub.status == WhiteInternetStatus.PENDING:
            return False, texts.WL_SUB_NOT_READY, None

        if (
            getattr(sub, "provisioning_status", None)
            == WhiteInternetProvisioningStatus.PENDING_DELETE
            and sub.status != WhiteInternetStatus.EXPIRED
        ):
            return False, texts.WL_DEACTIVATION_PENDING, None

        # Pre-Debit Validation: verify mandatory tariff quota BEFORE touching ledger
        if not WHITE_INTERNET_BASE_TRAFFIC_BYTES or WHITE_INTERNET_BASE_TRAFFIC_BYTES <= 0:
            raise ValueError(
                "White Internet tariff missing mandatory base_quota_bytes"
            )

        hub_nodes = await cls.get_hub_nodes(session)
        if not hub_nodes:
            logger.warning("No available hub node for white internet renewal")
            return False, texts.WL_NO_SERVERS_AVAILABLE, None

        now = now_utc()
        base_time = sub.expires_at if sub.expires_at and sub.expires_at > now else now
        if base_time + timedelta(days=duration_days) > now + timedelta(
            days=WHITE_INTERNET_MAX_EXPIRY_DAYS
        ):
            return False, texts.WL_RENEWAL_HORIZON_EXCEEDED, None

        is_early_renewal = bool(
            sub.expires_at is not None
            and sub.expires_at > now
            and sub.status != WhiteInternetStatus.EXPIRED
        )
        if target_device_limit is not None:
            sub_device_limit = max(1, min(WHITE_INTERNET_MAX_DEVICE_LIMIT, int(target_device_limit)))
        elif (not is_early_renewal) and sub.pending_device_limit is not None:
            sub_device_limit = sub.pending_device_limit
        else:
            sub_device_limit = max(1, getattr(sub, "device_limit", 1) or 1)
        tier_base_bytes = sub_device_limit * WHITE_INTERNET_BASE_TRAFFIC_BYTES

        renewed = await white_internet_repo.renew_subscription_atomic(
            session,
            subscription_id=sub.id,
            duration_days=duration_days,
            base_bytes=tier_base_bytes,
            target_device_limit=target_device_limit,
        )

        await session.flush()
        await cls.queue_inline_sync(session, renewed, reason="renew", hub_nodes=hub_nodes)

        logger.info(
            "White Internet subscription renewed: user_id=%s, sub_id=%s, days=%s",
            user.id,
            renewed.id,
            duration_days,
        )
        return True, texts.WL_RENEW_SUCCESS, renewed

    @classmethod
    async def purchase_device_slot(
        cls,
        session: AsyncSession,
        user_id: int,
        actor_telegram_id: int | None = None,
        extra_bytes: int | None = None,
    ) -> tuple[bool, str, WhiteInternetSubscription | None]:
        user = await lock_checkout_user(session, user_id)
        if user is None:
            return False, texts.WL_USER_NOT_FOUND, None

        is_owner = bool(actor_telegram_id is not None and user.telegram_id == actor_telegram_id)
        is_admin_actor = bool(actor_telegram_id is not None and is_admin(actor_telegram_id))
        if not (is_owner or is_admin_actor):
            return False, texts.WL_ADMIN_ONLY_ALERT, None

        sub = await white_internet_repo.get_subscription_by_user_id(session, user_id)
        if sub is None:
            return False, texts.WL_NO_SUB, None
        if sub.user_id != user.id:
            return False, texts.ERROR_ACCESS_DENIED, None
        now = now_utc()
        if sub.status in (WhiteInternetStatus.PENDING, WhiteInternetStatus.DISABLED):
            return False, texts.WL_SUB_NOT_READY, None
        if sub.status == WhiteInternetStatus.EXPIRED or (sub.expires_at and sub.expires_at <= now):
            return False, texts.WL_SUB_EXPIRED, None

        current_limit = _effective_device_limit(sub)
        if current_limit >= WHITE_INTERNET_MAX_DEVICE_LIMIT:
            return False, texts.WL_DEVICE_LIMIT_MAX_REACHED, None

        hub_nodes = await cls.get_hub_nodes(session)
        if not hub_nodes:
            logger.warning("No healthy hub node available for device slot")
            return False, texts.WL_NO_SERVERS_AVAILABLE, None

        price, gb_added = calculate_wi_add_slot_quote(sub.expires_at, now=now)
        added_bytes = extra_bytes if extra_bytes is not None else gb_added * (1024**3)

        updated_sub = await white_internet_repo.add_device_slot_atomic(
            session,
            subscription_id=sub.id,
            extra_bytes=added_bytes,
        )
        await session.flush()
        await cls.queue_inline_sync(
            session,
            updated_sub,
            reason="add_slot",
            hub_nodes=hub_nodes,
            force=True,
        )

        logger.info(
            "White Internet device slot purchased: user_id=%s, sub_id=%s, new_limit=%s",
            user.id,
            updated_sub.id,
            updated_sub.device_limit,
        )
        return True, texts.WL_ADD_DEVICE_SUCCESS.format(limit=updated_sub.device_limit), updated_sub

    @classmethod
    async def topup_quota(
        cls,
        session: AsyncSession,
        user_id: int,
        pack_gb: int,
        actor_telegram_id: int | None = None,
    ):
        if pack_gb not in WHITE_INTERNET_TOPUP_PACKS:
            return False, texts.WL_INVALID_TOPUP_PACK.format(gb=pack_gb), None
        user = await lock_checkout_user(session, user_id)
        if user is None:
            return False, texts.WL_USER_NOT_FOUND, None

        is_owner = bool(actor_telegram_id is not None and user.telegram_id == actor_telegram_id)
        is_admin_actor = bool(actor_telegram_id is not None and is_admin(actor_telegram_id))
        if not (is_owner or is_admin_actor):
            return False, texts.WL_ADMIN_ONLY_ALERT, None

        sub = await white_internet_repo.get_subscription_by_user_id(session, user_id)
        if sub is None:
            return False, texts.WL_NO_SUB, None
        if sub.user_id != user.id:
            return False, texts.ERROR_ACCESS_DENIED, None
        now = now_utc()
        if sub.status in (WhiteInternetStatus.PENDING, WhiteInternetStatus.DISABLED):
            return False, texts.WL_SUB_NOT_READY, None
        if sub.status == WhiteInternetStatus.EXPIRED or (sub.expires_at and sub.expires_at <= now):
            return False, texts.WL_SUB_EXPIRED, None

        hub_nodes = await cls.get_hub_nodes(session)
        if not hub_nodes:
            logger.warning("No healthy hub node available for topup")
            return False, texts.WL_NO_SERVERS_AVAILABLE, None

        cap_ok, cap_err = await cls._check_topup_quota_cap(session, sub, pack_gb)
        if not cap_ok:
            return False, cap_err, None

        grant = await white_internet_repo.topup_quota_atomic(
            session,
            subscription_id=sub.id,
            pack_gb=pack_gb,
        )

        await session.flush()
        await cls.queue_inline_sync(session, sub, reason="topup", hub_nodes=hub_nodes)

        logger.info(
            "White Internet traffic topped up: user_id=%s, sub_id=%s, pack_gb=%s",
            user.id,
            sub.id,
            pack_gb,
        )
        return True, texts.WL_TOPUP_SUCCESS.format(gb=pack_gb), grant

    @classmethod
    async def schedule_wi_downgrade(
        cls,
        session: AsyncSession,
        user_id: int,
        target_device_limit: int,
    ) -> tuple[bool, str, WhiteInternetSubscription | None]:
        """Schedule a deferred device limit downgrade for the end of the current billing period."""
        sub = await white_internet_repo.get_subscription_by_user_id(session, user_id)
        if sub is None:
            return False, texts.WL_NO_SUB, None
        try:
            updated = await white_internet_repo.schedule_downgrade_atomic(
                session,
                subscription_id=sub.id,
                target_device_limit=target_device_limit,
            )
            await session.flush()
            date_str = updated.pending_from.strftime("%d.%m.%Y") if updated.pending_from else ""
            return (
                True,
                f"Лимит устройств будет снижен до {updated.pending_device_limit} с {date_str}.",
                updated,
            )
        except white_internet_repo.WhiteInternetError as exc:
            return False, str(exc), None

    @classmethod
    async def cancel_wi_downgrade(
        cls,
        session: AsyncSession,
        user_id: int,
    ) -> tuple[bool, str, WhiteInternetSubscription | None]:
        """Cancel a scheduled deferred device limit downgrade."""
        sub = await white_internet_repo.get_subscription_by_user_id(session, user_id)
        if sub is None:
            return False, texts.WL_NO_SUB, None
        updated = await white_internet_repo.cancel_downgrade_atomic(
            session,
            subscription_id=sub.id,
        )
        await session.flush()
        return True, "Отложенное снижение лимита отменено.", updated

    @classmethod
    async def apply_due_wi_downgrades(
        cls,
        session: AsyncSession,
        now: datetime | None = None,
    ) -> int:
        """Apply all deferred White Internet downgrades whose pending_from has arrived."""
        return await white_internet_repo.apply_due_downgrades(session, now=now)

    @classmethod
    async def _collect_inline_sync_inputs(
        cls,
        session: AsyncSession,
        sub: WhiteInternetSubscription,
    ) -> tuple[int, list[str], list[str]] | None:
        """Validate subscription state and gather active/displaced UUIDs for node sync."""
        now = now_utc()
        sub_exp = sub.expires_at
        if sub_exp is not None and sub_exp.tzinfo is None:
            sub_exp = sub_exp.replace(tzinfo=timezone.utc)
        if (
            sub.status not in (WhiteInternetStatus.PENDING, WhiteInternetStatus.ACTIVE)
            or (sub_exp is not None and sub_exp <= now)
        ):
            return None
        from database.repositories import user_devices_repo

        wi_limit = _effective_device_limit(sub)
        devices = await user_devices_repo.list_user_devices(
            session, sub.user_id, wi_device_limit=wi_limit
        )
        assigned_dev_uuids = [
            str(d["device_uuid"])
            for d in devices
            if d.get("is_bi_assigned") and d.get("device_uuid")
        ]
        displaced_dev_uuids = [
            str(d["device_uuid"])
            for d in devices
            if not d.get("is_bi_assigned") and d.get("device_uuid")
        ]
        all_uuids = list(dict.fromkeys([sub.uuid, *assigned_dev_uuids]))
        target_version = sub.desired_version or 1
        return target_version, all_uuids, displaced_dev_uuids

    @classmethod
    async def _sync_hubs_http(
        cls,
        target_hubs: list[tuple[int, str, str, str | None]],
        all_uuids: list[str],
        displaced_dev_uuids: list[str],
        target_version: int,
        *,
        idempotency_key: str,
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Execute concurrent HTTP client sync across target WI ru_hub nodes outside DB transactions."""
        synced_states: dict[str, dict[str, Any]] = {}
        all_ok = True

        async def _sync_one_hub(
            xray_client: XrayNodeClient,
            srv_id: int,
            api_url: str,
            api_key: str,
            node_epoch: str | None,
        ) -> tuple[int, bool, str]:
            hub_ok = True
            for c_uuid in all_uuids:
                try:
                    resp = await xray_client.sync_client(
                        api_url,
                        api_key,
                        client_uuid=c_uuid,
                        is_active=True,
                        version=target_version,
                        expected_node_epoch=node_epoch,
                        idempotency_key=f"{idempotency_key}:{srv_id}:{c_uuid}",
                        service="white_internet",
                    )
                    sync_res = resp.result if hasattr(resp, "result") else resp[0]
                    if sync_res == SyncResult.ALREADY_NEWER:
                        inv_ok, inv_data, _ = await xray_client.get_inventory(
                            api_url, api_key, client_ids=[c_uuid], service="white_internet"
                        )
                        client_inv = (inv_data or {}).get("inventory", {}).get(c_uuid) if inv_ok else None
                        if not client_inv or client_inv.get("observed_state") != "active":
                            hub_ok = False
                    elif sync_res != SyncResult.APPLIED:
                        hub_ok = False
                except Exception as exc:
                    logger.warning("Inline WI sync failed for %s on hub %s: %s", c_uuid, srv_id, exc)
                    hub_ok = False

            for disp_uuid in displaced_dev_uuids:
                if disp_uuid and disp_uuid not in all_uuids:
                    try:
                        await xray_client.sync_client(
                            api_url,
                            api_key,
                            client_uuid=disp_uuid,
                            is_active=False,
                            version=target_version,
                            expected_node_epoch=node_epoch,
                            service="white_internet",
                        )
                    except Exception as exc:
                        logger.debug("Inline WI deprovision failed for displaced %s: %s", disp_uuid, exc)

            return srv_id, hub_ok, (node_epoch or "")

        try:
            async with XrayNodeClient(timeout=4.0) as xray_client:
                hub_results = await asyncio.gather(
                    *(
                        _sync_one_hub(xray_client, srv_id, api_url, api_key, node_epoch)
                        for srv_id, api_url, api_key, node_epoch in target_hubs
                    ),
                    return_exceptions=False,
                )
            for srv_id, hub_ok, epoch_str in hub_results:
                if hub_ok:
                    synced_states[str(srv_id)] = {
                        "version": target_version,
                        "epoch": epoch_str,
                        "active": True,
                    }
                else:
                    all_ok = False
        except Exception as exc:
            logger.warning("Inline multi-hub WI sync error: %s", exc)
            all_ok = False

        return synced_states, all_ok

    @classmethod
    async def _apply_inline_sync_results(
        cls,
        session: AsyncSession,
        sub: WhiteInternetSubscription,
        target_version: int,
        synced_states: dict[str, dict[str, Any]],
        all_ok: bool,
        *,
        active_hubs: list[Server] | None = None,
    ) -> bool:
        """Merge synced hub state onto the locked subscription and advance status if all hubs agree."""
        from sqlalchemy.orm.attributes import flag_modified

        node_sync_state = dict(getattr(sub, "node_sync_state", None) or {})
        state_changed = False
        for hub_key, next_entry in synced_states.items():
            prev_entry = node_sync_state.get(hub_key)
            prev_ver = (prev_entry.get("version") or 0) if isinstance(prev_entry, dict) else 0
            epoch_changed = (
                not isinstance(prev_entry, dict)
                or prev_entry.get("epoch") != next_entry.get("epoch")
            )
            if epoch_changed or prev_ver <= target_version:
                node_sync_state[hub_key] = next_entry
                state_changed = True
        if state_changed:
            sub.node_sync_state = node_sync_state
            flag_modified(sub, "node_sync_state")

        version_current = (sub.desired_version or 1) == target_version
        all_ready = bool(all_ok)
        if all_ready and active_hubs is not None:
            for hub in active_hubs:
                if not (hub.api_url and hub.api_key):
                    continue
                entry = node_sync_state.get(str(hub.id))
                if (
                    not isinstance(entry, dict)
                    or entry.get("active") is not True
                    or (entry.get("version") or 0) < target_version
                    or (bool(hub.xray_instance_epoch) and entry.get("epoch") != hub.xray_instance_epoch)
                ):
                    all_ready = False
                    break

        if (
            all_ready
            and version_current
            and sub.status in (WhiteInternetStatus.PENDING, WhiteInternetStatus.ACTIVE)
        ):
            sub.actual_version = target_version
            sub.status = WhiteInternetStatus.ACTIVE
            sub.provisioning_status = WhiteInternetProvisioningStatus.ACTIVE
            sub.last_synced_at = now_utc()

        await session.flush()
        return all_ready

    @classmethod
    async def _try_inline_sync_multi(
        cls,
        session: AsyncSession,
        sub: WhiteInternetSubscription,
        target_hubs: list[tuple[int, str, str, str | None]],
        *,
        idempotency_key: str,
    ) -> bool:
        """Best-effort inline sync across all target WI ru_hub nodes."""
        if not target_hubs:
            return False
        sync_inputs = await cls._collect_inline_sync_inputs(session, sub)
        if sync_inputs is None:
            return False
        target_version, all_uuids, displaced_dev_uuids = sync_inputs
        synced_states, all_ok = await cls._sync_hubs_http(
            target_hubs,
            all_uuids,
            displaced_dev_uuids,
            target_version,
            idempotency_key=idempotency_key,
        )
        return await cls._apply_inline_sync_results(
            session,
            sub,
            target_version,
            synced_states,
            all_ok,
        )

    @classmethod
    async def deactivate_user_subscriptions(
        cls,
        session: AsyncSession,
        user_id: int,
        reason: str = "deactivated",
        *,
        target_subscription_id: int | None = None,
    ) -> list[WhiteInternetSubscription]:
        """Deactivate and deprovision White Internet subscriptions across ALL WI ru_hub nodes."""
        stmt = (
            select(WhiteInternetSubscription)
            .where(
                WhiteInternetSubscription.user_id == user_id,
                WhiteInternetSubscription.status != WhiteInternetStatus.DISABLED,
            )
            .with_for_update()
        )
        if target_subscription_id is not None:
            stmt = stmt.where(WhiteInternetSubscription.id == target_subscription_id)
        res = await session.execute(stmt)
        subs = list(res.scalars().all())

        deactivated: list[WhiteInternetSubscription] = []
        for sub in subs:
            sub.status = WhiteInternetStatus.DISABLED
            sub.status_reason = reason
            sub.desired_version += 1
            sub.provisioning_status = WhiteInternetProvisioningStatus.PENDING_DELETE
            deactivated.append(sub)

        await session.flush()

        from database.models import UserDevice

        dev_uuids = (
            await session.scalars(
                select(UserDevice.device_uuid).where(
                    UserDevice.user_id == user_id,
                    UserDevice.device_uuid.is_not(None),
                )
            )
        ).all()
        hubs = await servers_repo.get_wi_revocation_ru_hubs(session)
        for sub in deactivated:
            target_uuids = sorted({sub.uuid, *[str(u) for u in dev_uuids if u]})
            await white_internet_repo.add_pending_revocation_uuids(
                session, sub.id, target_uuids
            )
            for hub_server in hubs:
                for target_uuid in target_uuids:
                    _dispatch_deprovision(
                        hub_server,
                        client_uuid=target_uuid,
                        version=sub.desired_version,
                        context=f"deactivate sub {sub.id}",
                        session=session,
                    )

        logger.info(
            "White Internet subscriptions deactivated: user_id=%s, count=%s, reason=%s",
            user_id,
            len(deactivated),
            reason,
        )
        return deactivated

    @classmethod
    async def extend_subscription(
        cls,
        session: AsyncSession,
        user_id: int,
        days: int,
    ) -> tuple[bool, str, WhiteInternetSubscription | None]:
        """Extend the expiration date of a user's White Internet subscription."""
        sub = await white_internet_repo.get_subscription_by_user_id(session, user_id)
        if sub is None:
            return False, texts.ADMIN_WI_SUB_NOT_FOUND, None

        try:
            sub = await white_internet_repo.extend_subscription_atomic(
                session, sub.id, days
            )
        except white_internet_repo.WhiteInternetError as exc:
            return False, str(exc), None

        hub_nodes = await cls.get_hub_nodes(session)
        if hub_nodes:
            await cls.queue_inline_sync(
                session,
                sub,
                reason=f"admin_extend:{days}",
                hub_nodes=hub_nodes,
            )

        return True, "ok", sub

    @classmethod
    async def reactivate_after_hold_cleared(
        cls,
        session: AsyncSession,
        user_id: int,
    ) -> tuple[WhiteInternetSubscription | None, bool]:
        """Restore a financial-hold disabled WI subscription when hold is cleared.

        Returns (locked_sub_if_updated, reactivated_as_active). Caller handles post-commit sync.
        """
        now = now_utc()
        wi_sub = await white_internet_repo.get_subscription_by_user_id(session, user_id)
        if (
            wi_sub is None
            or wi_sub.status != WhiteInternetStatus.DISABLED
            or not wi_sub.expires_at
            or wi_sub.expires_at <= now
            or wi_sub.status_reason not in (None, "", "financial_hold")
        ):
            return None, False

        other_live_wi_id = await session.scalar(
            select(WhiteInternetSubscription.id)
            .where(
                WhiteInternetSubscription.user_id == user_id,
                WhiteInternetSubscription.id != wi_sub.id,
                WhiteInternetSubscription.status.in_([
                    WhiteInternetStatus.PENDING,
                    WhiteInternetStatus.ACTIVE,
                    WhiteInternetStatus.EXHAUSTED,
                ]),
            )
            .limit(1)
        )
        if other_live_wi_id is not None:
            return None, False

        locked_wi = await white_internet_repo.get_subscription_with_lock(session, wi_sub.id)
        if (
            locked_wi is None
            or locked_wi.status != WhiteInternetStatus.DISABLED
            or not locked_wi.expires_at
            or locked_wi.expires_at <= now
            or locked_wi.status_reason not in (None, "", "financial_hold")
        ):
            return None, False

        total_quota = (locked_wi.base_traffic_bytes or 0) + (locked_wi.extra_traffic_bytes or 0)
        used_quota = max(
            0,
            (locked_wi.traffic_used_bytes or 0) - (locked_wi.traffic_overage_bytes or 0),
        )
        if total_quota > 0 and used_quota < total_quota:
            locked_wi.status = WhiteInternetStatus.ACTIVE
            locked_wi.status_reason = None
            locked_wi.provisioning_status = WhiteInternetProvisioningStatus.PENDING_UPDATE
            locked_wi.desired_version = (locked_wi.desired_version or 1) + 1
            await white_internet_repo.clear_active_pending_revocations(session, locked_wi)
            await session.flush()
            return locked_wi, True

        if total_quota > 0 and used_quota >= total_quota:
            locked_wi.status = WhiteInternetStatus.EXHAUSTED
            locked_wi.status_reason = "quota_exhausted"
            locked_wi.provisioning_status = WhiteInternetProvisioningStatus.SYNCED_INACTIVE
            await session.flush()
            return locked_wi, False

        return None, False

    @classmethod
    async def adjust_admin_device_limit_and_quota(
        cls,
        session: AsyncSession,
        user_id: int,
        wi_sub: WhiteInternetSubscription,
        new_device_limit: int,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Apply immediate admin device_limit change, displacement revocations, and ACTIVE/EXHAUSTED transition."""
        now = now or now_utc()
        before_limit = int(wi_sub.device_limit or 0)
        if new_device_limit == before_limit:
            return {
                "changed": False,
                "before_limit": before_limit,
                "transitioned_to_exhausted": False,
                "displaced_uuids": [],
            }

        wi_sub.device_limit = new_device_limit
        wi_sub.base_traffic_bytes = new_device_limit * WHITE_INTERNET_BASE_TRAFFIC_BYTES
        wi_sub.pending_device_limit = None
        wi_sub.pending_from = None
        wi_sub.desired_version = (wi_sub.desired_version or 1) + 1

        used_quota = max(0, (wi_sub.traffic_used_bytes or 0) - (wi_sub.traffic_overage_bytes or 0))
        max_quota_allowed = max(1, new_device_limit) * WHITE_INTERNET_MAX_QUOTA_BYTES
        max_extra = max(0, max_quota_allowed + used_quota - (wi_sub.base_traffic_bytes or 0))
        if (wi_sub.extra_traffic_bytes or 0) > max_extra:
            wi_sub.extra_traffic_bytes = max_extra

        displaced_uuids: list[str] = []
        if new_device_limit < before_limit:
            displaced_uuids = await white_internet_repo.collect_displaced_wi_device_uuids(
                session, user_id, new_device_limit
            )
            if displaced_uuids:
                await white_internet_repo.add_pending_revocation_uuids(
                    session, wi_sub.id, displaced_uuids
                )

        total_quota = (wi_sub.base_traffic_bytes or 0) + (wi_sub.extra_traffic_bytes or 0)
        transitioned_to_exhausted = False
        if (
            wi_sub.status == WhiteInternetStatus.ACTIVE
            and total_quota > 0
            and used_quota >= total_quota
        ):
            wi_sub.status = WhiteInternetStatus.EXHAUSTED
            wi_sub.status_reason = "quota_exhausted"
            wi_sub.provisioning_status = WhiteInternetProvisioningStatus.PENDING_DELETE
            transitioned_to_exhausted = True
        elif (
            wi_sub.status == WhiteInternetStatus.EXHAUSTED
            and total_quota > used_quota
            and (wi_sub.expires_at is None or wi_sub.expires_at > now)
        ):
            wi_sub.status = WhiteInternetStatus.ACTIVE
            wi_sub.status_reason = None
            wi_sub.provisioning_status = WhiteInternetProvisioningStatus.PENDING_UPDATE
            await white_internet_repo.clear_active_pending_revocations(session, wi_sub)
        elif wi_sub.status == WhiteInternetStatus.ACTIVE:
            wi_sub.provisioning_status = WhiteInternetProvisioningStatus.PENDING_UPDATE
            if new_device_limit > before_limit:
                await white_internet_repo.clear_active_pending_revocations(session, wi_sub)

        await session.flush()
        return {
            "changed": True,
            "before_limit": before_limit,
            "transitioned_to_exhausted": transitioned_to_exhausted,
            "displaced_uuids": displaced_uuids,
        }

    @staticmethod
    def _ensure_country_flag(name: str, code: str = "") -> str:
        """Prepend country flag emoji if missing based on ISO code or common country name."""
        from services.admin_nodes_service import country_code_to_flag

        clean_name = (name or "").strip()
        if not clean_name:
            return clean_name
        if any("\U0001f1e6" <= ch <= "\U0001f1ff" for ch in clean_name):
            return clean_name

        c = (code or "").strip().lower()
        lookup = f"{c} {clean_name.lower()}"
        name_to_iso = {
            "germany": "DE",
            "sweden": "SE",
            "estonia": "EE",
            "finland": "FI",
            "netherlands": "NL",
            "poland": "PL",
            "france": "FR",
            "united_kingdom": "GB",
            "britain": "GB",
            "usa": "US",
            "russia": "RU",
            "turkey": "TR",
            "kazakhstan": "KZ",
            "austria": "AT",
            "switzerland": "CH",
        }
        iso = "GB" if c == "uk" else (c if len(c) == 2 and c.isalpha() else "")
        if not iso:
            for name_kw, mapped_iso in name_to_iso.items():
                if name_kw in lookup:
                    iso = mapped_iso
                    break
        flag = country_code_to_flag(iso)

        if flag and not clean_name.startswith(flag):
            return f"{flag} {clean_name}"
        return clean_name

    @staticmethod
    def _format_vless_tag(tag_name: str, badge: str | None) -> str:
        quoted_tag = urllib.parse.quote(tag_name)
        if badge and isinstance(badge, str) and badge.strip() and badge.strip().lower() != "none":
            clean_badge = badge.strip()[:30]
            b64_badge = base64.b64encode(clean_badge.encode("utf-8")).decode("ascii")
            return f"{quoted_tag}?serverDescription={b64_badge}"
        return quoted_tag

    @staticmethod
    def resolve_xhttp_client_params(
        cdn_type: str = "cdn_yandex",
        node_extra: dict[str, Any] | None = None,
        *,
        client_type: str = "incy",
    ) -> tuple[dict[str, Any], str, list[str]]:
        """Build XHTTP extra dict, TLS fingerprint, and ALPN list with per-node client overrides."""
        profile = (
            CANONICAL_XHTTP_TURBOFLARE_PROFILE
            if str(cdn_type or "").strip().lower() == "cdn_turboflare"
            else CANONICAL_XHTTP_PROFILE
        )
        xmux_cfg: dict[str, Any] = dict(profile["xmux"])
        extra_dict: dict[str, Any] = {
            "mode": profile["mode"],
            "uplinkHTTPMethod": profile["uplinkHTTPMethod"],
            "uplinkDataPlacement": profile["uplinkDataPlacement"],
            "uplinkDataKey": profile["uplinkDataKey"],
            "scMaxEachPostBytes": profile["scMaxEachPostBytes"],
            "scMaxConcurrentPosts": profile["scMaxConcurrentPosts"],
            "scMinPostsIntervalMs": profile["scMinPostsIntervalMs"],
            "xPaddingObfsMode": profile["xPaddingObfsMode"],
            "xPaddingKey": profile["xPaddingKey"],
            "xPaddingHeader": profile["xPaddingHeader"],
            "xPaddingMethod": profile["xPaddingMethod"],
            "xPaddingPlacement": profile["xPaddingPlacement"],
            "xPaddingBytes": profile.get("xPaddingBytes", "100-1000"),
            "xmux": xmux_cfg,
        }
        default_fp = str(profile.get("fp", WHITE_INTERNET_TLS_FINGERPRINT)).strip().lower()
        fp = resolve_client_fingerprint(default_fp, client_type=client_type, default=WHITE_INTERNET_TLS_FINGERPRINT)
        alpn_list = [
            str(proto).strip()
            for proto in (profile.get("alpn") or ("h2", "http/1.1"))
            if str(proto).strip()
        ] or ["h2", "http/1.1"]

        if isinstance(node_extra, dict) and node_extra.get("wi_fp"):
            fp = resolve_client_fingerprint(
                str(node_extra.get("wi_fp") or ""),
                client_type=client_type,
                default=fp,
            )

        return extra_dict, fp, alpn_list

    @staticmethod
    def generate_xhttp_links(
        subscription: WhiteInternetSubscription,
        cdn_domain: str,
        port: int = 443,
        path: str = DEFAULT_WHITE_INTERNET_PATH,
        relays: list[dict] | None = None,
        include_direct_hub: bool = True,
        direct_hub_tag: str | None = None,
        direct_hub_badge: str | None = None,
        default_relay_badge: str | None = None,
        relay_names: dict[str, str] | None = None,
        relay_badges: dict[str, str] | None = None,
        cdn_type: str = "cdn_yandex",
        direct_hub_path: str | None = None,
        client_uuid: str | None = None,
        node_extra: dict[str, Any] | None = None,
        client_type: str = "incy",
    ) -> list[str]:
        extra_dict, fp, alpn_list = WhiteInternetService.resolve_xhttp_client_params(
            cdn_type=cdn_type, node_extra=node_extra, client_type=client_type
        )
        extra_param = urllib.parse.quote(json.dumps(extra_dict, separators=(",", ":")))
        alpn_param = ",".join(alpn_list) or "h2,http/1.1"
        base = _normalize_base_path(path)
        eff_uuid = client_uuid or subscription.uuid

        links: list[str] = []

        if include_direct_hub:
            hub_tag_str = (
                direct_hub_tag.strip()
                if direct_hub_tag and isinstance(direct_hub_tag, str) and direct_hub_tag.strip()
                else texts.WL_VLESS_TAG
            )
            hub_tag_str = WhiteInternetService._ensure_country_flag(hub_tag_str, "ru")
            if direct_hub_badge and isinstance(direct_hub_badge, str) and direct_hub_badge.strip().lower() == "none":
                final_badge = None
            elif direct_hub_badge and isinstance(direct_hub_badge, str) and direct_hub_badge.strip():
                final_badge = direct_hub_badge.strip()
            else:
                final_badge = None
            hub_tag_formatted = WhiteInternetService._format_vless_tag(hub_tag_str, final_badge)
            standalone_path = direct_hub_path or (
                f"{base}/turboflare" if str(cdn_type or "").strip().lower() == "cdn_turboflare" else f"{base}/default"
            )
            hub_link = f"vless://{eff_uuid}@{cdn_domain}:{port}?encryption=none&security=tls&sni={cdn_domain}&alpn={alpn_param}&fp={fp}&type=xhttp&path={urllib.parse.quote(standalone_path, safe='')}&mode=packet-up&mux=false&extra={extra_param}#{hub_tag_formatted}"
            links.append(hub_link)

        if relays and isinstance(relays, list):
            for r in relays:
                if not isinstance(r, dict):
                    continue
                relay_code = r.get("code") or r.get("name") or "default"
                r_path = r.get("path") or f"{base}/{relay_code}"
                custom_name = relay_names.get(relay_code) if (relay_names and isinstance(relay_names, dict)) else None
                r_name = (
                    custom_name.strip()
                    if custom_name and isinstance(custom_name, str) and custom_name.strip()
                    else (r.get("name") or texts.WL_VLESS_TAG)
                )
                r_name = WhiteInternetService._ensure_country_flag(r_name, relay_code)

                if relay_badges and relay_code in relay_badges and isinstance(relay_badges[relay_code], str):
                    val = relay_badges[relay_code].strip()
                    r_badge = None if (not val or val.lower() == "none") else val
                elif r.get("badge") and str(r.get("badge")).strip():
                    val = str(r.get("badge")).strip()
                    r_badge = None if val.lower() == "none" else val
                elif r.get("server_description") and str(r.get("server_description")).strip():
                    val = str(r.get("server_description")).strip()
                    r_badge = None if val.lower() == "none" else val
                elif default_relay_badge and isinstance(default_relay_badge, str) and default_relay_badge.strip():
                    val = default_relay_badge.strip()
                    r_badge = None if val.lower() == "none" else val
                else:
                    r_badge = None

                r_tag = WhiteInternetService._format_vless_tag(r_name, r_badge)
                link = f"vless://{eff_uuid}@{cdn_domain}:{port}?encryption=none&security=tls&sni={cdn_domain}&alpn={alpn_param}&fp={fp}&type=xhttp&path={urllib.parse.quote(r_path, safe='')}&mode=packet-up&mux=false&extra={extra_param}#{r_tag}"
                links.append(link)

        return links
