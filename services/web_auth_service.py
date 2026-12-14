from __future__ import annotations

from datetime import timedelta
import hashlib
import secrets
from typing import Any
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from database.models import User, WebSession
from database.repositories import web_auth_repo
from services.miniapp_auth_service import MiniAppUserContext
from utils.datetime_helpers import now_utc

WEB_AUTH_TOKEN_TTL_SECONDS = 600
WEB_SESSION_TTL_DAYS = 60
WEB_SESSION_TOUCH_INTERVAL_SECONDS = 3600
WEB_SESSION_COOKIE_NAME_SECURE = "__Host-just1k_session"
WEB_SESSION_COOKIE_NAME_DEV = "just1k_session"


def get_session_cookie_name(*, allow_insecure_http: bool = False) -> str:
    return WEB_SESSION_COOKIE_NAME_DEV if allow_insecure_http else WEB_SESSION_COOKIE_NAME_SECURE


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def parse_device_label(user_agent: str | None) -> str:
    ua = user_agent or ""

    browser = ""
    if "YaBrowser" in ua:
        browser = "Яндекс Браузер"
    elif "Edg/" in ua:
        browser = "Edge"
    elif "OPR/" in ua or "Opera" in ua:
        browser = "Opera"
    elif "Firefox/" in ua or "FxiOS" in ua:
        browser = "Firefox"
    elif "CriOS" in ua or "Chrome/" in ua:
        browser = "Chrome"
    elif "Safari/" in ua:
        browser = "Safari"

    os = ""
    if "iPhone" in ua or "iPad" in ua or "iOS" in ua:
        os = "iOS"
    elif "Android" in ua:
        os = "Android"
    elif "Windows" in ua:
        os = "Windows"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        os = "macOS"
    elif "Linux" in ua:
        os = "Linux"

    parts = [p for p in (browser, os) if p]
    if not parts:
        return "Браузер"[:64]
    return " · ".join(parts)[:64]


def build_web_app_base_url(domain: str, *, allow_local_http: bool = False) -> str:
    domain = (domain or "").strip().strip("/")
    if domain.startswith(("http://", "https://")):
        return domain.rstrip("/")
    is_local = domain.startswith(("localhost", "127.0.0.1"))
    scheme = "http" if (allow_local_http and is_local) else "https"
    return f"{scheme}://{domain}"


async def issue_web_login_link(
    session: AsyncSession,
    *,
    user_id: int,
    domain: str,
    allow_local_http: bool = False,
) -> dict[str, Any]:
    now = now_utc()
    raw_token = secrets.token_urlsafe(32)
    expires_at = now + timedelta(seconds=WEB_AUTH_TOKEN_TTL_SECONDS)
    await web_auth_repo.create_auth_token(
        session,
        user_id=user_id,
        token_hash=hash_token(raw_token),
        expires_at=expires_at,
        now=now,
    )
    base_url = build_web_app_base_url(domain, allow_local_http=allow_local_http)
    return {
        "url": f"{base_url}/app#login={raw_token}",
        "expires_in_seconds": WEB_AUTH_TOKEN_TTL_SECONDS,
        "expires_at": expires_at.isoformat(),
    }


async def exchange_web_login_token(
    session: AsyncSession,
    *,
    raw_token: str,
    user_agent: str | None,
    previous_cookie_token: str | None = None,
) -> tuple[str, WebSession, User] | None:
    token = (raw_token or "").strip()
    if len(token) < 16 or len(token) > 256:
        return None

    now = now_utc()
    user_id = await web_auth_repo.consume_auth_token(
        session,
        token_hash=hash_token(token),
        now=now,
    )
    if user_id is None:
        return None

    user = await session.scalar(select(User).where(User.id == user_id, User.is_deleted.is_(False)))
    if user is None:
        return None

    if previous_cookie_token:
        prev = (previous_cookie_token or "").strip()
        if 16 <= len(prev) <= 256:
            await web_auth_repo.revoke_session_by_hash(
                session,
                session_hash=hash_token(prev),
                now=now,
            )

    raw_session = secrets.token_urlsafe(32)
    expires_at = now + timedelta(days=WEB_SESSION_TTL_DAYS)
    device_label = parse_device_label(user_agent)
    web_sess = await web_auth_repo.create_web_session(
        session,
        user_id=user.id,
        session_hash=hash_token(raw_session),
        device_label=device_label,
        expires_at=expires_at,
        now=now,
    )
    return (raw_session, web_sess, user)


async def authenticate_web_session_cookie(
    session: AsyncSession,
    *,
    raw_cookie: str,
) -> MiniAppUserContext | None:
    token = (raw_cookie or "").strip()
    if len(token) < 16 or len(token) > 256:
        return None

    now = now_utc()
    res = await web_auth_repo.get_active_session_with_user(
        session,
        session_hash=hash_token(token),
        now=now,
    )
    if res is None:
        return None

    web_sess, user = res
    touched = (now - web_sess.last_seen_at).total_seconds() >= WEB_SESSION_TOUCH_INTERVAL_SECONDS
    if touched:
        await web_auth_repo.touch_web_session(
            session,
            session_id=web_sess.id,
            now=now,
            new_expires_at=now + timedelta(days=WEB_SESSION_TTL_DAYS),
        )

    return MiniAppUserContext(
        telegram_id=int(user.telegram_id),
        first_name=str(user.first_name or ""),
        last_name="",
        username=str(user.username or ""),
        is_admin=False,
        auth_date=int(web_sess.created_at.timestamp()),
        auth_method="web_session",
        web_session_id=web_sess.id,
        web_session_touched=touched,
    )


async def list_user_web_sessions(
    session: AsyncSession,
    *,
    user_id: int,
    current_session_id: int | None = None,
) -> list[dict[str, Any]]:
    now = now_utc()
    rows = await web_auth_repo.list_active_sessions(session, user_id=user_id, now=now)
    return [
        {
            "id": s.id,
            "device_label": s.device_label,
            "created_at": s.created_at.isoformat(),
            "last_seen_at": s.last_seen_at.isoformat(),
            "expires_at": s.expires_at.isoformat(),
            "is_current": bool(current_session_id is not None and s.id == current_session_id),
        }
        for s in rows
    ]


async def revoke_current_web_session(
    session: AsyncSession,
    *,
    session_id: int,
    user_id: int,
) -> bool:
    return await web_auth_repo.revoke_session_by_id(
        session,
        session_id=session_id,
        user_id=user_id,
        now=now_utc(),
    )


async def revoke_all_web_sessions(session: AsyncSession, *, user_id: int) -> int:
    return await web_auth_repo.revoke_all_user_sessions(session, user_id=user_id, now=now_utc())
