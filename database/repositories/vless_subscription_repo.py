"""Transactional repository for standard VLESS subscriptions and INCY HWID tracking."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import logging
import secrets
import uuid

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from database.models import User, VlessSubscription
from utils.datetime_helpers import now_utc

logger = logging.getLogger(__name__)


async def get_or_create_subscription(
    session: AsyncSession,
    user_id: int,
) -> VlessSubscription:
    """Fetch existing VlessSubscription or create new unique credentials for user."""
    stmt = select(VlessSubscription).where(VlessSubscription.user_id == user_id)
    sub = await session.scalar(stmt)
    if isinstance(sub, VlessSubscription):
        return sub

    token = secrets.token_urlsafe(32)
    client_uuid = str(uuid.uuid4())
    sub = VlessSubscription(
        user_id=user_id,
        token=token,
        uuid=client_uuid,
        is_active=False,
        version=1,
        pending_revoked_uuids=[],
        node_traffic_snapshots={"_fresh": True},
    )
    try:
        async with session.begin_nested():
            session.add(sub)
            await session.flush()
        return sub
    except IntegrityError:
        # Concurrent creation race: existing row won the race
        existing = await session.scalar(stmt)
        if isinstance(existing, VlessSubscription):
            return existing
        raise


async def get_subscription_by_token(
    session: AsyncSession,
    token: str,
) -> VlessSubscription | None:
    """Fetch VlessSubscription by public token."""
    if not token or len(token) < 16:
        return None
    stmt = select(VlessSubscription).where(VlessSubscription.token == token)
    val = await session.scalar(stmt)
    return val if isinstance(val, VlessSubscription) else None


async def get_subscription_by_user_id(
    session: AsyncSession,
    user_id: int,
) -> VlessSubscription | None:
    """Fetch VlessSubscription by internal user_id."""
    stmt = select(VlessSubscription).where(VlessSubscription.user_id == user_id)
    val = await session.scalar(stmt)
    return val if isinstance(val, VlessSubscription) else None


async def lock_subscription_with_user(
    session: AsyncSession,
    subscription_id: int,
) -> VlessSubscription | None:
    """Lock User FIRST, then VlessSubscription SECOND (canonical lock hierarchy)."""
    with session.no_autoflush:
        row = (
            await session.execute(
                select(VlessSubscription.id, VlessSubscription.user_id).where(
                    VlessSubscription.id == subscription_id
                )
            )
        ).first()
        if row is None:
            return None
        if row.user_id is not None:
            await session.execute(
                select(User.id).where(User.id == row.user_id).with_for_update()
            )
        return await session.scalar(
            select(VlessSubscription)
            .where(VlessSubscription.id == subscription_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )


async def reset_hwids(
    session: AsyncSession,
    subscription_id: int,
) -> tuple[str | None, str | None]:
    """Increment monotonic version and rotate client UUID to revoke access on old devices.

    Returns:
        tuple[old_uuid, new_uuid] or (None, None) if subscription not found.
    """
    sub = await lock_subscription_with_user(session, subscription_id)
    if isinstance(sub, VlessSubscription):
        old_uuid = sub.uuid
        new_uuid = str(uuid.uuid4())
        sub.uuid = new_uuid
        sub.version = (getattr(sub, "version", 1) or 1) + 1
        sub.node_traffic_snapshots = {"_fresh": True}
        pending = list(getattr(sub, "pending_revoked_uuids", None) or [])
        if old_uuid and old_uuid not in pending:
            pending.append(old_uuid)
        sub.pending_revoked_uuids = pending
        await session.flush()
        return old_uuid, new_uuid
    return None, None


async def rotate_token(
    session: AsyncSession,
    subscription_id: int,
    *,
    reset_hwids: bool = True,
) -> tuple[str, str | None, str | None]:
    """Atomically regenerates the VLESS subscription token, increments version, rotates UUID, and records old UUID for durable revocation.

    Returns:
        tuple[new_token, old_uuid, new_uuid]
    """
    sub = await lock_subscription_with_user(session, subscription_id)
    if not isinstance(sub, VlessSubscription):
        raise ValueError(f"VlessSubscription {subscription_id} not found")

    token = secrets.token_urlsafe(32)
    old_uuid: str | None = None
    new_uuid: str | None = None
    sub.token = token
    if reset_hwids:
        old_uuid = sub.uuid
        new_uuid = str(uuid.uuid4())
        sub.uuid = new_uuid
        sub.version = (getattr(sub, "version", 1) or 1) + 1
        sub.node_traffic_snapshots = {"_fresh": True}
        pending = list(getattr(sub, "pending_revoked_uuids", None) or [])
        if old_uuid and old_uuid not in pending:
            pending.append(old_uuid)
        sub.pending_revoked_uuids = pending
    await session.flush()
    return token, old_uuid, new_uuid


async def add_pending_revocation_uuids(
    session: AsyncSession,
    subscription_id: int,
    uuids: list[str],
) -> VlessSubscription | None:
    """Adds a list of revoked UUIDs to pending_revoked_uuids under row lock."""
    if not uuids:
        return None
    sub = await lock_subscription_with_user(session, subscription_id)
    if isinstance(sub, VlessSubscription):
        pending = list(getattr(sub, "pending_revoked_uuids", None) or [])
        added = False
        for u in uuids:
            if u and u not in pending:
                pending.append(u)
                added = True
        if added:
            sub.pending_revoked_uuids = pending
            sub.version = (getattr(sub, "version", 1) or 1) + 1
            await session.flush()
    return sub


async def pop_pending_revoked_uuid(
    session: AsyncSession,
    subscription_id: int,
    uuid_to_remove: str,
) -> None:
    """Removes a successfully deprovisioned UUID from pending_revoked_uuids under row lock."""
    sub = await lock_subscription_with_user(session, subscription_id)
    if isinstance(sub, VlessSubscription) and sub.pending_revoked_uuids:
        sub.pending_revoked_uuids = [u for u in sub.pending_revoked_uuids if u != uuid_to_remove]
        await session.flush()


async def get_subscriptions_with_pending_revocations(
    session: AsyncSession,
    limit: int = 50,
) -> list[VlessSubscription]:
    """Find subscriptions having pending revoked UUIDs requiring retry."""
    stmt = (
        select(VlessSubscription)
        .where(
            VlessSubscription.pending_revoked_uuids.is_not(None),
            func.jsonb_array_length(VlessSubscription.pending_revoked_uuids) > 0,
        )
        .order_by(VlessSubscription.updated_at.asc(), VlessSubscription.id.asc())
        .limit(limit)
    )
    res = await session.scalars(stmt)
    return list(res.all())


async def bump_subscription_version(
    session: AsyncSession,
    subscription_id: int,
    *,
    min_version: int | None = None,
) -> VlessSubscription | None:
    """Atomically bump subscription version under row lock (optionally to at least min_version)."""
    sub = await lock_subscription_with_user(session, subscription_id)
    if sub:
        next_version = (sub.version or 1) + 1
        if min_version is not None and min_version > next_version:
            next_version = int(min_version)
        sub.version = next_version
        await session.flush()
    return sub


async def record_vless_traffic_atomic(
    session: AsyncSession,
    subscription_id: int,
    server_id: int,
    node_epoch: str,
    raw_uplink: int,
    raw_downlink: int,
    *,
    client_uuid: str | None = None,
    expected_uuid: str | None = None,
    now: datetime | None = None,
) -> tuple[int, int, int]:
    """Atomically record and calculate monotonic traffic deltas for a VLESS subscription on a specific server node.

    Locks User FIRST, then VlessSubscription SECOND (canonical hierarchy: User -> Subscription).
    Updates vless_subscriptions.traffic_down/up, node_traffic_snapshots,
    and updates User.total_traffic_bytes and User.monthly_vless_bytes with monthly cycle rotation.

    Returns:
        tuple[total_delta, delta_down, delta_up]
    """
    now = now or now_utc()
    str_server_id = str(server_id)
    str_epoch = str(node_epoch)

    sub = await lock_subscription_with_user(session, subscription_id)
    if not sub:
        return 0, 0, 0

    if expected_uuid and sub.uuid != expected_uuid and client_uuid != expected_uuid:
        return 0, 0, 0

    snap_key = f"{str_server_id}:{client_uuid}" if client_uuid else str_server_id
    snapshots = dict(sub.node_traffic_snapshots or {})
    prev_snap = snapshots.get(snap_key) or (snapshots.get(str_server_id) if not client_uuid else None)

    prev_epoch = prev_snap.get("epoch") if isinstance(prev_snap, dict) else None
    prev_up = int(prev_snap.get("up", 0)) if isinstance(prev_snap, dict) else 0
    prev_down = int(prev_snap.get("down", 0)) if isinstance(prev_snap, dict) else 0

    current_up = max(0, int(raw_uplink or 0))
    current_down = max(0, int(raw_downlink or 0))

    if snap_key not in snapshots:
        has_prior_snapshots = any(k != "_fresh" for k in snapshots)
        has_zero_usage = (sub.traffic_up or 0) + (sub.traffic_down or 0) == 0
        if snapshots.get("_fresh") or has_prior_snapshots or has_zero_usage:
            delta_up = current_up
            delta_down = current_down
        else:
            delta_up = 0
            delta_down = 0
    elif prev_epoch != str_epoch:
        delta_up = current_up
        delta_down = current_down
    else:
        delta_up = (current_up - prev_up) if current_up >= prev_up else current_up
        delta_down = (current_down - prev_down) if current_down >= prev_down else current_down

    delta_up = max(0, delta_up)
    delta_down = max(0, delta_down)
    total_delta = delta_up + delta_down

    if (
        total_delta > 0
        or prev_epoch != str_epoch
        or prev_up != current_up
        or prev_down != current_down
        or snap_key not in snapshots
    ):
        sub.traffic_up = (sub.traffic_up or 0) + delta_up
        sub.traffic_down = (sub.traffic_down or 0) + delta_down
        snapshots.pop("_fresh", None)
        snapshots[snap_key] = {
            "epoch": str_epoch,
            "up": current_up,
            "down": current_down,
            "updated_at": int(now.timestamp()),
        }
        sub.node_traffic_snapshots = snapshots
        flag_modified(sub, "node_traffic_snapshots")

        if total_delta > 0 and sub.user_id:
            current_cycle = now.strftime("%Y-%m")
            await session.execute(
                update(User)
                .where(User.id == sub.user_id)
                .values(
                    total_traffic_bytes=User.total_traffic_bytes + total_delta,
                    monthly_vless_bytes=case(
                        (User.traffic_cycle > current_cycle, User.monthly_vless_bytes),
                        (User.traffic_cycle == current_cycle, func.coalesce(User.monthly_vless_bytes, 0) + total_delta),
                        else_=total_delta,
                    ),
                    monthly_wi_bytes=case(
                        (User.traffic_cycle > current_cycle, User.monthly_wi_bytes),
                        (User.traffic_cycle == current_cycle, func.coalesce(User.monthly_wi_bytes, 0)),
                        else_=0,
                    ),
                    traffic_cycle=case(
                        (User.traffic_cycle > current_cycle, User.traffic_cycle),
                        else_=current_cycle,
                    ),
                )
            )
            if client_uuid:
                from database.repositories import user_devices_repo

                await user_devices_repo.record_device_traffic_delta(
                    session,
                    sub.user_id,
                    client_uuid,
                    current_cycle=current_cycle,
                    std_delta=total_delta,
                )
        await session.flush()

    return total_delta, delta_down, delta_up


async def clear_active_pending_revocations(
    session: AsyncSession,
    sub: VlessSubscription,
) -> None:
    """Remove sub.uuid and assigned Standard device UUIDs from pending_revoked_uuids."""
    pending = list(getattr(sub, "pending_revoked_uuids", None) or [])
    if not pending:
        return
    live_uuids: set[str] = set()
    if getattr(sub, "uuid", None):
        live_uuids.add(str(sub.uuid).strip().lower())
    if getattr(sub, "user_id", None) is not None:
        from database.repositories import user_devices_repo

        dev_limit = max(0, int(getattr(sub, "device_limit", 0) or 0))
        assigned_by_user, _ = await user_devices_repo.partition_std_device_uuids_by_users(
            session, {int(sub.user_id): dev_limit}
        )
        live_uuids.update(assigned_by_user.get(int(sub.user_id), []))
    if not live_uuids:
        return
    new_pending = [u for u in pending if str(u).strip().lower() not in live_uuids]
    if len(new_pending) != len(pending):
        sub.pending_revoked_uuids = new_pending
        flag_modified(sub, "pending_revoked_uuids")
        await session.flush()


async def collect_displaced_std_device_uuids(
    session: AsyncSession,
    user_id: int,
    new_device_limit: int,
) -> list[str]:
    """Return Standard-eligible device UUIDs displaced beyond new_device_limit."""
    from database.repositories import user_devices_repo

    keep_limit = max(0, int(new_device_limit))
    uid_int = int(user_id)
    _, displaced_by_user = await user_devices_repo.partition_std_device_uuids_by_users(
        session, {uid_int: keep_limit}
    )
    return displaced_by_user.get(uid_int, [])


async def apply_due_standard_downgrades(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    on_user_downgraded: Callable[[int, AsyncSession], object] | None = None,
) -> int:
    """Apply deferred Standard downgrades whose pending_from timestamp has arrived."""
    from config.constants import STANDARD_MAX_DEVICES, STANDARD_MIN_DEVICES
    from database.connection import savepoint
    from database.repositories.account_ledger_repo import acquire_user_account_lock

    ref_now = now or now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    candidate_rows = (
        await session.execute(
            select(VlessSubscription.id, VlessSubscription.user_id)
            .where(
                VlessSubscription.pending_device_limit.is_not(None),
                VlessSubscription.pending_from.is_not(None),
                VlessSubscription.pending_from <= ref_now,
            )
            .order_by(VlessSubscription.id.asc())
        )
    ).all()
    applied = 0
    for sub_id, uid in candidate_rows:
        try:
            async with savepoint(session):
                if uid is not None:
                    await acquire_user_account_lock(session, uid)
                    locked_uid = await session.scalar(
                        select(User.id)
                        .where(User.id == uid)
                        .with_for_update(skip_locked=True)
                    )
                    if locked_uid is None:
                        continue
                sub = await session.scalar(
                    select(VlessSubscription)
                    .where(
                        VlessSubscription.id == sub_id,
                        VlessSubscription.pending_device_limit.is_not(None),
                        VlessSubscription.pending_from.is_not(None),
                        VlessSubscription.pending_from <= ref_now,
                    )
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
                if sub is None:
                    continue
                target = max(
                    STANDARD_MIN_DEVICES,
                    min(STANDARD_MAX_DEVICES, int(sub.pending_device_limit)),
                )
                prev_limit = int(sub.device_limit or 0)
                sub.device_limit = target
                sub.pending_device_limit = None
                sub.pending_from = None
                if prev_limit > target:
                    displaced_uuids = await collect_displaced_std_device_uuids(
                        session, sub.user_id, target
                    )
                    if displaced_uuids:
                        pending = list(getattr(sub, "pending_revoked_uuids", None) or [])
                        changed = False
                        for u in displaced_uuids:
                            if u and u not in pending:
                                pending.append(u)
                                changed = True
                        if changed:
                            sub.pending_revoked_uuids = pending
                            flag_modified(sub, "pending_revoked_uuids")
                    sub.version = (sub.version or 1) + 1
                    if on_user_downgraded is not None:
                        on_user_downgraded(sub.user_id, session=session)
                await session.flush()
                applied += 1
        except Exception as exc:
            logger.warning(
                "Failed to apply scheduled Standard downgrade for sub_id=%s (user_id=%s): %s",
                sub_id,
                uid,
                exc,
            )
    return applied




