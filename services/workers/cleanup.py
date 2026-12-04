import asyncio
import contextlib
import logging
import os
import time
import uuid
from datetime import timedelta
from typing import Any

from cachetools import TTLCache
from sqlalchemy import and_, delete, or_, select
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

CLEANUP_START_DELAY = 60.0
CLEANUP_LOOP_INTERVAL = 3600.0
VLESS_RECONCILE_INTERVAL = 120.0
VLESS_INVENTORY_DRIFT_INTERVAL = 600.0
VLESS_INVENTORY_DRIFT_FAIL_BACKOFF = 120.0
RECONCILE_LOOP_INTERVAL = 60.0
OLD_RECORDS_INTERVAL = 86400.0

AUDIT_LOG_RETENTION_DAYS = 180
WEBHOOK_INBOX_RETENTION_DAYS = 30

_last_vless_reconcile: float | None = None
_last_old_cleanup: float = 0.0
_last_vless_inventory_sweep_by_server: dict[int, float] = {}
_vless_inventory_fail_backoff: dict[int, float] = {}
_pending_order_backoff_cache: TTLCache[Any, float] = TTLCache(maxsize=2000, ttl=300.0)
_pending_webhook_backoff_cache: TTLCache[Any, float] = TTLCache(maxsize=2000, ttl=300.0)


async def cleanup_expired_subscriptions_loop(
    shutdown_event: asyncio.Event | None = None,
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
            if _last_vless_reconcile is None or (now - _last_vless_reconcile) >= VLESS_RECONCILE_INTERVAL:
                await _cleanup_expired_vless_network_grace()
                await _sweep_vless_pending_revocations()
                await _reconcile_vless_inventory_drift()
                await _apply_due_white_internet_downgrades()
                await _apply_due_standard_downgrades()
                _last_vless_reconcile = now

            await _reconcile_stale_pending_orders()
            await _retry_pending_webhooks()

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
    from database.repositories import vless_subscription_repo

    try:
        async with session_scope() as session:
            applied = await vless_subscription_repo.apply_due_standard_downgrades(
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
        std_limit = max(
            1,
            int(
                getattr(sub, "device_limit", None)
                or getattr(user, "max_devices", None)
                or 2
            ),
        )
        for cl_uuid in user_devices_map.get(user.id, [])[:std_limit]:
            clean_u = cl_uuid.strip().lower()
            if not clean_u:
                continue
            expected.add(clean_u)
            try:
                base_u = uuid.UUID(clean_u)
                for lc in loc_codes:
                    expected.add(str(uuid.uuid5(base_u, lc)).lower())
            except Exception:
                pass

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
) -> int:
    """Deprovision orphaned Standard (:std) UUIDs on a single ru_hub with safe minimal monotonic versions."""
    from services.xray_node_client import SyncResult, is_node_wide_batch_failure

    version_by_uuid: dict[str, int] = {
        u: (inv_versions_by_uuid[u] + 1) if inv_versions_by_uuid.get(u, 0) > 0 else 2
        for u in stale_uuids
    }
    batch_payload: list[dict[str, Any]] = []
    for u in stale_uuids:
        item: dict[str, Any] = {
            "uuid": u,
            "is_active": False,
            "desired_state": "disabled",
            "version": version_by_uuid[u],
            "service": "vless",
        }
        if node_epoch:
            item["expected_node_epoch"] = node_epoch
        batch_payload.append(item)

    batch_supported, batch_succeeded, batch_failed = await client.batch_sync_clients(
        api_url, api_key, batch_payload
    )
    deprovisioned = 0
    if batch_supported:
        deprovisioned += len(batch_succeeded)
        if batch_failed and not batch_succeeded and is_node_wide_batch_failure(batch_failed):
            logger.warning(
                "Aborting Standard (:std) orphaned UUID cleanup on server %d due to node-wide batch failure: %s",
                server_id,
                next(iter(batch_failed.values())),
            )
            return deprovisioned
        fallback_stale = [u for u in stale_uuids if u in batch_failed]
    else:
        fallback_stale = list(stale_uuids)

    for stale_uuid in fallback_stale:
        send_ver = version_by_uuid.get(stale_uuid, 2)
        try:
            resp = await client.sync_client(
                api_url,
                api_key,
                stale_uuid,
                is_active=False,
                version=send_ver,
                expected_node_epoch=node_epoch,
                service="vless",
            )
            res = resp.result if hasattr(resp, "result") else resp[0]
            if res == SyncResult.FENCED:
                break
            if res == SyncResult.ALREADY_NEWER:
                raw_data = getattr(resp, "raw_data", None) or {}
                if raw_data.get("state") == "disabled" and raw_data.get("all_inbounds_verified") is True:
                    res = SyncResult.APPLIED
                else:
                    raw_v = raw_data.get("version")
                    retry_ver = max(send_ver, int(raw_v) if isinstance(raw_v, int) else send_ver) + 1
                    retry_resp = await client.sync_client(
                        api_url,
                        api_key,
                        stale_uuid,
                        is_active=False,
                        version=retry_ver,
                        expected_node_epoch=node_epoch,
                        service="vless",
                    )
                    res = retry_resp.result if hasattr(retry_resp, "result") else retry_resp[0]
                    if res == SyncResult.FENCED:
                        break
            if res == SyncResult.APPLIED:
                deprovisioned += 1
        except Exception as exc:
            logger.warning(
                "Failed deprovisioning orphaned Standard UUID %s*** on server %d: %s",
                stale_uuid[:8],
                server_id,
                exc,
            )

    return deprovisioned


async def _reconcile_vless_inventory_drift() -> int:
    """Periodically reconcile Standard (:std) Xray inventory on active ru_hubs and deprovision orphaned UUIDs.

    Fail-closed on DB or node API errors; strictly scoped to service='vless' (never touches white_internet).
    """
    from services.vless_subscription_service import VlessSubscriptionService
    from services.xray_node_client import XrayNodeClient

    try:
        async with session_scope() as session:
            servers = await VlessSubscriptionService.get_configured_vless_servers(session)
            targets = VlessSubscriptionService._extract_node_targets(servers)
    except Exception as exc:
        logger.warning("Standard inventory drift check aborted (failed to load servers): %s", exc)
        return 0

    if not targets:
        return 0

    active_server_ids = {t[0] for t in targets}
    for sid in list(_last_vless_inventory_sweep_by_server):
        if sid not in active_server_ids:
            _last_vless_inventory_sweep_by_server.pop(sid, None)
    for sid in list(_vless_inventory_fail_backoff):
        if sid not in active_server_ids:
            _vless_inventory_fail_backoff.pop(sid, None)

    now_mono = time.monotonic()
    due_targets: list[tuple[int, str, str]] = []
    for srv_id, api_url, api_key in targets:
        backoff_until = _vless_inventory_fail_backoff.get(srv_id, 0.0)
        if now_mono < backoff_until:
            continue
        last_ok = _last_vless_inventory_sweep_by_server.get(srv_id)
        if last_ok is None or (now_mono - last_ok) >= VLESS_INVENTORY_DRIFT_INTERVAL:
            due_targets.append((srv_id, api_url, api_key))

    if not due_targets:
        return 0

    try:
        expected_active_uuids = await _collect_expected_active_std_uuids()
    except Exception as exc:
        logger.warning("Standard inventory drift check aborted (DB error): %s", exc)
        return 0

    total_deprovisioned = 0
    async with XrayNodeClient(timeout=15.0, max_retries=1) as client:
        for server_id, api_url, api_key in due_targets:
            try:
                inv_ok, inv_data, inv_err = await client.get_inventory(
                    api_url, api_key, service="vless"
                )
            except Exception as exc:
                logger.debug("Standard inventory drift check skipped for server %d: %s", server_id, exc)
                _vless_inventory_fail_backoff[server_id] = time.monotonic() + VLESS_INVENTORY_DRIFT_FAIL_BACKOFF
                continue

            if not inv_ok or not isinstance(inv_data, dict) or not isinstance(inv_data.get("inventory"), dict):
                if inv_err:
                    logger.debug("Standard inventory drift check failed on server %d: %s", server_id, inv_err)
                _vless_inventory_fail_backoff[server_id] = time.monotonic() + VLESS_INVENTORY_DRIFT_FAIL_BACKOFF
                continue

            managed_inbounds = inv_data.get("managed_inbounds")
            if managed_inbounds is not None and (
                not isinstance(managed_inbounds, list)
                or not any(_is_vless_inbound_tag(str(t)) for t in managed_inbounds)
                or any(_is_wi_inbound_tag(str(t)) for t in managed_inbounds)
            ):
                logger.warning(
                    "Standard inventory drift check skipped on server %d: unexpected managed_inbounds=%s",
                    server_id,
                    managed_inbounds,
                )
                _vless_inventory_fail_backoff[server_id] = time.monotonic() + VLESS_INVENTORY_DRIFT_FAIL_BACKOFF
                continue

            inventory = inv_data["inventory"]
            node_epoch = inv_data.get("node_epoch")
            node_epoch_str = str(node_epoch).strip() if isinstance(node_epoch, str) and node_epoch.strip() else None

            node_active_uuids: set[str] = set()
            inv_versions_by_uuid: dict[str, int] = {}
            for raw_cid, info in inventory.items():
                if not isinstance(info, dict):
                    continue
                cid = str(raw_cid).strip().lower()
                if not cid:
                    continue
                raw_ver = info.get("version")
                if isinstance(raw_ver, int) and not isinstance(raw_ver, bool):
                    inv_versions_by_uuid[cid] = raw_ver
                if info.get("observed_state") not in ("active", "partial"):
                    continue
                inb_map = info.get("inbounds")
                if isinstance(inb_map, dict) and inb_map:
                    if not any(
                        bool(present) and _is_vless_inbound_tag(str(tag))
                        for tag, present in inb_map.items()
                    ):
                        continue
                node_active_uuids.add(cid)

            candidate_stale = sorted(node_active_uuids - expected_active_uuids)
            if not candidate_stale:
                _last_vless_inventory_sweep_by_server[server_id] = time.monotonic()
                _vless_inventory_fail_backoff.pop(server_id, None)
                continue

            # Re-read DB truth immediately after get_inventory to close TOCTOU races (fail closed on error).
            try:
                fresh_expected = await _collect_expected_active_std_uuids()
            except Exception as exc:
                logger.warning(
                    "Standard inventory drift revocation aborted on server %d (DB re-check error): %s",
                    server_id,
                    exc,
                )
                _vless_inventory_fail_backoff[server_id] = time.monotonic() + VLESS_INVENTORY_DRIFT_FAIL_BACKOFF
                continue

            stale_uuids = [u for u in candidate_stale if u not in fresh_expected]
            if not stale_uuids:
                _last_vless_inventory_sweep_by_server[server_id] = time.monotonic()
                _vless_inventory_fail_backoff.pop(server_id, None)
                continue

            logger.info(
                "Deprovisioning %d orphaned Standard (:std) UUIDs on server %d.",
                len(stale_uuids),
                server_id,
            )
            try:
                total_deprovisioned += await _disable_orphaned_std_uuids_on_server(
                    client,
                    server_id,
                    api_url,
                    api_key,
                    stale_uuids,
                    inv_versions_by_uuid,
                    node_epoch=node_epoch_str,
                )
                _last_vless_inventory_sweep_by_server[server_id] = time.monotonic()
                _vless_inventory_fail_backoff.pop(server_id, None)
            except Exception as exc:
                logger.warning(
                    "Failed deprovisioning orphaned Standard (:std) UUIDs on server %d: %s",
                    server_id,
                    exc,
                )
                _vless_inventory_fail_backoff[server_id] = time.monotonic() + VLESS_INVENTORY_DRIFT_FAIL_BACKOFF

    return total_deprovisioned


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

    if deleted_logs > 0 or webhooks_deleted > 0 or device_events_deleted > 0:
        logger.info(
            "Cleanup: %s old audit logs, %s old webhooks, %s old device events deleted",
            deleted_logs,
            webhooks_deleted,
            device_events_deleted,
        )


async def _retry_pending_webhooks() -> None:
    """Auto-retry pending/retry WebhookInbox rows before escalating stale failures to dead."""
    from bot.handlers.webhook import (
        _dispatch_yookassa_notifications,
        _process_yookassa_payload_in_session,
        _validate_webhook_payload,
    )
    from config.enums import WebhookInboxStatus
    from config.settings import get_settings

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
                event, obj, _provider_obj_id, pay_ext_id = _validate_webhook_payload(raw_payload)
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
                try:
                    status_res = await asyncio.wait_for(
                        gateway.check_payment_status(pay_ext_id),
                        timeout=4.5,
                    )
                except Exception as verify_exc:
                    logger.warning(
                        "[%s] YooKassa API verification failed for %s: %s",
                        request_id,
                        pay_ext_id,
                        verify_exc,
                    )
                    _pending_webhook_backoff_cache[wh_id] = time.monotonic()
                    continue
                if status_res.is_temporary_error or status_res.status_str in (
                    "pending",
                    "waiting_for_capture",
                ):
                    _pending_webhook_backoff_cache[wh_id] = time.monotonic()
                    continue
                verified_refunded = bool(status_res.is_refunded)
                verified_partial_refund = bool(getattr(status_res, "is_partial_refund", False))
                verified_refunded_amount_rub = getattr(status_res, "refunded_amount_rub", None)
                if not (
                    status_res.is_paid
                    or verified_refunded
                    or verified_partial_refund
                ):
                    logger.warning(
                        "[%s] YooKassa API rejected payment.succeeded retry for %s (status=%s); marking dead",
                        request_id,
                        pay_ext_id,
                        status_res.status_str,
                    )
                    async with session_scope() as dead_session:
                        dead_row = await dead_session.get(WebhookInbox, wh_id, with_for_update=True)
                        if dead_row is not None:
                            dead_row.status = WebhookInboxStatus.DEAD.value
                    continue
                if status_res.amount_rub is not None:
                    from decimal import Decimal, InvalidOperation

                    amount_obj = obj.get("amount") or {}
                    raw_amt = amount_obj.get("value") if isinstance(amount_obj, dict) else None
                    raw_cur = amount_obj.get("currency") if isinstance(amount_obj, dict) else None
                    try:
                        payload_amt = Decimal(str(raw_amt)) if raw_amt is not None else None
                    except (InvalidOperation, TypeError, ValueError):
                        payload_amt = None
                    if raw_cur != "RUB" or payload_amt != status_res.amount_rub:
                        logger.warning(
                            "[%s] YooKassa API amount/currency mismatch on retry for %s (payload=%s %s, api=%s); marking dead",
                            request_id,
                            pay_ext_id,
                            raw_amt,
                            raw_cur,
                            status_res.amount_rub,
                        )
                        async with session_scope() as dead_session:
                            dead_row = await dead_session.get(WebhookInbox, wh_id, with_for_update=True)
                            if dead_row is not None:
                                dead_row.status = WebhookInboxStatus.DEAD.value
                        continue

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
                        ) = await _process_yookassa_payload_in_session(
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
                elif order is not None and getattr(order, "_webhook_amount_mismatch", False):
                    row.status = WebhookInboxStatus.DEAD.value
                else:
                    is_old_retry = (
                        prev_status == WebhookInboxStatus.RETRY.value
                        and row.received_at is not None
                        and row.received_at <= dead_age_cutoff
                    )
                    if is_old_retry:
                        row.status = WebhookInboxStatus.DEAD.value
                    else:
                        row.status = WebhookInboxStatus.RETRY.value
                        _pending_webhook_backoff_cache[wh_id] = time.monotonic()
        except Exception as row_exc:
            logger.warning("Failed to auto-retry WebhookInbox id=%s: %s", wh_id, row_exc)
            _pending_webhook_backoff_cache[wh_id] = time.monotonic()

    if notify_contexts:
        settings = get_settings()
        bot_token = getattr(settings, "BOT_TOKEN", None)
        if bot_token:
            from aiogram import Bot

            bot = Bot(token=bot_token)
            try:
                for ctx in notify_contexts:
                    try:
                        await _dispatch_yookassa_notifications(bot, **ctx)
                    except Exception as notify_exc:
                        logger.warning(
                            "Post-retry webhook notification failed (%s): %s",
                            ctx.get("request_id"),
                            notify_exc,
                        )
            finally:
                with contextlib.suppress(Exception):
                    await bot.session.close()


async def _send_reconciliation_admin_alert(
    order_id: Any,
    user_id: int | None,
    amount_rub: Any,
    reason: str,
    external_id: str | None = None,
) -> None:
    """Send a one-time admin alert for a payment mismatch or partial refund."""
    try:
        from aiogram import Bot
        from bot.keyboards.notifications import get_admin_finances_keyboard
        from config.settings import get_settings
        from utils.telegram import safe, safe_send_message

        settings = get_settings()
        admin_ids = getattr(settings, "ADMIN_IDS", None) or []
        bot_token = getattr(settings, "BOT_TOKEN", None)
        if not admin_ids or not bot_token:
            logger.warning(
                "Cannot send reconciliation admin alert for order %s: missing ADMIN_IDS or BOT_TOKEN",
                order_id,
            )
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
        async with Bot(token=bot_token) as alert_bot:
            for aid in admin_ids:
                try:
                    await safe_send_message(
                        alert_bot,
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
    except Exception as exc:
        logger.warning(
            "Failed to prepare reconciliation admin alert for order %s: %s",
            order_id,
            exc,
        )


def _extract_manual_review_alert_after_mark_paid(
    order: Order,
    external_id: str | None,
) -> tuple[Any, int | None, Any, str, str | None] | None:
    """Return one-time admin alert payload if mark_order_paid quarantined the order."""
    from services.order_service import extract_manual_review_alert

    info = extract_manual_review_alert(order)
    if info is None:
        return None
    return (
        info["order_id"],
        info["user_id"],
        info["amount_rub"],
        str(info["mismatch"]),
        external_id,
    )


def _flag_order_manual_review(
    order: Order,
    *,
    reason: str,
    is_partial_refund: bool,
    external_id: str | None,
    extra_meta: dict[str, Any] | None = None,
) -> tuple[Any, int | None, Any, str, str | None] | None:
    """Mark order metadata for manual review and return alert payload once."""
    order_meta = dict(order.metadata_ or {})
    order_meta["requires_manual_review"] = True
    order_meta["payment_mismatch_reason"] = reason
    if is_partial_refund:
        order_meta["is_partial_refund"] = True
    if extra_meta:
        order_meta.update(extra_meta)
    alert_payload: tuple[Any, int | None, Any, str, str | None] | None = None
    if not order_meta.get("mismatch_alert_sent"):
        order_meta["mismatch_alert_sent"] = True
        alert_payload = (order.id, order.user_id, order.amount_rub, reason, external_id)
    order.metadata_ = order_meta
    return alert_payload


async def _send_reconciliation_refund_alert(refund_alert_info: dict) -> None:
    """Deliver a rich refund alert from background reconciliation via Bot."""
    try:
        from aiogram import Bot
        from bot.handlers.webhook import send_rich_refund_admin_alert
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


async def _reconcile_stale_pending_orders() -> None:
    """Safety net: reconcile pending orders whose webhooks were dropped or missed.

    Decoupled transaction & network boundary:
    1. Read candidate order identifiers in a fast query without holding database locks.
    2. Query external gateway HTTP outside DB transactions.
    3. Settle, record refund, or cancel each order in its own isolated transaction boundary.
    4. Expire orphaned/ancient pending orders (> 24 hours old or > 30 min without external_id).
    """
    from bot.handlers.webhook import _build_refund_alert_info_from_order
    from integrations.payment_gateways.factory import get_payment_gateway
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
                select(Order.id, Order.user_id, Order.external_id, Order.payment_method, Order.metadata_)
                .where(
                    Order.status == "pending",
                    Order.external_id.is_not(None),
                    Order.external_id != "",
                    Order.created_at >= window_start,
                    Order.created_at <= stale_threshold,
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
                and not (
                    isinstance(row[4], dict)
                    and (row[4].get("underpaid") or row[4].get("requires_manual_review"))
                )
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
            refunded_amt = getattr(status_res, "refunded_amount_rub", None)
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

                if any_refund:
                    updated_ord, should_alert = await OrderService.record_gateway_refund(
                        order_session,
                        order,
                        refunded_amount_rub=refunded_amt or order.amount_rub,
                        is_partial=is_partial_refund,
                        cumulative_absolute=True,
                        source="reconciliation",
                    )
                    if should_alert:
                        refund_alert_info = _build_refund_alert_info_from_order(
                            updated_ord, fallback_payment_id=external_id
                        )
                    _pending_order_backoff_cache.pop(order_id, None)
                elif needs_mismatch_review:
                    reason_text = str(mismatch_reason or "payment_status_mismatch")
                    alert_payload = _flag_order_manual_review(
                        order,
                        reason=reason_text,
                        is_partial_refund=False,
                        external_id=external_id,
                    )
                    _pending_order_backoff_cache[order_id] = time.monotonic()
                    logger.warning(
                        "Reconciliation flagged pending order %s for manual review (reason=%s)",
                        order.id,
                        reason_text,
                    )
                elif status_res.is_paid:
                    paid_order = await OrderService.mark_order_paid(
                        order_session,
                        order.id,
                        external_id=external_id,
                        paid_amount_rub=status_res.amount_rub,
                    )
                    target_order = paid_order or order
                    alert_payload = _extract_manual_review_alert_after_mark_paid(
                        target_order, external_id
                    )
                    if paid_order and paid_order.status == "paid":
                        _pending_order_backoff_cache.pop(order_id, None)
                        logger.info(
                            "Reconciliation settled stale pending order %s (amount=%s rub)",
                            order.id,
                            order.amount_rub,
                        )
                    else:
                        _pending_order_backoff_cache[order_id] = time.monotonic()
                        logger.info(
                            "Reconciliation deferred stale pending order %s (underpaid or quarantined)",
                            order.id,
                        )
                elif status_res.is_canceled:
                    OrderService.mark_order_canceled(
                        order,
                        reason="gateway_canceled",
                        gateway_reason=status_res.cancellation_reason,
                    )
                    _pending_order_backoff_cache.pop(order_id, None)
                    logger.info(
                        "Reconciliation canceled stale pending order %s (reason=%s)",
                        order.id,
                        status_res.cancellation_reason,
                    )

            if refund_alert_info is not None:
                await _send_reconciliation_refund_alert(refund_alert_info)
            elif alert_payload is not None:
                await _send_reconciliation_admin_alert(*alert_payload)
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
                select(Order.id, Order.user_id, Order.external_id, Order.payment_method, Order.metadata_)
                .where(
                    Order.status == "pending",
                    or_(
                        Order.created_at < window_start,
                        and_(
                            or_(Order.external_id.is_(None), Order.external_id == ""),
                            Order.created_at < ambiguous_threshold,
                        ),
                    ),
                )
                .order_by(Order.created_at.asc())
                .limit(50)
            )
            expired_candidates = [
                (row[0], row[1], row[2], row[3])
                for row in (await session.execute(expired_stmt)).all()
                if not (
                    isinstance(row[4], dict)
                    and (row[4].get("underpaid") or row[4].get("requires_manual_review"))
                )
            ]

        for exp_id, exp_user_id, exp_ext_id, exp_pm in expired_candidates:
            paid_status = None
            refunded_status = None
            manual_review_reason: str | None = None
            if exp_ext_id:
                try:
                    gateway = get_payment_gateway(exp_pm)
                    status_res = await gateway.check_payment_status(exp_ext_id)
                    if getattr(status_res, "is_temporary_error", False):
                        logger.warning(
                            "Gateway temporary error before expiry for order %s (status=%s); skipping expiry",
                            exp_id,
                            getattr(status_res, "status_str", "error"),
                        )
                        continue
                    exp_is_partial = bool(getattr(status_res, "is_partial_refund", False))
                    exp_is_refunded = bool(getattr(status_res, "is_refunded", False))
                    exp_mismatch = getattr(status_res, "mismatch_reason", None)
                    if exp_is_refunded or exp_is_partial:
                        refunded_status = status_res
                    elif exp_mismatch:
                        manual_review_reason = str(exp_mismatch)
                    elif status_res.is_paid:
                        paid_status = status_res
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
                if refunded_status is not None:
                    updated_exp, should_alert = await OrderService.record_gateway_refund(
                        order_session,
                        exp_order,
                        refunded_amount_rub=getattr(refunded_status, "refunded_amount_rub", None)
                        or exp_order.amount_rub,
                        is_partial=bool(getattr(refunded_status, "is_partial_refund", False)),
                        cumulative_absolute=True,
                        source="reconciliation_expiry",
                    )
                    if should_alert:
                        exp_refund_alert = _build_refund_alert_info_from_order(
                            updated_exp, fallback_payment_id=exp_ext_id
                        )
                    logger.info("Reconciliation recorded refund on 24h+ pending order %s", exp_order.id)
                elif manual_review_reason is not None:
                    exp_alert_payload = _flag_order_manual_review(
                        exp_order,
                        reason=manual_review_reason,
                        is_partial_refund=False,
                        external_id=exp_ext_id,
                    )
                    logger.warning(
                        "Reconciliation flagged 24h+ pending order %s for manual review (reason=%s)",
                        exp_order.id,
                        manual_review_reason,
                    )
                elif paid_status is not None:
                    paid_order = await OrderService.mark_order_paid(
                        order_session,
                        exp_order.id,
                        external_id=exp_ext_id,
                        paid_amount_rub=paid_status.amount_rub,
                    )
                    exp_alert_payload = _extract_manual_review_alert_after_mark_paid(
                        paid_order or exp_order, exp_ext_id
                    )
                    if paid_order and paid_order.status == "paid":
                        logger.info("Reconciliation settled 24h+ pending order %s before expiry", exp_order.id)
                    else:
                        logger.warning(
                            "Reconciliation deferred 24h+ pending order %s before expiry (quarantined)",
                            exp_order.id,
                        )
                else:
                    reason = "ambiguous_creation_timeout" if not exp_order.external_id else "order_expired_24h"
                    OrderService.mark_order_canceled(exp_order, reason=reason)
                    logger.info(
                        "Reconciliation expired pending order %s (reason=%s)",
                        exp_order.id,
                        reason,
                    )

            if exp_refund_alert is not None:
                await _send_reconciliation_refund_alert(exp_refund_alert)
            elif exp_alert_payload is not None:
                await _send_reconciliation_admin_alert(*exp_alert_payload)
    except Exception as exc:
        logger.error("Error expiring ancient pending orders: %s", exc)

