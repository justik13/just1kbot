"""Repository helpers for confirmed server_incidents history."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import ServerIncident


async def get_open_incidents(session: AsyncSession) -> list[ServerIncident]:
    stmt = (
        select(ServerIncident)
        .where(ServerIncident.resolved_at.is_(None))
        .order_by(ServerIncident.started_at.desc(), ServerIncident.id.desc())
    )
    return list((await session.scalars(stmt)).all())


async def list_incidents_overlapping(
    session: AsyncSession,
    since_dt: datetime,
    *,
    limit: int | None = 1000,
) -> list[ServerIncident]:
    stmt = (
        select(ServerIncident)
        .where(
            or_(
                ServerIncident.resolved_at.is_(None),
                ServerIncident.resolved_at >= since_dt,
            )
        )
        .order_by(ServerIncident.started_at.desc(), ServerIncident.id.desc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await session.scalars(stmt)).all())


async def list_recent_incidents(
    session: AsyncSession,
    *,
    limit: int = 60,
) -> list[ServerIncident]:
    stmt = (
        select(ServerIncident)
        .order_by(ServerIncident.started_at.desc(), ServerIncident.id.desc())
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())


async def insert_open_incident(
    session: AsyncSession,
    *,
    incident_key: str,
    server_id: int | None,
    related_server_id: int | None,
    server_role: str,
    country_code: str,
    server_name_snapshot: str,
    scope: str,
    severity: str,
    cause: str,
    started_at: datetime,
) -> bool:
    """Insert an open incident idempotently; returns True if a row was inserted."""
    stmt = (
        pg_insert(ServerIncident)
        .values(
            incident_key=incident_key[:80],
            server_id=server_id,
            related_server_id=related_server_id,
            server_role=server_role[:30],
            country_code=country_code[:4],
            server_name_snapshot=server_name_snapshot[:255],
            scope=scope,
            severity=severity,
            cause=cause[:255],
            started_at=started_at,
            resolved_at=None,
        )
        .on_conflict_do_nothing(
            index_elements=["incident_key"],
            index_where=ServerIncident.resolved_at.is_(None),
        )
    )
    res = await session.execute(stmt)
    return bool(res.rowcount and res.rowcount > 0)


async def resolve_incidents(
    session: AsyncSession,
    incident_ids: list[int],
    resolved_at: datetime,
) -> int:
    if not incident_ids:
        return 0
    stmt = (
        update(ServerIncident)
        .where(
            ServerIncident.id.in_(incident_ids),
            ServerIncident.resolved_at.is_(None),
        )
        .values(resolved_at=resolved_at)
    )
    res = await session.execute(stmt)
    return int(res.rowcount or 0)


async def prune_resolved_incidents(
    session: AsyncSession,
    older_than_dt: datetime,
) -> int:
    stmt = delete(ServerIncident).where(
        ServerIncident.resolved_at.is_not(None),
        ServerIncident.resolved_at < older_than_dt,
    )
    res = await session.execute(stmt)
    return int(res.rowcount or 0)


def serialize_incident_admin(row: ServerIncident, *, now_dt: datetime) -> dict[str, Any]:
    end_dt = row.resolved_at or now_dt
    dur_sec = max(0, int((end_dt - row.started_at).total_seconds()))
    return {
        "id": row.id,
        "server_id": row.server_id,
        "related_server_id": row.related_server_id,
        "server_name": row.server_name_snapshot or f"Server #{row.server_id or '?'}",
        "server_role": row.server_role,
        "country_code": row.country_code,
        "scope": row.scope,
        "severity": row.severity,
        "cause": row.cause,
        "started_at": row.started_at.isoformat(),
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        "duration_sec": dur_sec,
        "active": row.resolved_at is None,
    }
