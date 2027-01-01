import asyncio
import logging
import os
import time
from datetime import timedelta
from typing import Any

from cachetools import TTLCache
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from config.constants import (
    VPN_ACCESS_GRACE_HOURS,
)
from database.connection import session_scope
from database.models import (
    DeviceRegistrationEvent,
    Order,
    User,
    VlessSubscription,
    WebhookInbox,
)
from database.repositories.audit_repo import clear_audit_logs
from services.subscription import SubscriptionService
from utils.datetime_helpers import now_utc

logger = logging.getLogger(__name__)

CLEANUP_START_DELAY = 120.0
CLEANUP_LOOP_INTERVAL = 3600.0
VLESS_RECONCILE_INTERVAL = 120.0
VLESS_INVENTORY_DRIFT_INTERVAL = 600.0
VLESS_INVENTORY_DRIFT_FAIL_BACKOFF = 120.0
RECONCILE_LOOP_INTERVAL = 60.0
OLD_RECORDS_INTERVAL = 86400.0

AUDIT_LOG_RETENTION_DAYS = 180
WEBHOOK_INBOX_RETENTION_DAYS = 30
SERVER_INCIDENTS_RETENTION_DAYS = 60

_last_vless_reconcile: float | None = None
_last_old_cleanup: float = 0.0
_last_vless_inventory_sweep_by_server: dict[int, float] = {}
_vless_inventory_fail_backoff: dict[int, float] = {}
_last_wi_inventory_sweep_by_server: dict[int, float] = {}
_wi_inventory_fail_backoff: dict[int, float] = {}
_pending_order_backoff_cache: TTLCache[Any, float] = TTLCache(maxsize=2000, ttl=300.0)
_pending_webhook_backoff_cache: TTLCache[Any, float] = TTLCache(maxsize=2000, ttl=300.0)


async def cleanup_expired_subscriptions_loop(
    shutdown_event: asyncio.Event | None = None,
    *,
    bot: Any = None,
):
    global _last_old_cleanup, _last_vless_reconcile

    event = shutdown_event or asyncio.Event()

    try:
        await asyncio.wait_for(
            event.wait(),
            timeout=CLEANUP_START_DELAY,
        )
        logger.info("Cleanup worker stopped during start delay (shutdown)")
        return
    except asyncio.TimeoutError:
        pass

    while not event.is_set():
        try:
            now = time.monotonic()
            await _cleanup_expired_and_held_wi_subscriptions()
            await _sweep_wi_pending_revocations_and_convergence()

            if _last_vless_reconcile is None or (now - _last_vless_reconcile) >= VLESS_RECONCILE_INTERVAL:
                await _cleanup_expired_vless_network_grace()
                await _sweep_vless_pending_revocations()
                await _reconcile_vless_inventory_drift()
                await _reconcile_wi_inventory_drift()
                await _apply_due_white_internet_downgrades()
                await _apply_due_standard_downgrades()
                _last_vless_reconcile = now

            await _reconcile_stale_pending_orders(bot=bot)
            await _retry_pending_webhooks(bot=bot)

            if now - _last_old_cleanup > OLD_RECORDS_INTERVAL:
                await _cleanup_old_records()
                _last_old_cleanup = now

        except asyncio.CancelledError:
            logger.info("Cleanup worker cancelled")
            break
        except Exception as e:
            logger.error(
                "Error in cleanup worker: %s",
                e,
                exc_info=True,
            )

        try:
            await asyncio.wait_for(
                event.wait(),
                timeout=RECONCILE_LOOP_INTERVAL,
            )
            break
        except asyncio.TimeoutError:
            continue

    logger.info("Cleanup worker stopped gracefully")





async def _apply_due_white_internet_downgrades() -> None:
    """Apply scheduled White Internet device limit downgrades when pending_from is reached."""
    from services.white_internet_service import WhiteInternetService

    try:
        async with session_scope() as session:
            applied = await WhiteInternetService.apply_due_wi_downgrades(session, now=now_utc())
            if applied:
                logger.info("Applied %d scheduled White Internet device downgrades", applied)
    except Exception as exc:
        logger.warning("Failed to apply scheduled White Internet downgrades: %s", exc)


async def _apply_due_standard_downgrades() -> None:
    """Apply scheduled Standard device limit downgrades when pending_from is reached."""
    from services.vless_subscription_service import VlessSubscriptionService

    try:
        async with session_scope() as session:
            applied = await VlessSubscriptionService.apply_due_standard_downgrades(
                session, now=now_utc()
            )
            if applied:
                logger.info("Applied %d scheduled Standard device downgrades", applied)
    except Exception as exc:
        logger.warning("Failed to apply scheduled Standard downgrades: %s", exc)


async def _cleanup_expired_vless_network_grace() -> None:
    """Deactivate VLESS access when network grace window (4 hours) expires or under financial hold."""
    current_time = now_utc()
    threshold = current_time - timedelta(hours=VPN_ACCESS_GRACE_HOURS)

    for _batch in range(10):
        async with session_scope() as session:
            stmt = (
                select(User.id)
                .join(VlessSubscription, VlessSubscription.user_id == User.id)
                .where(
                    User.is_deleted.is_(False),
                    or_(
                        and_(
                            VlessSubscription.expires_at.is_not(None),
                            VlessSubscription.expires_at < threshold,
                        ),
                        User.financial_hold.is_(True),
                    ),
                    VlessSubscription.is_active.is_(True),
                )
                .order_by(VlessSubscription.expires_at.asc().nullslast())
                .limit(50)
            )
            result = await session.execute(stmt)
            user_ids = [row[0] for row in result.all()]

        if not user_ids:
            break

        for user_id in user_ids:
            try:
                async with session_scope() as session:
                    user = await session.get(User, user_id, with_for_update=True)
                    if not user or user.is_deleted:
                        continue
                    from database.repositories import vless_subscription_repo
                    from utils.datetime_helpers import is_permanent_subscription

                    vless_sub = await vless_subscription_repo.get_subscription_by_user_id(session, user.id)
                    sub_end = vless_sub.expires_at if vless_sub else None
                    if not user.financial_hold and sub_end and is_permanent_subscription(sub_end):
                        continue
                    if not user.financial_hold and (not sub_end or sub_end >= threshold):
                        continue
                    await SubscriptionService._sync_access_state(session, user, vless_sub=vless_sub)
                    logger.info("VLESS network grace/hold deactivation applied for user_id=%s", user_id)
            except Exception as e:
                logger.warning("VLESS network grace deactivation failed for user_id=%s: %s", user_id, e)

        if len(user_ids) < 50:
            break


async def _sweep_vless_pending_revocations() -> None:
    """Retry deprovisioning for any pending revoked VLESS UUIDs and converge out-of-sync subscriptions."""
    from database.repositories import vless_subscription_repo
    from services.vless_subscription_service import VlessSubscriptionService

    try:
        # 1. Retry deprovisioning of old revoked UUIDs
        async with session_scope() as session:
            subs = await vless_subscription_repo.get_subscriptions_with_pending_revocations(session, limit=20)
            servers = await VlessSubscriptionService.get_revocation_target_servers(session)
            targets = VlessSubscriptionService._extract_node_targets(servers)
            exit_nodes = await VlessSubscriptionService.get_all_exit_nodes_for_revocation(session)
            sub_items = [
                (s.id, list(getattr(s, "pending_revoked_uuids", None) or []), getattr(s, "version", 1) or 1)
                for s in subs
            ] if subs else []

        if targets:
            for sub_id, rev_uuids, ver in sub_items:
                all_cleared = True
                for rev_uuid in rev_uuids:
                    cleared_this = False
                    try:
                        expanded = VlessSubscriptionService._expand_revocation_uuids(rev_uuid, exit_nodes)
                        results: dict[int, bool] = {}
                        for u in expanded:
                            res = await VlessSubscriptionService._execute_deprovision_on_nodes(targets, u, version=ver)
                            for s_id, ok in res.items():
                                results[s_id] = results.get(s_id, True) and ok
                        if (
                            servers
                            and len(targets) == len(servers)
                            and all(results.values())
                            and len(results) == len(targets)
                        ):
                            async with session_scope() as session:
                                await vless_subscription_repo.pop_pending_revoked_uuid(session, sub_id, rev_uuid)
                                logger.info("Durable deprovision cleared revoked UUID for sub_id=%s", sub_id)
                            cleared_this = True
                    except Exception as exc:
                        masked = f"{rev_uuid[:8]}***" if rev_uuid else "unknown"
                        logger.warning("Retry deprovision failed for sub_id=%s UUID %s: %s", sub_id, masked, exc)
                    if not cleared_this:
                        all_cleared = False
                if not all_cleared:
                    async with session_scope() as session:
                        sub_to_touch = await vless_subscription_repo.lock_subscription_with_user(session, sub_id)
                        if sub_to_touch:
                            sub_to_touch.updated_at = now_utc()
                            await session.flush()

        # 2. Converge out-of-sync subscriptions (e.g. node was offline during ban or grace deactivation)
        async with session_scope() as session:
            out_of_sync_stmt = (
                select(VlessSubscription.id, VlessSubscription.user_id)
                .where(
                    or_(
                        VlessSubscription.last_synced_version.is_(None),
                        VlessSubscription.last_synced_version < VlessSubscription.version,
                    )
                )
                .order_by(VlessSubscription.updated_at.asc())
                .limit(20)
            )
            out_of_sync_rows = list((await session.execute(out_of_sync_stmt)).all())

        for sub_id, uid in out_of_sync_rows:
            sync_failed = False
            try:
                res = await VlessSubscriptionService.sync_user_to_nodes(None, uid)
                sync_failed = not (res and all(res.values()))
            except Exception as e:
                sync_failed = True
                logger.warning("Out-of-sync VLESS reconciliation failed for user_id=%s: %s", uid, e)

            if sync_failed:
                try:
                    async with session_scope() as session:
                        sub = await vless_subscription_repo.lock_subscription_with_user(session, sub_id)
                        if sub:
                            sub.updated_at = now_utc()
                            await session.flush()
                except Exception as inner_exc:
                    logger.debug("Failed to touch sub.updated_at for user_id=%s: %s", uid, inner_exc)

        # 3. Converge VLESS servers whose epoch drift occurred while monitor wasn't active
        async with session_scope() as session:
            vless_servers = await VlessSubscriptionService.get_configured_vless_servers(session)
            unsynced_server_ids = [
                s.id for s in vless_servers
                if s.xray_instance_epoch and (s.extra_data or {}).get("vless_synced_epoch") != s.xray_instance_epoch
            ]

        for srv_id in unsynced_server_ids:
            try:
                await VlessSubscriptionService.sync_all_active_to_server(srv_id)
            except Exception as e:
                logger.warning("VLESS server epoch convergence failed for server %s: %s", srv_id, e)
    except Exception as e:
        logger.warning("Error in _sweep_vless_pending_revocations: %s", e)


def _is_vless_inbound_tag(tag: str) -> bool:
    return tag == "just1k-vless-direct" or tag.startswith("just1k-vless-")


def _is_wi_inbound_tag(tag: str) -> bool:
    return tag == "just1k-wl-default" or tag.startswith("just1k-wl-")


async def _collect_expected_active_std_uuids() -> set[str]:
    """Compute the full set of active Standard (:std) base and derived exit UUIDs from DB."""
    from database.models import UserDevice
    from services.vless_subscription_service import VlessSubscriptionService

    user_devices_map: dict[int, list[str]] = {}
    async with session_scope() as session:
        stmt = (
            select(VlessSubscription, User)
            .join(User, User.id == VlessSubscription.user_id)
            .where(
                VlessSubscription.is_active.is_(True),
                User.is_deleted.is_(False),
                User.financial_hold.is_(False),
            )
        )
        rows = (await session.execute(stmt)).all()

        batch_user_ids = [user.id for _sub, user in rows]
        if batch_user_ids:
            dev_rows = (
                await session.execute(
                    select(UserDevice.user_id, UserDevice.device_uuid)
                    .where(
                        UserDevice.user_id.in_(batch_user_ids),
                        UserDevice.device_uuid.is_not(None),
                        UserDevice.std_priority >= 0,
                    )
                    .order_by(
                        UserDevice.std_priority.desc(),
                        UserDevice.first_seen_at.asc(),
                        UserDevice.id.asc(),
                    )
                )
            ).all()
            for u_id, d_uuid in dev_rows:
                clean_dev = str(d_uuid or "").strip()
                if clean_dev:
                    user_devices_map.setdefault(u_id, []).append(clean_dev)

        exit_nodes = await VlessSubscriptionService.get_configured_exit_nodes(session)
        all_rev_exit_nodes = await VlessSubscriptionService.get_all_exit_nodes_for_revocation(session)

    loc_codes, _ = VlessSubscriptionService._split_std_exit_location_codes(
        exit_nodes, all_rev_exit_nodes
    )
    has_active_std_exit = any(
        VlessSubscriptionService._is_active_standard_exit(ex)
        for ex in (all_rev_exit_nodes or ())
    )
    if has_active_std_exit and not loc_codes:
        raise RuntimeError("Active Standard exit nodes exist in DB, but location_codes resolved empty")

    expected: set[str] = set()
    for sub, user in rows:
        if not SubscriptionService.check_vpn_access(user, vless_sub=sub):
            continue
        std_limit = VlessSubscriptionService._resolve_std_device_limit(sub, user)
        for cl_u, _ in VlessSubscriptionService._expand_std_client_items(
            user_devices_map.get(user.id, [])[:std_limit],
            loc_codes,
        ):
            expected.add(cl_u.lower())

    return expected


async def _disable_orphaned_std_uuids_on_server(
    client: Any,
    server_id: int,
    api_url: str,
    api_key: str,
    stale_uuids: list[str],
    inv_versions_by_uuid: dict[str, int],
    *,
    node_epoch: str | None = None,
    service: str = "vless",
) -> int:
    """Deprovision orphaned UUIDs on a single ru_hub with safe minimal monotonic versions."""
    from services.xray_node_client import deprovision_stale_uuids_on_server

    return await deprovision_stale_uuids_on_server(
        client,
        server_id,
        api_url,
        api_key,
        stale_uuids,
        inv_versions_by_uuid,
        service=service,
        node_epoch=node_epoch,
    )


async def _reconcile_service_inventory_drift(
    *,
    service: str,
    label: str,
    targets: list[tuple[int, str, str, list]],
    last_sweep_by_server: dict[int, float],
    fail_backoff_by_server: dict[int, float],
    collect_expected_fn,
    inbound_ok_fn,
    managed_inbounds_ok_fn,
    repair_missing_fn=None,
    service_member_fn=None,
) -> int:
    """Shared inventory drift reconciliation for a service ('vless' or 'white_internet')."""
    from services.xray_node_client import XrayNodeClient

    if not targets:
        return 0

    active_server_ids = {t[0] for t in targets}
    for sid in list(last_sweep_by_server):
        if sid not in active_server_ids:
            last_sweep_by_server.pop(sid, None)
    for sid in list(fail_backoff_by_server):
        if sid not in active_server_ids:
            fail_backoff_by_server.pop(sid, None)

    now_mono = time.monotonic()
    due_targets: list[tuple[int, str, str, list]] = []
    for srv_id, api_url, api_key, extra_meta in targets:
        backoff_until = fail_backoff_by_server.get(srv_id, 0.0)
        if now_mono < backoff_until:
            continue
        last_ok = last_sweep_by_server.get(srv_id)
        if last_ok is None or (now_mono - last_ok) >= VLESS_INVENTORY_DRIFT_INTERVAL:
            due_targets.append((srv_id, api_url, api_key, extra_meta))

    if not due_targets:
        return 0

    try:
        expected_active_uuids = await collect_expected_fn()
    except Exception as exc:
        logger.warning("%s inventory drift check aborted (DB error): %s", label, exc)
        return 0

    total_healed = 0
    async with XrayNodeClient(timeout=15.0, max_retries=1) as client:
        for server_id, api_url, api_key, extra_meta in due_targets:
            try:
                inv_ok, inv_data, inv_err = await client.get_inventory(
                    api_url, api_key, service=service
                )
            except Exception as exc:
                logger.debug("%s inventory drift check skipped for server %d: %s", label, server_id, exc)
                fail_backoff_by_server[server_id] = time.monotonic() + VLESS_INVENTORY_DRIFT_FAIL_BACKOFF
                continue

            if not inv_ok or not isinstance(inv_data, dict) or not isinstance(inv_data.get("inventory"), dict):
                if inv_err:
                    logger.debug("%s inventory drift check failed on server %d: %s", label, server_id, inv_err)
                fail_backoff_by_server[server_id] = time.monotonic() + VLESS_INVENTORY_DRIFT_FAIL_BACKOFF
                continue

            managed_inbounds = inv_data.get("managed_inbounds")
            if managed_inbounds is not None and not managed_inbounds_ok_fn(managed_inbounds):
                logger.warning(
                    "%s inventory drift check skipped on server %d: unexpected managed_inbounds=%s",
                    label,
                    server_id,
                    managed_inbounds,
                )
                fail_backoff_by_server[server_id] = time.monotonic() + VLESS_INVENTORY_DRIFT_FAIL_BACKOFF
                continue

            inventory = inv_data["inventory"]
            node_epoch = inv_data.get("node_epoch")
            node_epoch_str = str(node_epoch).strip() if isinstance(node_epoch, str) and node_epoch.strip() else None

            node_active_uuids: set[str] = set()
            node_healthy_uuids: set[str] = set()
            inv_versions_by_uuid: dict[str, int] = {}
            member_fn = service_member_fn or inbound_ok_fn
            for raw_cid, info in inventory.items():
                if not isinstance(info, dict):
                    continue
                cid = str(raw_cid).strip().lower()
                if not cid:
                    continue
                raw_ver = info.get("version")
                if isinstance(raw_ver, int) and not isinstance(raw_ver, bool):
                    inv_versions_by_uuid[cid] = raw_ver
                obs = info.get("observed_state")
                if obs not in ("active", "partial"):
                    continue
                inb_map = info.get("inbounds")
                if not member_fn(inb_map, extra_meta, info):
                    continue
                node_active_uuids.add(cid)
                if (
                    obs == "active"
                    and info.get("all_inbounds_matched", True) is not False
                    and inbound_ok_fn(inb_map, extra_meta, info)
                ):
                    node_healthy_uuids.add(cid)

            sweep_ok = True
            if repair_missing_fn is not None:
                missing_uuids = expected_active_uuids - node_healthy_uuids
                if missing_uuids:
                    try:
                        repair_res = await repair_missing_fn(server_id, missing_uuids)
                        if isinstance(repair_res, tuple):
                            repaired_cnt, repair_all_ok = repair_res
                            total_healed += int(repaired_cnt)
                            if not repair_all_ok:
                                sweep_ok = False
                        else:
                            total_healed += int(repair_res)
                    except Exception as exc:
                        logger.warning(
                            "Failed repairing missing %s UUIDs on server %d: %s",
                            label,
                            server_id,
                            exc,
                        )
                        sweep_ok = False

            candidate_stale = sorted(node_active_uuids - expected_active_uuids)
            if candidate_stale:
                # Re-read DB truth immediately after get_inventory to close TOCTOU races (fail closed on error).
                try:
                    fresh_expected = await collect_expected_fn()
                except Exception as exc:
                    logger.warning(
                        "%s inventory drift revocation aborted on server %d (DB re-check error): %s",
                        label,
                        server_id,
                        exc,
                    )
                    sweep_ok = False
                else:
                    stale_uuids = [u for u in candidate_stale if u not in fresh_expected]
                    if stale_uuids:
                        logger.info(
                            "Deprovisioning %d orphaned %s UUIDs on server %d.",
                            len(stale_uuids),
                            label,
                            server_id,
                        )
                        try:
                            healed_stale = await _disable_orphaned_std_uuids_on_server(
                                client,
                                server_id,
                                api_url,
                                api_key,
                                stale_uuids,
                                inv_versions_by_uuid,
                                node_epoch=node_epoch_str,
                                service=service,
                            )
                            total_healed += healed_stale
                            if healed_stale < len(stale_uuids):
                                sweep_ok = False
                        except Exception as exc:
                            logger.warning(
                                "Failed deprovisioning orphaned %s UUIDs on server %d: %s",
                                label,
                                server_id,
                                exc,
                            )
                            sweep_ok = False

            if sweep_ok:
                last_sweep_by_server[server_id] = time.monotonic()
                fail_backoff_by_server.pop(server_id, None)
            else:
                fail_backoff_by_server[server_id] = time.monotonic() + VLESS_INVENTORY_DRIFT_FAIL_BACKOFF

    return total_healed


async def _reconcile_vless_inventory_drift() -> int:
    """Periodically reconcile Standard (:std) Xray inventory on active ru_hubs and deprovision orphaned UUIDs.

    Fail-closed on DB or node API errors; strictly scoped to service='vless' (never touches white_internet).
    """
    from services.vless_subscription_service import VlessSubscriptionService

    try:
        async with session_scope() as session:
            servers = await VlessSubscriptionService.get_configured_vless_servers(session)
            raw_targets = VlessSubscriptionService._extract_node_targets(servers)
    except Exception as exc:
        logger.warning("Standard inventory drift check aborted (failed to load servers): %s", exc)
        return 0

    targets = [(t[0], t[1], t[2], []) for t in raw_targets]

    def _std_managed_ok(managed_inbounds: list) -> bool:
        return (
            isinstance(managed_inbounds, list)
            and any(_is_vless_inbound_tag(str(t)) for t in managed_inbounds)
            and not any(_is_wi_inbound_tag(str(t)) for t in managed_inbounds)
        )

    def _std_inbounds_ok(inb_map: Any, _extra_meta: list, _info: dict) -> bool:
        if isinstance(inb_map, dict) and inb_map:
            return any(bool(present) and _is_vless_inbound_tag(str(tag)) for tag, present in inb_map.items())
        return True

    return await _reconcile_service_inventory_drift(
        service="vless",
        label="Standard (:std)",
        targets=targets,
        last_sweep_by_server=_last_vless_inventory_sweep_by_server,
        fail_backoff_by_server=_vless_inventory_fail_backoff,
        collect_expected_fn=_collect_expected_active_std_uuids,
        inbound_ok_fn=_std_inbounds_ok,
        managed_inbounds_ok_fn=_std_managed_ok,
    )


async def _cleanup_expired_and_held_wi_subscriptions() -> None:
    """Expire elapsed WI subscriptions (preserving 2h autorenew+downgrade grace) and deactivate held/deleted ones."""
    from config.enums import WhiteInternetStatus
    from database.models import WhiteInternetSubscription
    from database.repositories import white_internet_repo
    from services.white_internet_service import WhiteInternetService

    current_time = now_utc()
    try:
        async with session_scope() as session:
            exp_rows = (
                await session.execute(
                    select(WhiteInternetSubscription, User.financial_hold, User.is_deleted)
                    .join(User, User.id == WhiteInternetSubscription.user_id)
                    .where(
                        WhiteInternetSubscription.status.in_(
                            [WhiteInternetStatus.ACTIVE, WhiteInternetStatus.EXHAUSTED]
                        ),
                        WhiteInternetSubscription.expires_at.is_not(None),
                        WhiteInternetSubscription.expires_at <= current_time,
                    )
                    .order_by(WhiteInternetSubscription.expires_at.asc())
                    .limit(100)
                )
            ).all()

            hold_user_ids = list(
                (
                    await session.scalars(
                        select(WhiteInternetSubscription.user_id)
                        .join(User, User.id == WhiteInternetSubscription.user_id)
                        .where(
                            WhiteInternetSubscription.status == WhiteInternetStatus.ACTIVE,
                            or_(User.financial_hold.is_(True), User.is_deleted.is_(True)),
                        )
                        .limit(50)
                    )
                ).all()
            )

        for sub, is_hold, is_deleted in exp_rows:
            autorenew_downgrade_grace = bool(
                sub.auto_renew_enabled
                and sub.pending_device_limit is not None
                and sub.expires_at is not None
                and not bool(is_hold)
                and not bool(is_deleted)
                and current_time < (sub.expires_at + timedelta(hours=2))
            )
            if autorenew_downgrade_grace:
                continue
            try:
                async with session_scope() as session:
                    await white_internet_repo.expire_subscription_atomic(session, sub.id)
            except Exception as exc:
                logger.warning("WI expiration failed for sub_id=%s: %s", sub.id, exc)

        for uid in hold_user_ids:
            try:
                async with session_scope() as session:
                    user = await session.get(User, uid, with_for_update=True)
                    if not user or not (user.is_deleted or user.financial_hold):
                        continue
                    reason = "user_deleted" if user.is_deleted else "financial_hold"
                    await WhiteInternetService.deactivate_user_subscriptions(
                        session, uid, reason=reason
                    )
            except Exception as exc:
                logger.warning("WI hold/deleted deactivation failed for user_id=%s: %s", uid, exc)
    except Exception as exc:
        logger.warning("Error in _cleanup_expired_and_held_wi_subscriptions: %s", exc)


async def _sweep_wi_pending_revocations_and_convergence() -> None:
    """Retry pending WI UUID revocations, converge out-of-sync subs, and resync WI servers after epoch drift."""
    from config.enums import WhiteInternetStatus
    from database.models import WhiteInternetSubscription
    from database.repositories import servers_repo, user_devices_repo, white_internet_repo
    from services.white_internet_service import (
        WhiteInternetService,
        _effective_device_limit,
        is_wi_subscription_effectively_active,
    )
    from services.xray_node_client import SyncResult, XrayNodeClient

    try:
        # 1. Retry pending_revoked_uuids
        async with session_scope() as session:
            from sqlalchemy import func

            subs = (
                await session.scalars(
                    select(WhiteInternetSubscription)
                    .where(
                        WhiteInternetSubscription.pending_revoked_uuids.is_not(None),
                        func.jsonb_array_length(WhiteInternetSubscription.pending_revoked_uuids) > 0,
                    )
                    .order_by(WhiteInternetSubscription.updated_at.asc())
                    .limit(20)
                )
            ).all()
            rev_hubs = await servers_repo.get_wi_revocation_ru_hubs(session)
            targets = [
                (h.id, h.api_url, h.api_key, h.xray_instance_epoch)
                for h in rev_hubs
                if h.api_url and h.api_key
            ]
            wi_limit_by_user: dict[int, int] = {}
            users_by_id: dict[int, User] = {}
            user_ids = list({int(s.user_id) for s in subs if getattr(s, "user_id", None)})
            if user_ids:
                for u in (await session.scalars(select(User).where(User.id.in_(user_ids)))).all():
                    users_by_id[int(u.id)] = u
            now = now_utc()
            eff_by_sub_id: dict[int, bool] = {}
            for s in subs:
                uid_val = getattr(s, "user_id", None)
                eff = bool(
                    uid_val is not None
                    and is_wi_subscription_effectively_active(s, users_by_id.get(int(uid_val)), now=now)
                )
                eff_by_sub_id[int(s.id)] = eff
                if eff and uid_val is not None:
                    lim = _effective_device_limit(s)
                    wi_limit_by_user[int(uid_val)] = max(wi_limit_by_user.get(int(uid_val), 0), lim)
            assigned_by_user, _ = await user_devices_repo.partition_bi_device_uuids_by_users(
                session, wi_limit_by_user
            )
            sub_items = [
                (
                    s.id,
                    eff_by_sub_id.get(int(s.id), False),
                    str(getattr(s, "uuid", "") or "").strip().lower(),
                    set(assigned_by_user.get(int(s.user_id), [])) if s.user_id else set(),
                    int(getattr(s, "desired_version", 1) or 1),
                    [u for u in (s.pending_revoked_uuids or []) if isinstance(u, str) and u.strip()],
                )
                for s in subs
            ]

        if targets and len(targets) == len(rev_hubs) and sub_items:
            from services.white_internet_service import (
                is_wi_subscription_effectively_active,
            )
            from services.xray_node_client import refresh_hub_epoch_if_fenced

            def _is_revoke_applied_ok(resp_obj: Any, expected_ep: str | None) -> bool:
                v_ep = getattr(resp_obj, "verified_epoch", None)
                if expected_ep and v_ep and v_ep != expected_ep:
                    return False
                if hasattr(resp_obj, "all_inbounds_verified") and not bool(resp_obj.all_inbounds_verified):
                    return False
                return True

            async with XrayNodeClient(timeout=10.0, max_retries=1) as client:
                for sub_id, eff_active, active_sub_uuid, active_dev_uuids, sub_ver, uuids in sub_items:
                    all_cleared = True
                    effective_ver = sub_ver
                    for rev_uuid in uuids:
                        clean_u = rev_uuid.strip().lower()
                        is_live_uuid = eff_active and (
                            clean_u == active_sub_uuid or clean_u in active_dev_uuids
                        )
                        if is_live_uuid:
                            async with session_scope() as pop_sess:
                                await white_internet_repo.pop_pending_revoked_uuid(pop_sess, sub_id, rev_uuid)
                            continue
                        hub_ok_all = True
                        revived_live = False
                        sub_deleted = False
                        for sid, api_url, api_key, target_epoch in targets:
                            try:
                                resp = await client.sync_client(
                                    api_url,
                                    api_key,
                                    client_uuid=rev_uuid,
                                    is_active=False,
                                    version=effective_ver,
                                    expected_node_epoch=target_epoch,
                                    service="white_internet",
                                )
                                sync_res = resp.result if hasattr(resp, "result") else resp[0]
                                if sync_res == SyncResult.ALREADY_NEWER:
                                    inv_ok, inv_data, _ = await client.get_inventory(
                                        api_url, api_key, client_ids=[rev_uuid], service="white_internet"
                                    )
                                    inv_map = (inv_data or {}).get("inventory") if inv_ok else None
                                    entry = (
                                        inv_map.get(rev_uuid) or inv_map.get(clean_u)
                                        if isinstance(inv_map, dict)
                                        else None
                                    )
                                    is_disabled = inv_ok and (
                                        entry is None
                                        or (isinstance(entry, dict) and entry.get("observed_state") == "disabled")
                                    )
                                    if not is_disabled:
                                        raw_v = (
                                            (entry.get("version") if isinstance(entry, dict) else None)
                                            or (getattr(resp, "raw_data", None) or {}).get("version")
                                        )
                                        raw_v_int = (
                                            int(raw_v)
                                            if isinstance(raw_v, int) and not isinstance(raw_v, bool)
                                            else 0
                                        )
                                        if not (inv_ok or raw_v_int > 0):
                                            hub_ok_all = False
                                            continue
                                        retry_ver: int | None = None
                                        async with session_scope() as chk_sess:
                                            locked_sub = await white_internet_repo.get_subscription_with_lock(
                                                chk_sess, sub_id
                                            )
                                            if locked_sub is None:
                                                sub_deleted = True
                                                break
                                            user_obj = (
                                                await chk_sess.get(User, locked_sub.user_id)
                                                if getattr(locked_sub, "user_id", None)
                                                else None
                                            )
                                            live_now = is_wi_subscription_effectively_active(
                                                locked_sub, user_obj, now=now_utc()
                                            )
                                            live_sub_u = str(getattr(locked_sub, "uuid", "") or "").strip().lower()
                                            live_dev_uuids: set[str] = set()
                                            if live_now and getattr(locked_sub, "user_id", None):
                                                lim_now = _effective_device_limit(locked_sub)
                                                assigned_now, _ = (
                                                    await user_devices_repo.partition_bi_device_uuids_by_users(
                                                        chk_sess, {int(locked_sub.user_id): lim_now}
                                                    )
                                                )
                                                live_dev_uuids = set(
                                                    assigned_now.get(int(locked_sub.user_id), [])
                                                )
                                            if live_now and (
                                                clean_u == live_sub_u or clean_u in live_dev_uuids
                                            ):
                                                revived_live = True
                                                break
                                            cur_desired = int(locked_sub.desired_version or 1)
                                            retry_ver = max(cur_desired, effective_ver, raw_v_int) + 1
                                            locked_sub.desired_version = retry_ver
                                            await chk_sess.flush()

                                        effective_ver = max(effective_ver, retry_ver)
                                        retry_resp = await client.sync_client(
                                            api_url,
                                            api_key,
                                            client_uuid=rev_uuid,
                                            is_active=False,
                                            version=retry_ver,
                                            expected_node_epoch=target_epoch,
                                            service="white_internet",
                                        )
                                        retry_res = (
                                            retry_resp.result
                                            if hasattr(retry_resp, "result")
                                            else retry_resp[0]
                                        )
                                        if retry_res == SyncResult.FENCED:
                                            hub_ok_all = False
                                            await refresh_hub_epoch_if_fenced(
                                                client, sid, api_url, api_key, target_epoch
                                            )
                                        elif retry_res != SyncResult.APPLIED or not _is_revoke_applied_ok(
                                            retry_resp, target_epoch
                                        ):
                                            hub_ok_all = False
                                elif sync_res == SyncResult.FENCED:
                                    hub_ok_all = False
                                    await refresh_hub_epoch_if_fenced(
                                        client, sid, api_url, api_key, target_epoch
                                    )
                                elif sync_res != SyncResult.APPLIED or not _is_revoke_applied_ok(
                                    resp, target_epoch
                                ):
                                    hub_ok_all = False
                            except Exception as exc:
                                logger.warning(
                                    "WI pending revoke failed for sub %s on hub %s: %s",
                                    sub_id,
                                    sid,
                                    exc,
                                )
                                hub_ok_all = False
                        if sub_deleted:
                            break
                        if revived_live or hub_ok_all:
                            async with session_scope() as pop_sess:
                                await white_internet_repo.pop_pending_revoked_uuid(pop_sess, sub_id, rev_uuid)
                        else:
                            all_cleared = False
                    if not all_cleared and not sub_deleted:
                        async with session_scope() as touch_sess:
                            locked = await white_internet_repo.get_subscription_with_lock(touch_sess, sub_id)
                            if locked:
                                locked.updated_at = now_utc()
                                await touch_sess.flush()

        # 2. Converge out-of-sync WI subscriptions (active first so inactive rows cannot starve active convergence)
        async with session_scope() as session:
            out_of_sync_cond = or_(
                WhiteInternetSubscription.last_synced_version.is_(None),
                WhiteInternetSubscription.last_synced_version < WhiteInternetSubscription.desired_version,
            )
            active_out_ids = list(
                (
                    await session.scalars(
                        select(WhiteInternetSubscription.id)
                        .where(
                            WhiteInternetSubscription.status == WhiteInternetStatus.ACTIVE,
                            out_of_sync_cond,
                        )
                        .order_by(WhiteInternetSubscription.updated_at.asc())
                        .limit(20)
                    )
                ).all()
            )
            inactive_out_ids = list(
                (
                    await session.scalars(
                        select(WhiteInternetSubscription.id)
                        .where(
                            WhiteInternetSubscription.status != WhiteInternetStatus.ACTIVE,
                            out_of_sync_cond,
                        )
                        .order_by(WhiteInternetSubscription.updated_at.asc())
                        .limit(10)
                    )
                ).all()
            )
            out_of_sync_ids = list(dict.fromkeys([*active_out_ids, *inactive_out_ids]))

        for sub_id in out_of_sync_ids:
            sync_ok = False
            try:
                sync_ok = await WhiteInternetService.sync_subscription_to_nodes(sub_id)
            except Exception as exc:
                logger.warning("Out-of-sync WI reconciliation failed for sub_id=%s: %s", sub_id, exc)
            if not sync_ok:
                try:
                    async with session_scope() as touch_sess:
                        locked = await white_internet_repo.get_subscription_with_lock(touch_sess, sub_id)
                        if locked:
                            locked.updated_at = now_utc()
                            await touch_sess.flush()
                except Exception:
                    pass

        # 3. Converge WI servers whose epoch drift occurred while monitor wasn't active
        async with session_scope() as session:
            wi_servers = await WhiteInternetService.get_hub_nodes(session)
            unsynced_wi_ids = [
                s.id
                for s in wi_servers
                if s.xray_instance_epoch and (s.extra_data or {}).get("wi_synced_epoch") != s.xray_instance_epoch
            ]

        for srv_id in unsynced_wi_ids:
            try:
                await WhiteInternetService.sync_all_active_to_server(srv_id)
            except Exception as exc:
                logger.warning("WI server epoch convergence failed for server %s: %s", srv_id, exc)
    except Exception as exc:
        logger.warning("Error in _sweep_wi_pending_revocations_and_convergence: %s", exc)


async def _collect_expected_active_wi_uuids_map() -> dict[str, int]:
    """Return mapping of expected active WI UUID (lowercase) -> subscription_id."""
    from config.enums import WhiteInternetStatus
    from database.models import WhiteInternetSubscription
    from database.repositories import user_devices_repo
    from services.white_internet_service import _effective_device_limit, is_wi_subscription_effectively_active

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
        active_subs = [
            sub
            for sub, user in rows
            if is_wi_subscription_effectively_active(sub, user, now=now)
        ]
        wi_limit_by_user = {
            int(sub.user_id): _effective_device_limit(sub)
            for sub in active_subs
            if getattr(sub, "user_id", None) is not None
        }
        assigned_by_user, _ = await user_devices_repo.partition_bi_device_uuids_by_users(
            session, wi_limit_by_user
        )

    uuid_to_sub_id: dict[str, int] = {}
    for sub in active_subs:
        if getattr(sub, "uuid", None):
            uuid_to_sub_id[str(sub.uuid).strip().lower()] = int(sub.id)
        if getattr(sub, "user_id", None) is not None:
            for dev_u in assigned_by_user.get(int(sub.user_id), []):
                if dev_u:
                    uuid_to_sub_id[str(dev_u).strip().lower()] = int(sub.id)
    return uuid_to_sub_id


async def _collect_expected_active_wi_uuids() -> set[str]:
    return set((await _collect_expected_active_wi_uuids_map()).keys())


async def _reconcile_wi_inventory_drift() -> int:
    """Periodically reconcile White Internet Xray inventory on active ru_hubs."""
    from services.white_internet_service import WhiteInternetService, expected_wi_inbound_tags

    try:
        async with session_scope() as session:
            servers = await WhiteInternetService.get_hub_nodes(session)
            targets = [
                (s.id, s.api_url, s.api_key, (s.extra_data or {}).get("xhttp_locations", []))
                for s in servers
                if s.api_url and s.api_key
            ]
    except Exception as exc:
        logger.warning("WI inventory drift check aborted (failed to load servers): %s", exc)
        return 0

    def _wi_managed_ok(managed_inbounds: list) -> bool:
        return (
            isinstance(managed_inbounds, list)
            and any(_is_wi_inbound_tag(str(t)) for t in managed_inbounds)
            and not any(_is_vless_inbound_tag(str(t)) for t in managed_inbounds)
        )

    def _wi_has_any_inbound(inb_map: Any, _xhttp_locs: list, _info: dict) -> bool:
        if not isinstance(inb_map, dict) or not inb_map:
            return True
        present_tags = {tag for tag, present in inb_map.items() if present}
        return any(_is_wi_inbound_tag(str(tag)) for tag in present_tags)

    def _wi_inbounds_ok(inb_map: Any, xhttp_locs: list, _info: dict) -> bool:
        if not isinstance(inb_map, dict) or not inb_map:
            return True
        present_tags = {tag for tag, present in inb_map.items() if present}
        exp_tags = expected_wi_inbound_tags(xhttp_locs)
        if exp_tags:
            return exp_tags.issubset(present_tags)
        return any(_is_wi_inbound_tag(str(tag)) for tag in present_tags)

    async def _repair_missing_wi(_server_id: int, missing_uuids: set[str]) -> tuple[int, bool]:
        uuid_map = await _collect_expected_active_wi_uuids_map()
        sub_ids = sorted({uuid_map[u] for u in missing_uuids if u in uuid_map})
        repaired = 0
        all_ok = True
        for sid_sub in sub_ids:
            if await WhiteInternetService.sync_subscription_to_nodes(
                sid_sub, bypass_idempotency=True
            ):
                repaired += 1
            else:
                all_ok = False
        return repaired, all_ok

    return await _reconcile_service_inventory_drift(
        service="white_internet",
        label="White Internet",
        targets=targets,
        last_sweep_by_server=_last_wi_inventory_sweep_by_server,
        fail_backoff_by_server=_wi_inventory_fail_backoff,
        collect_expected_fn=_collect_expected_active_wi_uuids,
        inbound_ok_fn=_wi_inbounds_ok,
        managed_inbounds_ok_fn=_wi_managed_ok,
        repair_missing_fn=_repair_missing_wi,
        service_member_fn=_wi_has_any_inbound,
    )


BATCH_DELETE_CHUNK_SIZE = 500
MAX_BATCH_DELETE_ROUNDS = 100


async def _batch_delete_matching(
    model,
    *where_clauses,
    session: AsyncSession | None = None,
    batch_size: int = BATCH_DELETE_CHUNK_SIZE,
    max_rounds: int = MAX_BATCH_DELETE_ROUNDS,
) -> int:
    """Delete rows matching where_clauses in bounded primary-key batches with skip_locked.

    When session is None, each batch executes and commits in its own short-lived session_scope() transaction,
    immediately releasing row-level locks in PostgreSQL.
    """
    if session is not None:
        if not hasattr(model, "id"):
            stmt = delete(model).where(*where_clauses)
            res = await session.execute(stmt)
            await session.flush()
            return int(res.rowcount or 0)

        total_deleted = 0
        for _ in range(max_rounds):
            id_stmt = (
                select(model.id)
                .where(*where_clauses)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
            res = await session.execute(id_stmt)
            ids = list(res.scalars().all())
            if not ids:
                break
            del_stmt = delete(model).where(model.id.in_(ids))
            del_res = await session.execute(del_stmt)
            await session.flush()
            total_deleted += int(del_res.rowcount or 0)
            if len(ids) < batch_size:
                break
            await asyncio.sleep(0.01)
        return total_deleted

    if not hasattr(model, "id"):
        async with session_scope() as sess:
            stmt = delete(model).where(*where_clauses)
            res = await sess.execute(stmt)
            return int(res.rowcount or 0)

    total_deleted = 0
    for _ in range(max_rounds):
        async with session_scope() as sess:
            id_stmt = (
                select(model.id)
                .where(*where_clauses)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
            res = await sess.execute(id_stmt)
            ids = list(res.scalars().all())
            if not ids:
                break
            del_stmt = delete(model).where(model.id.in_(ids))
            del_res = await sess.execute(del_stmt)
            total_deleted += int(del_res.rowcount or 0)
            if len(ids) < batch_size:
                break
        await asyncio.sleep(0.01)
    return total_deleted


async def _cleanup_old_records():
    current_time = now_utc()

    deleted_logs = await clear_audit_logs(
        older_than_days=AUDIT_LOG_RETENTION_DAYS,
    )

    # Prune old settled/terminal webhook inbox records in per-batch committed transactions.
    threshold_webhooks = current_time - timedelta(days=WEBHOOK_INBOX_RETENTION_DAYS)
    webhooks_deleted = await _batch_delete_matching(
        WebhookInbox,
        WebhookInbox.status.in_(["succeeded", "dead"]),
        WebhookInbox.received_at < threshold_webhooks,
    )

    threshold_device_events = current_time - timedelta(hours=24)
    device_events_deleted = await _batch_delete_matching(
        DeviceRegistrationEvent,
        DeviceRegistrationEvent.created_at < threshold_device_events,
    )

    from database.repositories.server_incidents_repo import prune_resolved_incidents

    threshold_incidents = current_time - timedelta(days=SERVER_INCIDENTS_RETENTION_DAYS)
    incidents_deleted = 0
    try:
        async with session_scope() as session:
            incidents_deleted = await prune_resolved_incidents(session, threshold_incidents)
    except Exception as exc:
        logger.warning("Failed to prune old server_incidents: %s", exc)

    if deleted_logs > 0 or webhooks_deleted > 0 or device_events_deleted > 0 or incidents_deleted > 0:
        logger.info(
            "Cleanup: %s old audit logs, %s old webhooks, %s old device events, %s old server incidents deleted",
            deleted_logs,
            webhooks_deleted,
            device_events_deleted,
            incidents_deleted,
        )


async def _retry_pending_webhooks(*, bot: Any = None) -> None:
    """Auto-retry pending/retry WebhookInbox rows before escalating stale failures to dead."""
    from config.enums import WebhookInboxStatus
    from config.settings import get_settings
    from integrations.payment_gateways.yookassa import validate_yookassa_webhook_payload
    from services.order_service import process_yookassa_payload_in_session
    from services.workers.credit_notifications import dispatch_yookassa_notifications

    now_dt = now_utc()
    min_age_cutoff = now_dt - timedelta(minutes=2)
    dead_age_cutoff = now_dt - timedelta(minutes=30)

    try:
        async with session_scope() as session:
            stmt = (
                select(WebhookInbox.id)
                .where(
                    WebhookInbox.provider == "yookassa",
                    WebhookInbox.status.in_(
                        [WebhookInboxStatus.PENDING.value, WebhookInboxStatus.RETRY.value]
                    ),
                    WebhookInbox.received_at <= min_age_cutoff,
                )
                .order_by(WebhookInbox.received_at.asc(), WebhookInbox.id.asc())
                .limit(20)
            )
            candidate_ids = [
                int(row_id)
                for row_id in (await session.scalars(stmt)).all()
                if int(row_id) not in _pending_webhook_backoff_cache
            ]
    except Exception as exc:
        logger.warning("Failed to query pending/retry WebhookInbox rows: %s", exc)
        return

    if not candidate_ids:
        return

    notify_contexts: list[dict[str, Any]] = []
    dead_webhook_alerts: list[str] = []
    for wh_id in candidate_ids:
        try:
            # Read payload without holding a DB lock during YooKassa verification HTTP call
            raw_payload = None
            async with session_scope() as pre_session:
                pre_row = await pre_session.get(WebhookInbox, wh_id)
                if pre_row is None or str(pre_row.status) not in (
                    WebhookInboxStatus.PENDING.value,
                    WebhookInboxStatus.RETRY.value,
                ):
                    continue
                raw_payload = pre_row.payload

            request_id = f"auto-retry-{wh_id}"
            try:
                event, obj, _provider_obj_id, pay_ext_id = validate_yookassa_webhook_payload(raw_payload)
            except ValueError:
                async with session_scope() as bad_session:
                    bad_row = await bad_session.get(WebhookInbox, wh_id, with_for_update=True)
                    if bad_row is not None:
                        bad_row.status = WebhookInboxStatus.DEAD.value
                continue

            # Verify payment.succeeded via YooKassa API before reprocessing (outside DB transaction)
            verified_refunded = False
            verified_partial_refund = False
            verified_refunded_amount_rub = None
            if (
                event == "payment.succeeded"
                and pay_ext_id
                and os.getenv("CI_TEST_MODE", "false").lower() not in {"1", "true", "yes", "on"}
            ):
                from integrations.payment_gateways.factory import get_payment_gateway

                gateway = get_payment_gateway("yookassa")
                v_res = await gateway.verify_succeeded_webhook(pay_ext_id, obj)
                if v_res.outcome.startswith("retry_"):
                    if v_res.outcome in ("retry_network", "retry_error"):
                        logger.warning(
                            "[%s] YooKassa API verification failed for %s: %s",
                            request_id,
                            pay_ext_id,
                            v_res.detail,
                        )
                    _pending_webhook_backoff_cache[wh_id] = time.monotonic()
                    continue
                if v_res.outcome != "ok":
                    logger.warning(
                        "[%s] YooKassa API rejected payment.succeeded retry for %s (outcome=%s, status=%s, detail=%s); marking dead",
                        request_id,
                        pay_ext_id,
                        v_res.outcome,
                        v_res.status_str,
                        v_res.detail,
                    )
                    async with session_scope() as dead_session:
                        dead_row = await dead_session.get(WebhookInbox, wh_id, with_for_update=True)
                        if dead_row is not None:
                            dead_row.status = WebhookInboxStatus.DEAD.value
                    continue
                verified_refunded = v_res.is_refunded
                verified_partial_refund = v_res.is_partial_refund
                verified_refunded_amount_rub = v_res.refunded_amount_rub

            async with session_scope() as session:
                row = await session.scalar(
                    select(WebhookInbox)
                    .where(
                        WebhookInbox.id == wh_id,
                        WebhookInbox.status.in_(
                            [WebhookInboxStatus.PENDING.value, WebhookInboxStatus.RETRY.value]
                        ),
                    )
                    .with_for_update(skip_locked=True)
                )
                if row is None:
                    continue

                prev_status = str(row.status)
                try:
                    from database.connection import savepoint

                    async with savepoint(session):
                        (
                            order,
                            inbox_status,
                            notify_order_info,
                            admin_alert_info,
                            refund_alert_info,
                        ) = await process_yookassa_payload_in_session(
                            session,
                            row.payload,
                            event=event,
                            request_id=request_id,
                            is_existing_event=True,
                            verified_refunded=verified_refunded,
                            verified_partial_refund=verified_partial_refund,
                            verified_refunded_amount_rub=verified_refunded_amount_rub,
                        )
                except Exception as proc_exc:
                    logger.warning(
                        "[%s] Auto-retry of WebhookInbox id=%s raised: %s",
                        request_id,
                        wh_id,
                        proc_exc,
                    )
                    is_old_retry = (
                        prev_status == WebhookInboxStatus.RETRY.value
                        and row.received_at is not None
                        and row.received_at <= dead_age_cutoff
                    )
                    row.status = (
                        WebhookInboxStatus.DEAD.value
                        if is_old_retry
                        else WebhookInboxStatus.RETRY.value
                    )
                    if is_old_retry and event in ("payment.succeeded", "refund.succeeded"):
                        logger.critical(
                            "[%s] WebhookInbox id=%s (event=%s) expired to DEAD after exception retry window",
                            request_id,
                            wh_id,
                            event,
                        )
                        dead_webhook_alerts.append(
                            f"WebhookInbox id={wh_id} (event={event}, req={request_id}) перешёл в DEAD после исключений (30 мин)."
                        )
                    if not is_old_retry:
                        _pending_webhook_backoff_cache[wh_id] = time.monotonic()
                    continue

                if inbox_status == WebhookInboxStatus.SUCCEEDED.value:
                    row.status = WebhookInboxStatus.SUCCEEDED.value
                    metadata = obj.get("metadata") or {}
                    pub_id = metadata.get("order_id")
                    if pub_id and not getattr(row, "public_order_id", None):
                        row.public_order_id = str(pub_id)
                    if order is not None or refund_alert_info is not None:
                        notify_contexts.append({
                            "request_id": request_id,
                            "order": order,
                            "notify_order_info": notify_order_info,
                            "admin_alert_info": admin_alert_info,
                            "refund_alert_info": refund_alert_info,
                        })
                    logger.info("[%s] Auto-recovered WebhookInbox id=%s", request_id, wh_id)
                elif refund_alert_info is not None:
                    row.status = inbox_status
                    notify_contexts.append({
                        "request_id": request_id,
                        "order": order,
                        "notify_order_info": notify_order_info,
                        "admin_alert_info": admin_alert_info,
                        "refund_alert_info": refund_alert_info,
                    })
                elif inbox_status == WebhookInboxStatus.DEAD.value:
                    row.status = WebhookInboxStatus.DEAD.value
                    if admin_alert_info is not None or refund_alert_info is not None:
                        notify_contexts.append({
                            "request_id": request_id,
                            "order": order,
                            "notify_order_info": notify_order_info,
                            "admin_alert_info": admin_alert_info,
                            "refund_alert_info": refund_alert_info,
                        })
                else:
                    is_old_retry = (
                        prev_status == WebhookInboxStatus.RETRY.value
                        and row.received_at is not None
                        and row.received_at <= dead_age_cutoff
                    )
                    if is_old_retry:
                        row.status = WebhookInboxStatus.DEAD.value
                        if event in ("payment.succeeded", "refund.succeeded") or order is None:
                            logger.critical(
                                "[%s] WebhookInbox id=%s (event=%s, order=%s) expired to DEAD after retry window",
                                request_id,
                                wh_id,
                                event,
                                getattr(order, "id", None),
                            )
                            dead_webhook_alerts.append(
                                f"WebhookInbox id={wh_id} (event={event}, order={getattr(order, 'id', None)}, req={request_id}) перешёл в DEAD после окна повторов (30 мин)."
                            )
                    else:
                        row.status = WebhookInboxStatus.RETRY.value
                        _pending_webhook_backoff_cache[wh_id] = time.monotonic()
        except Exception as row_exc:
            logger.warning("Failed to auto-retry WebhookInbox id=%s: %s", wh_id, row_exc)
            _pending_webhook_backoff_cache[wh_id] = time.monotonic()

    if notify_contexts or dead_webhook_alerts:
        async def _dispatch_all(target_bot: Any) -> None:
            for ctx in notify_contexts:
                try:
                    await dispatch_yookassa_notifications(target_bot, **ctx)
                except Exception as notify_exc:
                    logger.warning(
                        "Post-retry webhook notification failed (%s): %s",
                        ctx.get("request_id"),
                        notify_exc,
                    )
            if dead_webhook_alerts:
                from utils.telegram import safe, safe_send_message

                admin_ids = getattr(get_settings(), "ADMIN_IDS", None) or []
                for alert_line in dead_webhook_alerts:
                    msg = f"⚠️ <b>Критично: webhook ушёл в DEAD</b>\n<code>{safe(alert_line)}</code>"
                    for aid in admin_ids:
                        try:
                            await safe_send_message(target_bot, aid, msg, parse_mode="HTML")
                        except Exception as alert_exc:
                            logger.warning(
                                "Failed to send dead-webhook alert to admin %s: %s",
                                aid,
                                alert_exc,
                            )

        if bot is not None:
            await _dispatch_all(bot)
        else:
            settings = get_settings()
            bot_token = getattr(settings, "BOT_TOKEN", None)
            if bot_token:
                from aiogram import Bot

                async with Bot(token=bot_token) as fallback_bot:
                    await _dispatch_all(fallback_bot)


async def _send_reconciliation_admin_alert(
    order_id: Any,
    user_id: int | None,
    amount_rub: Any,
    reason: str,
    external_id: str | None = None,
    *,
    bot: Any = None,
) -> None:
    """Send a one-time admin alert for a payment mismatch or partial refund."""
    try:
        from bot.keyboards.notifications import get_admin_finances_keyboard
        from config.settings import get_settings
        from utils.telegram import safe, safe_send_message

        settings = get_settings()
        admin_ids = getattr(settings, "ADMIN_IDS", None) or []
        if not admin_ids:
            return

        text = (
            "⚠️ <b>Требуется ручная проверка платежа (reconciliation)</b>\n"
            f"Заказ: <code>{safe(str(order_id))}</code>\n"
            f"Пользователь ID: <code>{safe(str(user_id))}</code>\n"
            f"Сумма: <b>{safe(str(amount_rub))} ₽</b>\n"
            f"Платеж: <code>{safe(external_id)}</code>\n"
            f"Причина: <code>{safe(reason)}</code>"
        )
        reply_markup = get_admin_finances_keyboard(str(order_id))

        async def _deliver(target_bot: Any) -> None:
            for aid in admin_ids:
                try:
                    await safe_send_message(
                        target_bot,
                        aid,
                        text,
                        reply_markup=reply_markup,
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to send reconciliation alert to admin %s for order %s: %s",
                        aid,
                        order_id,
                        exc,
                    )

        if bot is not None:
            await _deliver(bot)
            return

        bot_token = getattr(settings, "BOT_TOKEN", None)
        if not bot_token:
            logger.warning(
                "Cannot send reconciliation admin alert for order %s: missing BOT_TOKEN",
                order_id,
            )
            return
        from aiogram import Bot

        async with Bot(token=bot_token) as alert_bot:
            await _deliver(alert_bot)
    except Exception as exc:
        logger.warning(
            "Failed to prepare reconciliation admin alert for order %s: %s",
            order_id,
            exc,
        )


async def _send_reconciliation_refund_alert(
    refund_alert_info: dict, *, bot: Any = None
) -> None:
    """Deliver a rich refund alert from background reconciliation via Bot."""
    try:
        from services.workers.credit_notifications import send_rich_refund_admin_alert

        if bot is not None:
            await send_rich_refund_admin_alert(
                bot,
                refund_alert_info=refund_alert_info,
                request_id="reconcile-refund",
            )
            return
        from aiogram import Bot
        from config.settings import get_settings

        bot_token = getattr(get_settings(), "BOT_TOKEN", None)
        if not bot_token:
            return
        async with Bot(token=bot_token) as alert_bot:
            await send_rich_refund_admin_alert(
                alert_bot,
                refund_alert_info=refund_alert_info,
                request_id="reconcile-refund",
            )
    except Exception as exc:
        logger.warning("Failed to send reconciliation refund alert: %s", exc)


async def _reconcile_stale_pending_orders(*, bot: Any = None) -> None:
    """Safety net: reconcile pending orders whose webhooks were dropped or missed.

    Decoupled transaction & network boundary:
    1. Read candidate order identifiers in a fast query without holding database locks.
    2. Query external gateway HTTP outside DB transactions.
    3. Settle, record refund, or cancel each order in its own isolated transaction boundary.
    4. Expire orphaned/ancient pending orders (> 24 hours old or > 30 min without external_id).
    """
    from integrations.payment_gateways.factory import get_payment_gateway
    from services.order_notifications import build_refund_alert_info_from_order
    from services.order_service import OrderService, acquire_user_account_lock

    now = now_utc()
    window_start = now - timedelta(hours=24)
    stale_threshold = now - timedelta(minutes=3)

    # 1. Fetch candidate order tuples in a fast read query (no lock held during external HTTP)
    candidates: list[tuple[Any, int | None, str, str]] = []
    try:
        cached_ids = list(_pending_order_backoff_cache.keys())
        async with session_scope() as session:
            stmt = (
                select(Order.id, Order.user_id, Order.external_id, Order.payment_method)
                .where(
                    Order.status == "pending",
                    Order.external_id.is_not(None),
                    Order.external_id != "",
                    Order.created_at >= window_start,
                    Order.created_at <= stale_threshold,
                    func.coalesce(Order.metadata_["underpaid"].astext, "") != "true",
                    func.coalesce(Order.metadata_["requires_manual_review"].astext, "") != "true",
                )
            )
            if cached_ids:
                stmt = stmt.where(Order.id.notin_(cached_ids))
            stmt = stmt.order_by(Order.created_at.asc()).limit(20)
            res = await session.execute(stmt)
            candidates = [
                (row[0], row[1], row[2], row[3])
                for row in res.all()
                if row[0] not in _pending_order_backoff_cache
            ]
    except Exception as exc:
        logger.error("Failed to query stale pending order candidates: %s", exc)
        return

    # 2. Check each candidate with the payment gateway outside DB transactions,
    # then settle/cancel in an isolated transaction per order.
    for order_id, user_id, external_id, payment_method in candidates:
        try:
            gateway = get_payment_gateway(payment_method)
            status_res = await gateway.check_payment_status(external_id)
            is_refunded = bool(getattr(status_res, "is_refunded", False))
            is_partial_refund = bool(getattr(status_res, "is_partial_refund", False))
            mismatch_reason = getattr(status_res, "mismatch_reason", None)
            any_refund = is_refunded or is_partial_refund
            needs_mismatch_review = (not any_refund) and bool(mismatch_reason)

            if not (status_res.is_paid or status_res.is_canceled or any_refund or needs_mismatch_review):
                _pending_order_backoff_cache[order_id] = time.monotonic()
                if status_res.status_str == "not_found":
                    logger.warning(
                        "Reconciliation payment not found in gateway for order %s (external_id=%s)",
                        order_id,
                        external_id,
                    )
                continue

            alert_payload: tuple[Any, int | None, Any, str, str | None] | None = None
            refund_alert_info: dict | None = None
            # Isolated transaction for this specific order (canonical lock order: advisory -> User -> Order)
            async with session_scope() as order_session:
                if user_id is not None:
                    await acquire_user_account_lock(order_session, user_id)
                    await order_session.scalar(
                        select(User.id).where(User.id == user_id).with_for_update()
                    )
                order = await order_session.scalar(
                    select(Order).where(Order.id == order_id).with_for_update()
                )
                if not order or order.status != "pending":
                    continue
                if isinstance(order.metadata_, dict) and (
                    order.metadata_.get("underpaid") or order.metadata_.get("requires_manual_review")
                ):
                    _pending_order_backoff_cache[order_id] = time.monotonic()
                    continue

                apply_res = await OrderService.apply_gateway_status(
                    order_session,
                    order,
                    status_res,
                    external_id=external_id,
                    source="reconciliation",
                )
                target_order = apply_res.order
                if apply_res.refund_alert_needed:
                    refund_alert_info = build_refund_alert_info_from_order(
                        target_order, fallback_payment_id=external_id
                    )
                    _pending_order_backoff_cache.pop(order_id, None)
                else:
                    if apply_res.manual_review_alert is not None:
                        alert_payload = (
                            apply_res.manual_review_alert["order_id"],
                            apply_res.manual_review_alert["user_id"],
                            apply_res.manual_review_alert["amount_rub"],
                            str(apply_res.manual_review_alert["mismatch"]),
                            external_id,
                        )
                    if target_order.status == "paid":
                        _pending_order_backoff_cache.pop(order_id, None)
                        logger.info(
                            "Reconciliation settled stale pending order %s (amount=%s rub)",
                            target_order.id,
                            target_order.amount_rub,
                        )
                    elif (
                        (apply_res.manual_review_alert is not None and target_order.status == "pending")
                        or status_res.is_paid
                    ):
                        _pending_order_backoff_cache[order_id] = time.monotonic()
                    elif status_res.is_canceled:
                        _pending_order_backoff_cache.pop(order_id, None)
                        logger.info(
                            "Reconciliation canceled stale pending order %s (reason=%s)",
                            target_order.id,
                            status_res.cancellation_reason,
                        )

            if refund_alert_info is not None:
                await _send_reconciliation_refund_alert(refund_alert_info, bot=bot)
            elif alert_payload is not None:
                await _send_reconciliation_admin_alert(*alert_payload, bot=bot)
        except Exception as exc:
            _pending_order_backoff_cache[order_id] = time.monotonic()
            logger.warning(
                "Reconciliation check failed for order %s: %s",
                order_id,
                exc,
            )

    # 3. Expire orphaned pending orders without external_id (> 30 min old)
    # and ancient pending orders (> 24 hours old) after checking gateway if external_id exists.
    try:
        ambiguous_threshold = now - timedelta(minutes=30)
        async with session_scope() as session:
            expired_stmt = (
                select(Order.id, Order.user_id, Order.external_id, Order.payment_method)
                .where(
                    Order.status == "pending",
                    or_(
                        Order.created_at < window_start,
                        and_(
                            or_(Order.external_id.is_(None), Order.external_id == ""),
                            Order.created_at < ambiguous_threshold,
                        ),
                    ),
                    func.coalesce(Order.metadata_["underpaid"].astext, "") != "true",
                    func.coalesce(Order.metadata_["requires_manual_review"].astext, "") != "true",
                )
                .order_by(Order.created_at.asc())
                .limit(50)
            )
            expired_candidates = [
                (row[0], row[1], row[2], row[3])
                for row in (await session.execute(expired_stmt)).all()
            ]

        for exp_id, exp_user_id, exp_ext_id, exp_pm in expired_candidates:
            exp_status_res = None
            if exp_ext_id:
                try:
                    gateway = get_payment_gateway(exp_pm)
                    exp_status_res = await gateway.check_payment_status(exp_ext_id)
                    if getattr(exp_status_res, "is_temporary_error", False):
                        logger.warning(
                            "Gateway temporary error before expiry for order %s (status=%s); skipping expiry",
                            exp_id,
                            getattr(exp_status_res, "status_str", "error"),
                        )
                        continue
                except Exception as gw_exc:
                    logger.warning(
                        "Gateway check before expiry failed for order %s: %s; skipping expiry",
                        exp_id,
                        gw_exc,
                    )
                    continue

            exp_alert_payload: tuple[Any, int | None, Any, str, str | None] | None = None
            exp_refund_alert: dict | None = None
            async with session_scope() as order_session:
                if exp_user_id is not None:
                    await acquire_user_account_lock(order_session, exp_user_id)
                    await order_session.scalar(
                        select(User.id).where(User.id == exp_user_id).with_for_update()
                    )
                exp_order = await order_session.scalar(
                    select(Order).where(Order.id == exp_id).with_for_update(skip_locked=True)
                )
                if not exp_order or exp_order.status != "pending":
                    continue
                if isinstance(exp_order.metadata_, dict) and (
                    exp_order.metadata_.get("underpaid") or exp_order.metadata_.get("requires_manual_review")
                ):
                    continue
                fallback_reason = (
                    "ambiguous_creation_timeout" if not exp_order.external_id else "order_expired_24h"
                )
                apply_res = await OrderService.apply_gateway_status(
                    order_session,
                    exp_order,
                    exp_status_res,
                    external_id=exp_ext_id,
                    source="reconciliation_expiry",
                    fallback_cancel_reason=fallback_reason,
                )
                if apply_res.refund_alert_needed:
                    exp_refund_alert = build_refund_alert_info_from_order(
                        apply_res.order, fallback_payment_id=exp_ext_id
                    )
                elif apply_res.manual_review_alert is not None:
                    exp_alert_payload = (
                        apply_res.manual_review_alert["order_id"],
                        apply_res.manual_review_alert["user_id"],
                        apply_res.manual_review_alert["amount_rub"],
                        str(apply_res.manual_review_alert["mismatch"]),
                        exp_ext_id,
                    )

            if exp_refund_alert is not None:
                await _send_reconciliation_refund_alert(exp_refund_alert, bot=bot)
            elif exp_alert_payload is not None:
                await _send_reconciliation_admin_alert(*exp_alert_payload, bot=bot)
    except Exception as exc:
        logger.error("Error expiring ancient pending orders: %s", exc)

