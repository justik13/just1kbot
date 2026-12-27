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

from cachetools import TTLCache
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from bot import texts
from config.constants import (
    CANONICAL_XHTTP_FAST_PROFILE,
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
    ServerLifecycleStatus,
    WhiteInternetStatus,
)
from config.tariffs import calculate_wi_add_slot_quote, calculate_wi_tier_price
from database.models import Server, User, WhiteInternetSubscription
from database.repositories import servers_repo, white_internet_repo
from database.repositories.account_ledger_repo import lock_checkout_user
from services.xray_node_client import (
    SyncResult,
    XrayNodeClient,
    _sanitize_url,
    has_batch_timeout_failure,
    is_node_wide_batch_failure,
)
from utils.admin import is_admin
from utils.datetime_helpers import now_utc

logger = logging.getLogger(__name__)

_BACKGROUND_TASKS: set[asyncio.Task] = set()
_FEED_RESYNC_COOLDOWN: TTLCache[int, bool] = TTLCache(maxsize=2048, ttl=90.0)


async def cancel_wi_background_tasks() -> None:
    """Cancel and drain in-flight White Internet background sync/deprovision tasks."""
    tasks = list(_BACKGROUND_TASKS)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def expected_wi_inbound_tags(xhttp_locations: list | None) -> set[str]:
    """Derive expected Xray inbound tags from a ru_hub's xhttp_locations metadata."""
    tags: set[str] = set()
    for loc in xhttp_locations or []:
        if isinstance(loc, dict) and loc.get("inbound_tag"):
            tags.add(str(loc["inbound_tag"]))
        elif isinstance(loc, dict):
            code = loc.get("location_code") or loc.get("code")
            if code:
                tags.add(f"just1k-wl-inbound-{code}")
        elif isinstance(loc, str) and loc.strip():
            tags.add(f"just1k-wl-inbound-{loc.strip()}")
    return tags


MAX_BOOTSTRAP_FENCED_HEAL = 20


def _wi_inbounds_match(tags: set[str], exp_inbounds: set[str]) -> bool:
    if exp_inbounds:
        return exp_inbounds.issubset(tags)
    return any(t.startswith("just1k-wl-") or t == "just1k-wl-default" for t in tags)


def is_wi_subscription_effectively_active(
    sub: WhiteInternetSubscription,
    user: User | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True if a WI subscription should currently have active UUIDs on ru_hub nodes."""
    ref_now = now or now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    if user is None or getattr(user, "is_deleted", False) or getattr(user, "financial_hold", False):
        return False
    if sub.status != WhiteInternetStatus.ACTIVE:
        return False
    exp = sub.expires_at
    if exp is not None and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    autorenew_downgrade_grace = bool(
        sub.auto_renew_enabled
        and sub.pending_device_limit is not None
        and exp is not None
        and ref_now < (exp + timedelta(hours=2))
    )
    return exp is None or exp > ref_now or autorenew_downgrade_grace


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

    _ACTIVE_SERVER_SYNCS: set[int] = set()

    @staticmethod
    async def get_hub_nodes(session: AsyncSession) -> list[Server]:
        return await servers_repo.get_wi_capable_ru_hubs(session)

    @staticmethod
    async def get_configured_hub_nodes(session: AsyncSession) -> list[Server]:
        return await servers_repo.get_configured_wi_ru_hubs(session)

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
        if bump_version:
            wi_sub.desired_version = (wi_sub.desired_version or 1) + 1
        await session.flush()

        await cls.dispatch_revoke_uuids(session, wi_sub, clean_uuids, context=context)

        user = await session.get(User, wi_sub.user_id) if getattr(wi_sub, "user_id", None) else None
        if user is not None:
            eff_active = is_wi_subscription_effectively_active(wi_sub, user, now=now)
        else:
            eff_active = wi_sub.status == WhiteInternetStatus.ACTIVE and (
                wi_sub.expires_at is None or wi_sub.expires_at > now
            )

        if sync_remaining and eff_active:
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

        final_devices = device_limit
        traffic_bytes = 0

        if op == "add_device_slot":
            if wi_sub is None:
                raise ValueError(texts.WL_NO_SUB)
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
                wi_sub.status == WhiteInternetStatus.ACTIVE
                and wi_sub.expires_at
                and wi_sub.expires_at > ref_now
            ):
                raise ValueError(texts.WL_ALREADY_ACTIVE)
            op = "renew"

        if op == "renew":
            if wi_sub is None:
                op = "purchase"
            else:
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
        if sub.status != WhiteInternetStatus.ACTIVE:
            return
        if not force and (sub.last_synced_version or 0) >= (sub.desired_version or 1):
            return
        if reason == "feed_resync" and sub.id in _FEED_RESYNC_COOLDOWN:
            return
        hubs = hub_nodes if hub_nodes is not None else await cls.get_configured_hub_nodes(session)
        target_hubs = [
            (
                h.id,
                h.api_url,
                h.api_key,
                h.xray_instance_epoch,
                (h.extra_data or {}).get("xhttp_locations", []),
            )
            for h in hubs
            if h.api_url and h.api_key
        ]
        if not target_hubs:
            return
        from database.connection import queue_post_commit_task, session_scope

        sub_id_snap = sub.id

        async def _post_commit_sync() -> None:
            async with session_scope() as read_sess:
                bg_sub = await white_internet_repo.get_subscription_by_id(read_sess, sub_id_snap)
                if bg_sub is None or bg_sub.status != WhiteInternetStatus.ACTIVE:
                    return
                if not force and (bg_sub.last_synced_version or 0) >= (bg_sub.desired_version or 1):
                    return
                sync_inputs = await cls._collect_inline_sync_inputs(read_sess, bg_sub)
                if sync_inputs is None:
                    return
                target_version, desired_active, all_uuids, displaced_dev_uuids = sync_inputs

            if reason == "feed_resync":
                if sub_id_snap in _FEED_RESYNC_COOLDOWN:
                    return
                _FEED_RESYNC_COOLDOWN[sub_id_snap] = True
            idem_key = None if force else f"{reason}:{sub_id_snap}:{target_version}"

            all_ok, err_summary, bump_ver = await cls._sync_hubs_http(
                target_hubs,
                all_uuids,
                displaced_dev_uuids,
                target_version,
                is_active=desired_active,
                idempotency_key=idem_key,
            )

            async with session_scope() as write_sess:
                locked_sub = await white_internet_repo.get_subscription_with_lock(
                    write_sess, sub_id_snap
                )
                if locked_sub is None:
                    return
                cur_desired = int(locked_sub.desired_version or 1)
                if bump_ver is not None and (
                    bump_ver > cur_desired
                    or (bump_ver == cur_desired and cur_desired == target_version)
                ):
                    locked_sub.desired_version = bump_ver + 1
                    locked_sub.last_sync_error = err_summary or (
                        "already_newer_mismatch"
                        if cur_desired == target_version
                        else "already_newer_superseded"
                    )
                elif (
                    all_ok
                    and cur_desired == target_version
                    and locked_sub.status == WhiteInternetStatus.ACTIVE
                ):
                    locked_sub.last_synced_version = target_version
                    locked_sub.last_sync_error = None
                    locked_sub.last_synced_at = now_utc()
                elif err_summary and cur_desired == target_version:
                    locked_sub.last_sync_error = err_summary
                await write_sess.flush()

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
            if existing.status == WhiteInternetStatus.DISABLED:
                # Re-activate disabled subscription in-place to preserve legacy /sub/wl/{token}
                pass
            elif (
                existing.status in (WhiteInternetStatus.ACTIVE, WhiteInternetStatus.EXHAUSTED)
                and existing.expires_at
                and existing.expires_at > now
            ):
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
            sub.status = WhiteInternetStatus.ACTIVE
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
            session, sub, reason="purchase", hub_nodes=None, force=True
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
        await cls.queue_inline_sync(session, renewed, reason="renew", hub_nodes=None)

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
        if sub.status == WhiteInternetStatus.DISABLED:
            return False, texts.WL_SUB_DISABLED, None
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
            hub_nodes=None,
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
        if sub.status == WhiteInternetStatus.DISABLED:
            return False, texts.WL_SUB_DISABLED, None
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
        await cls.queue_inline_sync(session, sub, reason="topup", hub_nodes=None)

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
        *,
        include_inactive: bool = False,
    ) -> tuple[int, bool, list[str], list[str]] | None:
        """Validate subscription state and gather active/displaced UUIDs for node sync."""
        user = await session.get(User, sub.user_id) if getattr(sub, "user_id", None) else None
        desired_active = is_wi_subscription_effectively_active(sub, user)
        if not desired_active and not include_inactive:
            return None

        from database.models import UserDevice
        from database.repositories import user_devices_repo

        if desired_active:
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
        else:
            dev_rows = (
                await session.scalars(
                    select(UserDevice.device_uuid).where(
                        UserDevice.user_id == sub.user_id,
                        UserDevice.device_uuid.is_not(None),
                    )
                )
            ).all()
            all_uuids = list(dict.fromkeys([sub.uuid, *[str(u) for u in dev_rows if u]]))
            displaced_dev_uuids = []

        target_version = sub.desired_version or 1
        return target_version, desired_active, all_uuids, displaced_dev_uuids

    @classmethod
    async def _sync_hubs_http(
        cls,
        target_hubs: list[tuple[int, str, str, str | None, list]],
        all_uuids: list[str],
        displaced_dev_uuids: list[str],
        target_version: int,
        *,
        is_active: bool = True,
        idempotency_key: str | None,
    ) -> tuple[bool, str | None, int | None]:
        """Execute concurrent HTTP client sync across target WI ru_hub nodes outside DB transactions."""
        all_ok = True
        errors: list[str] = []
        bump_min_ver: int | None = None
        expected_state = "active" if is_active else "disabled"

        async def _sync_one_hub(
            xray_client: XrayNodeClient,
            srv_id: int,
            api_url: str,
            api_key: str,
            node_epoch: str | None,
            xhttp_locs: list,
        ) -> tuple[int, bool, str | None, int | None]:
            hub_ok = True
            hub_err: str | None = None
            hub_bump: int | None = None
            exp_inbounds = expected_wi_inbound_tags(xhttp_locs)

            from services.xray_node_client import refresh_hub_epoch_if_fenced

            hub_fenced = False
            for c_uuid in all_uuids:
                if not c_uuid:
                    continue
                try:
                    req_idem_key = (
                        f"{idempotency_key}:{srv_id}:{node_epoch or 'none'}:{c_uuid}"
                        if idempotency_key
                        else None
                    )
                    resp = await xray_client.sync_client(
                        api_url,
                        api_key,
                        client_uuid=c_uuid,
                        is_active=is_active,
                        version=target_version,
                        expected_node_epoch=node_epoch,
                        idempotency_key=req_idem_key,
                        service="white_internet",
                    )
                    sync_res = resp.result if hasattr(resp, "result") else resp[0]
                    err_msg = resp.error if hasattr(resp, "error") else resp[1]
                    if sync_res == SyncResult.ALREADY_NEWER:
                        inv_ok, inv_data, _ = await xray_client.get_inventory(
                            api_url, api_key, client_ids=[c_uuid], service="white_internet"
                        )
                        inventory_map = (inv_data or {}).get("inventory") if inv_ok else None
                        client_inv = None
                        if isinstance(inventory_map, dict):
                            client_inv = inventory_map.get(c_uuid) or inventory_map.get(c_uuid.lower())
                        if is_active:
                            obs = client_inv.get("observed_state") if isinstance(client_inv, dict) else None
                            inb_map = (client_inv.get("inbounds") or {}) if isinstance(client_inv, dict) else {}
                            present_tags = {
                                tag for tag, present in inb_map.items() if present
                            } if isinstance(inb_map, dict) else set()
                            inbounds_ok = _wi_inbounds_match(present_tags, exp_inbounds)
                            all_matched = (
                                client_inv.get("all_inbounds_matched", True) is not False
                                if isinstance(client_inv, dict)
                                else False
                            )
                            matched = obs == expected_state and inbounds_ok and all_matched
                        else:
                            matched = inv_ok and (
                                client_inv is None
                                or (
                                    isinstance(client_inv, dict)
                                    and client_inv.get("observed_state") == "disabled"
                                )
                            )
                        if not matched:
                            hub_ok = False
                            hub_err = err_msg or (
                                "already_newer_mismatch"
                                if inv_ok
                                else "already_newer_inventory_unavailable"
                            )
                            resp_ver = (getattr(resp, "raw_data", None) or {}).get("version")
                            inv_ver = (
                                (client_inv or {}).get("version")
                                if (inv_ok and isinstance(client_inv, dict))
                                else None
                            )
                            has_resp_ver = isinstance(resp_ver, int) and not isinstance(resp_ver, bool)
                            has_inv_ver = isinstance(inv_ver, int) and not isinstance(inv_ver, bool)
                            if inv_ok or has_resp_ver:
                                raw_ver = resp_ver if has_resp_ver else (inv_ver if has_inv_ver else 0)
                                cand = max(target_version, int(raw_ver))
                                hub_bump = cand if hub_bump is None else max(hub_bump, cand)
                    elif sync_res == SyncResult.FENCED:
                        hub_ok = False
                        hub_err = err_msg or "sync_fenced"
                        hub_fenced = True
                        await refresh_hub_epoch_if_fenced(
                            xray_client, srv_id, api_url, api_key, node_epoch
                        )
                        break
                    elif sync_res == SyncResult.APPLIED:
                        verified_epoch = getattr(resp, "verified_epoch", None)
                        if node_epoch and verified_epoch and verified_epoch != node_epoch:
                            hub_ok = False
                            hub_err = "verified_epoch_mismatch"
                        elif hasattr(resp, "all_inbounds_verified"):
                            v_inbounds = {
                                str(t) for t in (getattr(resp, "verified_inbounds", None) or [])
                            }
                            if not bool(resp.all_inbounds_verified) or not _wi_inbounds_match(
                                v_inbounds, exp_inbounds
                            ):
                                hub_ok = False
                                hub_err = "verified_inbounds_incomplete"
                    else:
                        hub_ok = False
                        hub_err = err_msg or f"sync_{sync_res}"
                except Exception as exc:
                    logger.warning("WI sync failed for %s on hub %s: %s", c_uuid, srv_id, exc)
                    hub_ok = False
                    hub_err = str(exc)

            if is_active and not hub_fenced:
                for disp_uuid in displaced_dev_uuids:
                    if disp_uuid and disp_uuid not in all_uuids:
                        try:
                            disp_resp = await xray_client.sync_client(
                                api_url,
                                api_key,
                                client_uuid=disp_uuid,
                                is_active=False,
                                version=target_version,
                                expected_node_epoch=node_epoch,
                                service="white_internet",
                            )
                            disp_res = disp_resp.result if hasattr(disp_resp, "result") else disp_resp[0]
                            disp_err = disp_resp.error if hasattr(disp_resp, "error") else disp_resp[1]
                            if disp_res == SyncResult.ALREADY_NEWER:
                                inv_ok, inv_data, _ = await xray_client.get_inventory(
                                    api_url, api_key, client_ids=[disp_uuid], service="white_internet"
                                )
                                inv_map = (inv_data or {}).get("inventory") if inv_ok else None
                                disp_inv = (
                                    inv_map.get(disp_uuid) or inv_map.get(disp_uuid.lower())
                                    if isinstance(inv_map, dict)
                                    else None
                                )
                                disp_disabled = inv_ok and (
                                    disp_inv is None
                                    or (
                                        isinstance(disp_inv, dict)
                                        and disp_inv.get("observed_state") == "disabled"
                                    )
                                )
                                if not disp_disabled:
                                    hub_ok = False
                                    hub_err = disp_err or "displaced_already_newer_mismatch"
                                    resp_ver = (getattr(disp_resp, "raw_data", None) or {}).get("version")
                                    inv_ver = (
                                        (disp_inv or {}).get("version")
                                        if (inv_ok and isinstance(disp_inv, dict))
                                        else None
                                    )
                                    has_resp_ver = isinstance(resp_ver, int) and not isinstance(resp_ver, bool)
                                    has_inv_ver = isinstance(inv_ver, int) and not isinstance(inv_ver, bool)
                                    if inv_ok or has_resp_ver:
                                        raw_ver = resp_ver if has_resp_ver else (inv_ver if has_inv_ver else 0)
                                        cand = max(target_version, int(raw_ver))
                                        hub_bump = cand if hub_bump is None else max(hub_bump, cand)
                            elif disp_res == SyncResult.FENCED:
                                hub_ok = False
                                hub_err = disp_err or "displaced_sync_fenced"
                                await refresh_hub_epoch_if_fenced(
                                    xray_client, srv_id, api_url, api_key, node_epoch
                                )
                                break
                            elif disp_res == SyncResult.APPLIED:
                                disp_verified_epoch = getattr(disp_resp, "verified_epoch", None)
                                if node_epoch and disp_verified_epoch and disp_verified_epoch != node_epoch:
                                    hub_ok = False
                                    hub_err = "displaced_verified_epoch_mismatch"
                                elif hasattr(disp_resp, "all_inbounds_verified"):
                                    disp_inbounds = {
                                        str(t) for t in (getattr(disp_resp, "verified_inbounds", None) or [])
                                    }
                                    if not bool(disp_resp.all_inbounds_verified) or not _wi_inbounds_match(
                                        disp_inbounds, exp_inbounds
                                    ):
                                        hub_ok = False
                                        hub_err = "displaced_verified_inbounds_incomplete"
                            else:
                                hub_ok = False
                                hub_err = disp_err or f"displaced_sync_{disp_res}"
                        except Exception as exc:
                            logger.warning("WI deprovision failed for displaced %s on hub %s: %s", disp_uuid, srv_id, exc)
                            hub_ok = False
                            hub_err = str(exc)

            return srv_id, hub_ok, hub_err, hub_bump

        try:
            async with XrayNodeClient(timeout=6.0) as xray_client:
                hub_results = await asyncio.gather(
                    *(
                        _sync_one_hub(xray_client, srv_id, api_url, api_key, node_epoch, xhttp_locs)
                        for srv_id, api_url, api_key, node_epoch, xhttp_locs in target_hubs
                    ),
                    return_exceptions=False,
                )
            for srv_id, hub_ok, hub_err, hub_bump in hub_results:
                if not hub_ok:
                    all_ok = False
                    if hub_err:
                        errors.append(f"hub {srv_id}: {hub_err}")
                if hub_bump is not None:
                    bump_min_ver = hub_bump if bump_min_ver is None else max(bump_min_ver, hub_bump)
        except Exception as exc:
            logger.warning("Multi-hub WI sync error: %s", exc)
            all_ok = False
            errors.append(str(exc))

        err_summary = "; ".join(errors)[:500] if errors else None
        return all_ok, err_summary, bump_min_ver

    @classmethod
    async def sync_subscription_to_nodes(
        cls,
        sub_id: int,
        *,
        bypass_idempotency: bool = False,
    ) -> bool:
        """Converge one White Internet subscription across all target WI ru_hub nodes."""
        from database.connection import session_scope

        async with session_scope() as read_sess:
            sub = await white_internet_repo.get_subscription_by_id(read_sess, sub_id)
            if sub is None:
                return False
            sync_inputs = await cls._collect_inline_sync_inputs(
                read_sess, sub, include_inactive=True
            )
            if sync_inputs is None:
                return False
            target_version, desired_active, all_uuids, displaced_dev_uuids = sync_inputs
            hubs = (
                await cls.get_configured_hub_nodes(read_sess)
                if desired_active
                else await servers_repo.get_wi_revocation_ru_hubs(read_sess)
            )
            target_hubs = [
                (
                    h.id,
                    h.api_url,
                    h.api_key,
                    h.xray_instance_epoch,
                    (h.extra_data or {}).get("xhttp_locations", []),
                )
                for h in hubs
                if h.api_url and h.api_key
            ]

        if not target_hubs:
            return False

        idem_key = (
            None
            if bypass_idempotency
            else f"reconcile:{sub_id}:{target_version}:{int(desired_active)}"
        )
        all_ok, err_summary, bump_ver = await cls._sync_hubs_http(
            target_hubs,
            all_uuids,
            displaced_dev_uuids,
            target_version,
            is_active=desired_active,
            idempotency_key=idem_key,
        )

        retry_version: int | None = None
        async with session_scope() as write_sess:
            locked_sub = await white_internet_repo.get_subscription_with_lock(write_sess, sub_id)
            if locked_sub is None:
                return False
            cur_desired = int(locked_sub.desired_version or 1)
            if bump_ver is not None and (
                bump_ver > cur_desired
                or (bump_ver == cur_desired and cur_desired == target_version)
            ):
                if cur_desired == target_version:
                    if desired_active:
                        user_obj = (
                            await write_sess.get(User, locked_sub.user_id)
                            if getattr(locked_sub, "user_id", None)
                            else None
                        )
                        if not is_wi_subscription_effectively_active(
                            locked_sub, user_obj, now=now_utc()
                        ):
                            locked_sub.desired_version = bump_ver + 1
                            locked_sub.last_sync_error = err_summary or "state_changed_before_retry"
                            await write_sess.flush()
                            return False
                    retry_version = bump_ver + 1
                    locked_sub.desired_version = retry_version
                    locked_sub.last_sync_error = err_summary or "already_newer_mismatch"
                    await write_sess.flush()
                else:
                    # Snapshot is stale because desired_version moved concurrently, and node
                    # is strictly ahead of cur_desired; bump past bump_ver for next reconcile.
                    locked_sub.desired_version = bump_ver + 1
                    locked_sub.last_sync_error = err_summary or "already_newer_superseded"
                    await write_sess.flush()
                    return False
            elif all_ok and cur_desired == target_version:
                locked_sub.last_synced_version = target_version
                locked_sub.last_sync_error = None
                locked_sub.last_synced_at = now_utc()
                await write_sess.flush()
                return True
            else:
                if cur_desired == target_version:
                    locked_sub.last_sync_error = err_summary or "sync_incomplete"
                    await write_sess.flush()
                return False

        if retry_version is None:
            return False

        async with session_scope() as ep_sess:
            ep_rows = (
                await ep_sess.execute(
                    select(Server.id, Server.xray_instance_epoch).where(
                        Server.id.in_([h[0] for h in target_hubs])
                    )
                )
            ).all()
            fresh_epochs = {int(row[0]): row[1] for row in ep_rows}
        retry_hubs = [
            (h[0], h[1], h[2], fresh_epochs.get(h[0], h[3]), h[4])
            for h in target_hubs
        ]

        retry_ok, retry_err, retry_bump = await cls._sync_hubs_http(
            retry_hubs,
            all_uuids,
            displaced_dev_uuids,
            retry_version,
            is_active=desired_active,
            idempotency_key=None,
        )
        async with session_scope() as retry_sess:
            locked_sub = await white_internet_repo.get_subscription_with_lock(retry_sess, sub_id)
            if locked_sub is None:
                return False
            cur_desired = int(locked_sub.desired_version or 1)
            if retry_bump is not None and (
                retry_bump > cur_desired
                or (retry_bump == cur_desired and cur_desired == retry_version)
            ):
                locked_sub.desired_version = retry_bump + 1
                locked_sub.last_sync_error = retry_err or (
                    "already_newer_mismatch"
                    if cur_desired == retry_version
                    else "already_newer_superseded"
                )
                await retry_sess.flush()
                return False
            if retry_ok and cur_desired == retry_version:
                locked_sub.last_synced_version = retry_version
                locked_sub.last_sync_error = None
                locked_sub.last_synced_at = now_utc()
                await retry_sess.flush()
                return True
            if cur_desired == retry_version:
                locked_sub.last_sync_error = retry_err or "sync_incomplete"
                await retry_sess.flush()
            return False

    @classmethod
    async def sync_all_active_to_server(cls, server_id: int) -> int:
        """Provision all active White Internet subscriptions onto a newly booted/updated ru_hub."""
        from database.connection import session_scope
        from database.repositories import user_devices_repo
        from database.repositories.servers_repo import is_wi_sync_target_server

        srv_id = int(server_id)
        if srv_id in cls._ACTIVE_SERVER_SYNCS:
            logger.info("WI server %s is already being synchronized; skipping duplicate", srv_id)
            return 0
        cls._ACTIVE_SERVER_SYNCS.add(srv_id)

        synced_count = 0
        total_eligible = 0
        has_failures = False
        try:
            async with session_scope() as session:
                server = await session.get(Server, srv_id)
                if (
                    not server
                    or not server.is_active
                    or server.lifecycle_status != ServerLifecycleStatus.ACTIVE
                    or not is_wi_sync_target_server(server)
                    or not server.api_url
                    or not server.api_key
                ):
                    return 0
                api_url = server.api_url
                api_key = server.api_key

            try:
                async with XrayNodeClient(timeout=4.0, max_retries=1) as client:
                    is_healthy, node_epoch, _health_data = await client.check_health(api_url, api_key)
                    if not is_healthy:
                        logger.warning("WI server %s is unhealthy during bootstrap pre-flight; deferring", srv_id)
                        return 0
            except Exception as exc:
                logger.warning("WI server %s unreachable during bootstrap pre-flight (%s); deferring", srv_id, exc)
                return 0

            async with session_scope() as session:
                rows = (
                    await session.execute(
                        select(WhiteInternetSubscription, User)
                        .join(User, User.id == WhiteInternetSubscription.user_id)
                        .where(
                            WhiteInternetSubscription.status == WhiteInternetStatus.ACTIVE,
                            User.is_deleted.is_(False),
                            User.financial_hold.is_(False),
                        )
                    )
                ).all()
                now = now_utc()
                eligible_subs: list[WhiteInternetSubscription] = [
                    sub
                    for sub, user in rows
                    if is_wi_subscription_effectively_active(sub, user, now=now)
                ]
                wi_limit_by_user = {
                    int(sub.user_id): _effective_device_limit(sub)
                    for sub in eligible_subs
                    if getattr(sub, "user_id", None) is not None
                }
                assigned_by_user, _ = await user_devices_repo.partition_bi_device_uuids_by_users(
                    session, wi_limit_by_user
                )

            sub_tasks: list[tuple[str, int, int]] = []
            sub_expected_uuids: dict[int, set[str]] = {}
            for sub in eligible_subs:
                total_eligible += 1
                sub_ver = int(sub.desired_version or 1)
                dev_uuids = assigned_by_user.get(int(sub.user_id), []) if sub.user_id else []
                all_uuids = list(dict.fromkeys([sub.uuid, *dev_uuids]))
                expected_set: set[str] = set()
                for target_uuid in all_uuids:
                    if target_uuid:
                        sub_tasks.append((target_uuid, sub_ver, sub.id))
                        expected_set.add(target_uuid.lower())
                sub_expected_uuids[sub.id] = expected_set

            succeeded_by_sub: dict[int, set[str]] = {}
            fenced_sub_ids: set[int] = set()
            if sub_tasks:
                from services.xray_node_client import get_xray_node_client

                batch_payload = [
                    {
                        "uuid": target_uuid,
                        "is_active": True,
                        "version": s_ver,
                        "service": "white_internet",
                        **({"expected_node_epoch": node_epoch} if node_epoch else {}),
                    }
                    for target_uuid, s_ver, _s_id in sub_tasks
                ]
                from services.xray_node_client import (
                    EPOCH_FENCING_ERROR_PREFIXES,
                    refresh_hub_epoch_if_fenced,
                )

                batch_supported = True
                batch_succeeded: set[str] = set()
                batch_failed: dict[str, Any] = {}
                node_wide_failure = False
                fenced_hit = False
                async with get_xray_node_client(timeout=60.0, max_retries=0) as node_client:
                    for chunk_start in range(0, len(batch_payload), 200):
                        chunk = batch_payload[chunk_start : chunk_start + 200]
                        c_supported, c_succeeded, c_failed = await node_client.batch_sync_clients(
                            api_url, api_key, chunk
                        )
                        if not c_supported:
                            if chunk_start == 0:
                                batch_supported = False
                            else:
                                node_wide_failure = True
                            break
                        batch_succeeded.update(c_succeeded)
                        batch_failed.update(c_failed)
                        if any(
                            str(err).startswith(EPOCH_FENCING_ERROR_PREFIXES)
                            for err in c_failed.values()
                        ):
                            fenced_hit = True
                            node_wide_failure = True
                            break
                        if has_batch_timeout_failure(c_failed) or (
                            not c_succeeded and is_node_wide_batch_failure(c_failed)
                        ):
                            node_wide_failure = True
                            break
                    if fenced_hit and node_epoch:
                        await refresh_hub_epoch_if_fenced(
                            node_client, srv_id, api_url, api_key, node_epoch
                        )

                if batch_supported and not node_wide_failure:
                    for target_uuid, _s_ver, s_id in sub_tasks:
                        norm_uuid = target_uuid.lower()
                        if norm_uuid in batch_succeeded and norm_uuid not in batch_failed:
                            succeeded_by_sub.setdefault(s_id, set()).add(norm_uuid)
                        else:
                            err_msg = str(batch_failed.get(norm_uuid, ""))
                            if err_msg.startswith("already_newer"):
                                fenced_sub_ids.add(s_id)
                            else:
                                has_failures = True
                elif node_wide_failure:
                    has_failures = True
                    for target_uuid, _s_ver, s_id in sub_tasks:
                        norm_uuid = target_uuid.lower()
                        if norm_uuid in batch_succeeded and norm_uuid not in batch_failed:
                            succeeded_by_sub.setdefault(s_id, set()).add(norm_uuid)
                else:
                    async with get_xray_node_client(timeout=30.0) as node_client:
                        sem = asyncio.Semaphore(20)

                        async def _sync_one(target_uuid: str, s_ver: int, s_id: int) -> tuple[int, str, bool, bool]:
                            async with sem:
                                try:
                                    resp = await node_client.sync_client(
                                        api_url,
                                        api_key,
                                        client_uuid=target_uuid,
                                        is_active=True,
                                        version=s_ver,
                                        expected_node_epoch=node_epoch,
                                        service="white_internet",
                                    )
                                    res = resp.result if hasattr(resp, "result") else resp[0]
                                    if res == SyncResult.APPLIED:
                                        return s_id, target_uuid.lower(), True, False
                                    if res == SyncResult.ALREADY_NEWER:
                                        return s_id, target_uuid.lower(), False, True
                                    return s_id, target_uuid.lower(), False, False
                                except Exception:
                                    return s_id, target_uuid.lower(), False, False

                        results = await asyncio.gather(*(_sync_one(*t) for t in sub_tasks))
                        for s_id, norm_u, ok, is_an in results:
                            if ok:
                                succeeded_by_sub.setdefault(s_id, set()).add(norm_u)
                            elif is_an:
                                fenced_sub_ids.add(s_id)
                            else:
                                has_failures = True

                if fenced_sub_ids:
                    fenced_items = sorted(fenced_sub_ids)
                    if len(fenced_items) > MAX_BOOTSTRAP_FENCED_HEAL:
                        has_failures = True
                        fenced_batch = fenced_items[:MAX_BOOTSTRAP_FENCED_HEAL]
                    else:
                        fenced_batch = fenced_items
                    heal_sem = asyncio.Semaphore(5)

                    async def _heal_sub(f_sub_id: int) -> tuple[int, bool]:
                        async with heal_sem:
                            try:
                                return f_sub_id, await cls.sync_subscription_to_nodes(f_sub_id)
                            except Exception as heal_exc:
                                logger.warning(
                                    "WI bootstrap heal failed for sub_id=%s on server %s: %s",
                                    f_sub_id,
                                    srv_id,
                                    heal_exc,
                                )
                                return f_sub_id, False

                    heal_results = await asyncio.gather(*(_heal_sub(sid) for sid in fenced_batch))
                    for f_sub_id, healed_ok in heal_results:
                        if healed_ok:
                            succeeded_by_sub[f_sub_id] = set(sub_expected_uuids.get(f_sub_id, set()))
                        else:
                            has_failures = True

            for sub_id, exp_uuids in sub_expected_uuids.items():
                if succeeded_by_sub.get(sub_id, set()) == exp_uuids:
                    synced_count += 1

            if not has_failures and synced_count == total_eligible:
                async with session_scope() as session:
                    server = await session.get(Server, srv_id, with_for_update=True)
                    if server and node_epoch:
                        if server.xray_instance_epoch and server.xray_instance_epoch != node_epoch:
                            logger.warning(
                                "WI bootstrap epoch drifted mid-sync for server %s (synced=%s current=%s); skipping wi_synced_epoch stamp",
                                srv_id,
                                node_epoch,
                                server.xray_instance_epoch,
                            )
                        else:
                            extra = dict(server.extra_data or {})
                            extra["wi_synced_epoch"] = node_epoch
                            server.extra_data = extra
                            flag_modified(server, "extra_data")
                            await session.flush()
            else:
                logger.warning(
                    "WI bootstrap partial for server %s: synced %d/%d (failures=%s)",
                    srv_id,
                    synced_count,
                    total_eligible,
                    has_failures,
                )
        except Exception as exc:
            logger.error("Error in WI sync_all_active_to_server for server %s: %s", srv_id, exc)
        finally:
            cls._ACTIVE_SERVER_SYNCS.discard(srv_id)

        return synced_count

    @classmethod
    def sync_all_active_to_server_background(cls, server_id: int) -> asyncio.Task:
        """Spawn background WI server provisioning with GC task protection."""
        task = asyncio.create_task(cls.sync_all_active_to_server(server_id))
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        return task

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

        await cls.queue_inline_sync(
            session,
            sub,
            reason=f"admin_extend:{days}",
            hub_nodes=None,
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
            locked_wi.desired_version = (locked_wi.desired_version or 1) + 1
            await white_internet_repo.clear_active_pending_revocations(session, locked_wi)
            await session.flush()
            return locked_wi, True

        if total_quota > 0 and used_quota >= total_quota:
            locked_wi.status = WhiteInternetStatus.EXHAUSTED
            locked_wi.status_reason = "quota_exhausted"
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
            transitioned_to_exhausted = True
        elif (
            wi_sub.status == WhiteInternetStatus.EXHAUSTED
            and total_quota > used_quota
            and (wi_sub.expires_at is None or wi_sub.expires_at > now)
        ):
            wi_sub.status = WhiteInternetStatus.ACTIVE
            wi_sub.status_reason = None
            await white_internet_repo.clear_active_pending_revocations(session, wi_sub)
        elif wi_sub.status == WhiteInternetStatus.ACTIVE:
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
        profile_override: str | None = None,
    ) -> tuple[dict[str, Any], str, list[str]]:
        """Build XHTTP extra dict, TLS fingerprint, and ALPN list with per-node client overrides."""
        clean_cdn = str(cdn_type or "").strip().lower()
        clean_profile = str(profile_override or "").strip().lower()
        if clean_cdn == "cdn_turboflare":
            profile = CANONICAL_XHTTP_TURBOFLARE_PROFILE
        elif clean_profile == "fast":
            profile = CANONICAL_XHTTP_FAST_PROFILE
        else:
            profile = CANONICAL_XHTTP_PROFILE
        xmux_cfg: dict[str, Any] = dict(profile["xmux"])
        extra_dict: dict[str, Any] = {
            "mode": profile["mode"],
            "uplinkHTTPMethod": profile["uplinkHTTPMethod"],
            "uplinkDataPlacement": profile["uplinkDataPlacement"],
            "uplinkDataKey": profile["uplinkDataKey"],
            "scMaxEachPostBytes": profile["scMaxEachPostBytes"],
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

    @staticmethod
    def generate_bi_preset_link(
        subscription: WhiteInternetSubscription,
        *,
        cdn_domain: str,
        path: str = DEFAULT_WHITE_INTERNET_PATH,
        default_path: str | None = None,
        title: str,
        badge: str | None = None,
        address_override: str = "",
        profile: str = "prod",
        port: int = 443,
        client_uuid: str | None = None,
        node_extra: dict[str, Any] | None = None,
        client_type: str = "incy",
    ) -> str:
        """Build a server-side auto BI VLESS XHTTP URI targeting `/default` with optional edge IP & profile."""
        extra_dict, fp, alpn_list = WhiteInternetService.resolve_xhttp_client_params(
            cdn_type="cdn_yandex",
            node_extra=node_extra,
            client_type=client_type,
            profile_override=profile,
        )
        extra_param = urllib.parse.quote(json.dumps(extra_dict, separators=(",", ":")))
        alpn_param = ",".join(alpn_list) or "h2,http/1.1"
        base = _normalize_base_path(path)
        clean_default_path = str(default_path or "").strip()
        if clean_default_path:
            standalone_path = (
                clean_default_path
                if clean_default_path.startswith("/")
                else f"/{clean_default_path}"
            )
        else:
            standalone_path = f"{base}/default"
        eff_uuid = client_uuid or subscription.uuid

        from services.subscription_ui_config import is_valid_bi_preset_address

        raw_override = str(address_override or "").strip()
        clean_override = raw_override if is_valid_bi_preset_address(raw_override) else ""
        target_addr = clean_override or cdn_domain
        host_param = (
            f"&host={urllib.parse.quote(cdn_domain, safe='')}"
            if clean_override and clean_override.lower() != cdn_domain.lower()
            else ""
        )
        eff_badge = str(badge).strip()[:30] if badge and str(badge).strip() else None
        tag_formatted = WhiteInternetService._format_vless_tag(title.strip(), eff_badge)
        return (
            f"vless://{eff_uuid}@{target_addr}:{port}"
            f"?encryption=none&security=tls&sni={cdn_domain}{host_param}"
            f"&alpn={alpn_param}&fp={fp}&type=xhttp"
            f"&path={urllib.parse.quote(standalone_path, safe='')}"
            f"&mode=packet-up&mux=false&extra={extra_param}#{tag_formatted}"
        )
