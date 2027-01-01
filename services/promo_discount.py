"""Temporary global promo discount configuration and price calculation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
import json
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from database.repositories.system_settings_repo import (
    get_system_setting,
    set_system_setting,
)
from utils.datetime_helpers import now_utc

PROMO_DISCOUNT_SETTING_KEY = "promo_discount_config"
PROMO_DISCOUNT_MAX_PERCENT = 50
PROMO_DISCOUNT_DEFAULT_LABEL = "Праздничная скидка"
PROMO_MSK_TZ = timezone(timedelta(hours=3))

_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
# Self-contained YooKassa compliance patterns for promo labels (mirrors GEMINI.md §2;
# avoids importing scripts/audit_stop_words.py at runtime).
_PROMO_LABEL_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("VPN", re.compile(r"(?<![A-Za-zА-Яа-яЁё])vpn(?![A-Za-zА-Яа-яЁё])", re.IGNORECASE)),
    ("ВПН", re.compile(r"(?<![A-Za-zА-Яа-яЁё])впн(?![A-Za-zА-Яа-яЁё])", re.IGNORECASE)),
    ("defaultvpn", re.compile(r"defaultvpn", re.IGNORECASE)),
    ("обход блокировок", re.compile(r"обход\w*\s+блокиров\w*", re.IGNORECASE)),
    ("обход", re.compile(r"(?<![A-Za-zА-Яа-яЁё])обход\w*", re.IGNORECASE)),
    ("белые списки", re.compile(r"\bбел\w*\s+спис\w*", re.IGNORECASE)),
    ("БС", re.compile(r"(?<![A-Za-zА-Яа-яЁё0-9])бс(?![A-Za-zА-Яа-яЁё0-9])", re.IGNORECASE)),
    ("глушилки", re.compile(r"глушил\w*", re.IGNORECASE)),
    ("LTE", re.compile(r"(?<![A-Za-z0-9])lte(?![A-Za-z0-9])", re.IGNORECASE)),
    ("xray", re.compile(r"(?<![A-Za-z0-9])xray(?![A-Za-z0-9])", re.IGNORECASE)),
    ("vless", re.compile(r"(?<![A-Za-z0-9])vless(?![A-Za-z0-9])", re.IGNORECASE)),
    ("wireguard", re.compile(r"(?<![A-Za-z0-9])wireguard(?![A-Za-z0-9])", re.IGNORECASE)),
    ("amneziawg", re.compile(r"amneziawg", re.IGNORECASE)),
    ("amnezia", re.compile(r"amnezia", re.IGNORECASE)),
    ("awg", re.compile(r"(?<![A-Za-z0-9])awg(?![A-Za-z0-9])", re.IGNORECASE)),
    ("прокси", re.compile(r"прокси", re.IGNORECASE)),
    ("no-logs", re.compile(r"no[\s-]?logs?", re.IGNORECASE)),
    ("без логов", re.compile(r"без\s+логов", re.IGNORECASE)),
    ("антиблок", re.compile(r"антиблок\w*", re.IGNORECASE)),
    ("пополнение", re.compile(r"пополнен\w*", re.IGNORECASE)),
)
_MONTHS_GENITIVE: tuple[str, ...] = (
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def normalize_promo_snapshot(raw: object) -> dict[str, Any]:
    """Normalize a promo config or persisted snapshot into ``{active, percent, label}``."""
    if not isinstance(raw, dict):
        return {"active": False, "percent": 0, "label": ""}
    try:
        pct = int(raw.get("percent") or 0)
    except (TypeError, ValueError):
        pct = 0
    active = bool(raw.get("active") and pct > 0)
    return {
        "active": active,
        "percent": pct if active else 0,
        "label": str(raw.get("label") or ""),
    }


def _validate_label_compliance(label: str) -> None:
    for term, pattern in _PROMO_LABEL_FORBIDDEN_PATTERNS:
        if pattern.search(label):
            raise ValueError(
                f"Название акции содержит недопустимую формулировку ({term}). "
                "Укажите нейтральное название."
            )


def _sanitize_label(raw: object) -> str:
    clean = str(raw or "").replace("\r", " ").replace("\n", " ").strip()[:60]
    return clean or PROMO_DISCOUNT_DEFAULT_LABEL


def _parse_ends_at(raw: object, *, strict: bool = False) -> datetime | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    m = _DATE_ONLY_RE.fullmatch(text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            inclusive_day = datetime(year, month, day, 0, 0, 0, tzinfo=PROMO_MSK_TZ)
        except ValueError as exc:
            if strict:
                raise ValueError("Некорректная дата окончания акции") from exc
            return None
        return inclusive_day + timedelta(days=1)

    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        if strict:
            raise ValueError("Некорректный формат даты окончания (используйте ГГГГ-ММ-ДД или ISO-8601)") from exc
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PROMO_MSK_TZ)
    return dt


def format_promo_ends_label(ends_dt: datetime | None) -> str:
    if ends_dt is None:
        return ""
    msk_dt = ends_dt.astimezone(PROMO_MSK_TZ)
    if msk_dt.hour == 0 and msk_dt.minute == 0 and msk_dt.second == 0:
        prev_day = msk_dt - timedelta(seconds=1)
        return f"по {prev_day.day} {_MONTHS_GENITIVE[prev_day.month]}"
    return f"до {msk_dt.day} {_MONTHS_GENITIVE[msk_dt.month]}"


def format_promo_ends_date_msk(ends_dt: datetime | None) -> str:
    if ends_dt is None:
        return ""
    msk_dt = ends_dt.astimezone(PROMO_MSK_TZ)
    if msk_dt.hour == 0 and msk_dt.minute == 0 and msk_dt.second == 0:
        msk_dt = msk_dt - timedelta(seconds=1)
    return msk_dt.strftime("%Y-%m-%d")


def normalize_promo_discount_config(
    raw: object,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Normalize persisted promo discount JSON into an authoritative runtime dict."""
    data: dict[str, Any] = {}
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}

    enabled = bool(data.get("enabled", False))
    try:
        raw_pct = int(data.get("percent", 0) or 0)
    except (TypeError, ValueError):
        raw_pct = 0
    percent = max(0, min(PROMO_DISCOUNT_MAX_PERCENT, raw_pct))
    label = _sanitize_label(data.get("label"))
    ends_dt = _parse_ends_at(data.get("ends_at"), strict=False)

    ref_now = now or now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    expired = bool(enabled and ends_dt is not None and ref_now >= ends_dt)
    active = bool(enabled and percent > 0 and not expired)

    return {
        "enabled": enabled,
        "active": active,
        "expired": expired,
        "percent": percent,
        "label": label,
        "ends_at": ends_dt.astimezone(PROMO_MSK_TZ).isoformat() if ends_dt is not None else None,
        "ends_date_msk": format_promo_ends_date_msk(ends_dt),
        "ends_label": format_promo_ends_label(ends_dt),
    }


async def load_promo_discount_config(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    raw = await get_system_setting(session, PROMO_DISCOUNT_SETTING_KEY, None)
    return normalize_promo_discount_config(raw, now=now)


async def save_promo_discount_config(
    session: AsyncSession,
    patch: dict[str, Any],
    *,
    updated_by: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = await load_promo_discount_config(session, now=now)

    next_enabled = (
        bool(patch["enabled"])
        if "enabled" in patch and patch["enabled"] is not None
        else bool(current["enabled"])
    )

    if "percent" in patch and patch["percent"] is not None:
        raw_pct = patch["percent"]
        if isinstance(raw_pct, bool) or not isinstance(raw_pct, int):
            raise ValueError("Процент скидки должен быть целым числом")
        if raw_pct < 0 or raw_pct > PROMO_DISCOUNT_MAX_PERCENT:
            raise ValueError(f"Процент скидки должен быть от 0 до {PROMO_DISCOUNT_MAX_PERCENT}%")
        next_percent = raw_pct
    else:
        next_percent = int(current["percent"])

    if "label" in patch and patch["label"] is not None:
        next_label = _sanitize_label(patch["label"])
    else:
        next_label = str(current["label"])

    if "ends_at" in patch:
        ends_dt = _parse_ends_at(patch["ends_at"], strict=True)
    else:
        ends_dt = _parse_ends_at(current["ends_at"], strict=False)

    if ("label" in patch and patch["label"] is not None) or next_enabled:
        _validate_label_compliance(next_label)

    if next_enabled and next_percent <= 0:
        raise ValueError("Для включения акции укажите процент скидки от 1 до 50%")

    ref_now = now or now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    if next_enabled and ends_dt is not None and ends_dt <= ref_now:
        raise ValueError("Дата окончания акции уже прошла — укажите будущую дату или отключите акцию")

    stored_payload = {
        "enabled": next_enabled,
        "percent": next_percent,
        "label": next_label,
        "ends_at": ends_dt.astimezone(PROMO_MSK_TZ).isoformat() if ends_dt is not None else None,
    }
    encoded = json.dumps(stored_payload, ensure_ascii=False, separators=(",", ":"))
    await set_system_setting(
        session,
        PROMO_DISCOUNT_SETTING_KEY,
        encoded,
        updated_by=updated_by,
    )
    return normalize_promo_discount_config(stored_payload, now=now)


def calculate_effective_discount(
    base_cost: Decimal,
    *,
    promo_pct: int = 0,
    promo_label: str = "",
    welcome_pct: int = 0,
) -> tuple[Decimal, Decimal, str | None, int, str]:
    """Apply the best single discount (max of promo and welcome, no stacking).

    Returns ``(due, discount, source, applied_pct, label)``.
    """
    p_pct = max(0, min(PROMO_DISCOUNT_MAX_PERCENT, int(promo_pct or 0)))
    w_pct = max(0, min(99, int(welcome_pct or 0)))

    if p_pct <= 0 and w_pct <= 0:
        return base_cost, Decimal(0), None, 0, ""

    if p_pct >= w_pct:
        source = "promo"
        applied_pct = p_pct
        eff_label = _sanitize_label(promo_label)
    else:
        source = "welcome"
        applied_pct = w_pct
        eff_label = "Приветственная скидка"

    discount = (base_cost * Decimal(applied_pct) / Decimal(100)).quantize(
        Decimal(1), rounding=ROUND_DOWN
    )
    due = max(Decimal(1), base_cost - discount)
    return due, discount, source, applied_pct, eff_label
