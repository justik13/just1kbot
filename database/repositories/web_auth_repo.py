from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, or_, select, update

from sqlalchemy.ext.asyncio import AsyncSession

from database.models import User, WebAuthToken, WebSession


async def create_auth_token(
    session: AsyncSession,
    *,
    user_id: int,
    token_hash: str,
    expires_at: datetime,
    now: datetime,
    max_active_per_user: int = 5,
) -> WebAuthToken:
    await session.execute(
        delete(WebAuthToken).where(
            WebAuthToken.user_id == user_id,
            or_(
                WebAuthToken.expires_at <= now,
                WebAuthToken.used_at.is_not(None),
            ),
        )
    )

    ids = list(
        (
            await session.execute(
                select(WebAuthToken.id)
                .where(
                    WebAuthToken.user_id == user_id,
                    WebAuthToken.used_at.is_(None),
                    WebAuthToken.expires_at > now,
                )
                .order_by(WebAuthToken.created_at.desc(), WebAuthToken.id.desc())
            )
        ).scalars().all()
    )

    if len(ids) >= max_active_per_user:
        await session.execute(
            delete(WebAuthToken).where(WebAuthToken.id.in_(ids[max_active_per_user - 1 :]))
        )

    tok = WebAuthToken(
        user_id=user_id,
        token_hash=token_hash,
        created_at=now,
        expires_at=expires_at,
    )
    session.add(tok)
    await session.flush()
    return tok


async def consume_auth_token(
    session: AsyncSession,
    *,
    token_hash: str,
    now: datetime,
) -> int | None:
    stmt = (
        update(WebAuthToken)
        .where(
            WebAuthToken.token_hash == token_hash,
            WebAuthToken.used_at.is_(None),
            WebAuthToken.expires_at > now,
        )
        .values(used_at=now)
        .returning(WebAuthToken.user_id)
    )
    user_id = (await session.execute(stmt)).scalar_one_or_none()
    return int(user_id) if user_id is not None else None


async def create_web_session(
    session: AsyncSession,
    *,
    user_id: int,
    session_hash: str,
    device_label: str,
    expires_at: datetime,
    now: datetime,
    max_active_per_user: int = 10,
) -> WebSession:
    web_sess = WebSession(
        user_id=user_id,
        session_hash=session_hash,
        device_label=(device_label or "Браузер")[:64],
        created_at=now,
        last_seen_at=now,
        expires_at=expires_at,
    )
    session.add(web_sess)
    await session.flush()

    ids = list(
        (
            await session.execute(
                select(WebSession.id)
                .where(
                    WebSession.user_id == user_id,
                    WebSession.revoked_at.is_(None),
                    WebSession.expires_at > now,
                )
                .order_by(WebSession.last_seen_at.desc(), WebSession.id.desc())
            )
        ).scalars().all()
    )

    if len(ids) > max_active_per_user:
        await session.execute(
            update(WebSession)
            .where(WebSession.id.in_(ids[max_active_per_user :]))
            .values(revoked_at=now)
        )

    return web_sess


async def get_active_session_with_user(
    session: AsyncSession,
    *,
    session_hash: str,
    now: datetime,
) -> tuple[WebSession, User] | None:
    stmt = (
        select(WebSession, User)
        .join(User, User.id == WebSession.user_id)
        .where(
            WebSession.session_hash == session_hash,
            WebSession.revoked_at.is_(None),
            WebSession.expires_at > now,
            User.is_deleted.is_(False),
        )
    )
    row = (await session.execute(stmt)).first()
    return (row[0], row[1]) if row else None


async def touch_web_session(
    session: AsyncSession,
    *,
    session_id: int,
    now: datetime,
    new_expires_at: datetime,
) -> None:
    await session.execute(
        update(WebSession)
        .where(
            WebSession.id == session_id,
            WebSession.revoked_at.is_(None),
        )
        .values(last_seen_at=now, expires_at=new_expires_at)
    )


async def list_active_sessions(
    session: AsyncSession,
    *,
    user_id: int,
    now: datetime,
) -> list[WebSession]:
    stmt = (
        select(WebSession)
        .where(
            WebSession.user_id == user_id,
            WebSession.revoked_at.is_(None),
            WebSession.expires_at > now,
        )
        .order_by(WebSession.last_seen_at.desc(), WebSession.id.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def revoke_session_by_hash(
    session: AsyncSession,
    *,
    session_hash: str,
    now: datetime,
) -> bool:
    res = await session.execute(
        update(WebSession)
        .where(
            WebSession.session_hash == session_hash,
            WebSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    return (res.rowcount or 0) > 0


async def revoke_session_by_id(
    session: AsyncSession,
    *,
    session_id: int,
    user_id: int,
    now: datetime,
) -> bool:
    res = await session.execute(
        update(WebSession)
        .where(
            WebSession.id == session_id,
            WebSession.user_id == user_id,
            WebSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    return (res.rowcount or 0) > 0


async def revoke_all_user_sessions(
    session: AsyncSession,
    *,
    user_id: int,
    now: datetime,
) -> int:
    res = await session.execute(
        update(WebSession)
        .where(
            WebSession.user_id == user_id,
            WebSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    return int(res.rowcount or 0)


async def purge_expired_web_auth_records(
    session: AsyncSession,
    *,
    now: datetime,
    token_retention_hours: int = 24,
    session_retention_days: int = 7,
) -> tuple[int, int]:
    token_cutoff = now - timedelta(hours=token_retention_hours)
    session_cutoff = now - timedelta(days=session_retention_days)

    res_tok = await session.execute(
        delete(WebAuthToken).where(
            or_(
                WebAuthToken.expires_at < token_cutoff,
                WebAuthToken.used_at < token_cutoff,
            )
        )
    )
    res_sess = await session.execute(
        delete(WebSession).where(
            or_(
                WebSession.expires_at < session_cutoff,
                WebSession.revoked_at < session_cutoff,
            )
        )
    )
    return (int(res_tok.rowcount or 0), int(res_sess.rowcount or 0))
