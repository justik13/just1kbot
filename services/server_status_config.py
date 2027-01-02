"""Configuration, compliance validation, and formatting helpers for server status."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from database.repositories.system_settings_repo import get_system_setting
from utils.datetime_helpers import MSK_TZ, now_utc, parse_iso_datetime as _parse_iso_dt
from utils.formatters import flag_emoji_to_country_code
from utils.text_limits import validate_user_facing_text

STATUS_UI_CONFIG_SETTING_KEY = "server_status_ui_config"
_VALID_BANNER_LEVELS = frozenset({"info", "warn", "down"})
_MAX_CUSTOM_NAME_LEN = 60
_MAX_BANNER_TEXT_LEN = 240

STATE_META: dict[str, tuple[str, str]] = {
    "ok": ("Работает", "🟢"),
    "checking": ("Проверяется", "🟡"),
    "partial": ("Частичные перебои", "🟡"),
    "down": ("Временный сбой", "🔴"),
    "maintenance": ("Техработы", "⚪"),
}


def _clean_status_key(raw: object) -> str:
    key = str(raw or "").strip()
    if key == "infra":
        return key
    if key.startswith("exit:") and key[5:].isascii() and key[5:].isdigit() and int(key[5:]) > 0:
        return f"exit:{int(key[5:])}"
    return ""


def default_status_ui_config() -> dict[str, Any]:
    return {
        "visible_keys": None,
        "hidden_keys": [],
        "row_order": [],
        "maintenance_keys": [],
        "custom_names": {},
        "tg_show_all": False,
        "banner": {
            "enabled": False,
            "level": "warn",
            "text": "",
            "ends_at": None,
        },
    }


def is_status_key_visible(config: dict[str, Any], key: str) -> bool:
    """Return True if key should be shown on user status page (opt-in when visible_keys is set)."""
    vis = config.get("visible_keys")
    if vis is not None:
        return key in vis
    return key not in (config.get("hidden_keys") or [])


def _parse_banner_ends_at(raw: object, *, strict: bool = False) -> datetime | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    # Support HTML datetime-local ("YYYY-MM-DDTHH:MM" / ":SS") and date-only assumed as MSK.
    if len(text) == 16 and text[10] == "T":
        text = f"{text}:00+03:00"
    elif len(text) == 10 and text[4] == "-" and text[7] == "-":
        text = f"{text}T23:59:59+03:00"
    dt = _parse_iso_dt(text, naive_tz=MSK_TZ)
    if dt is None:
        if strict:
            raise ValueError("Некорректный формат даты окончания баннера")
        return None
    return dt


def normalize_status_ui_config(raw: object, *, strict: bool = False) -> dict[str, Any]:
    """Normalize persisted or incoming server_status_ui_config JSON."""
    base = default_status_ui_config()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        return base

    raw_visible = raw.get("visible_keys")
    visible_keys: list[str] | None = None
    if isinstance(raw_visible, list):
        visible_keys = []
        seen_visible: set[str] = set()
        for item in raw_visible:
            k = _clean_status_key(item)
            if k and k not in seen_visible:
                seen_visible.add(k)
                visible_keys.append(k)

    hidden_keys: list[str] = []
    seen_hidden: set[str] = set()
    for item in raw.get("hidden_keys") or []:
        k = _clean_status_key(item)
        if k and k not in seen_hidden:
            seen_hidden.add(k)
            hidden_keys.append(k)

    row_order: list[str] = []
    seen_order: set[str] = set()
    for item in raw.get("row_order") or []:
        k = _clean_status_key(item)
        if k and k not in seen_order:
            seen_order.add(k)
            row_order.append(k)

    maintenance_keys: list[str] = []
    seen_maint: set[str] = set()
    for item in raw.get("maintenance_keys") or []:
        k = _clean_status_key(item)
        if k and k not in seen_maint:
            seen_maint.add(k)
            maintenance_keys.append(k)

    custom_names: dict[str, str] = {}
    raw_names = raw.get("custom_names")
    if isinstance(raw_names, dict):
        for rk, rv in raw_names.items():
            k = _clean_status_key(rk)
            if not k:
                continue
            val = str(rv or "").replace("\r", " ").replace("\n", " ").strip()[:_MAX_CUSTOM_NAME_LEN]
            if not val:
                continue
            if strict:
                validate_user_facing_text(val, "Название локации")
            custom_names[k] = val

    raw_banner = raw.get("banner") if isinstance(raw.get("banner"), dict) else {}
    b_level = str(raw_banner.get("level") or "warn").strip().lower()
    if b_level not in _VALID_BANNER_LEVELS:
        b_level = "warn"
    b_text = str(raw_banner.get("text") or "").replace("\r", " ").strip()[:_MAX_BANNER_TEXT_LEN]
    b_enabled = bool(raw_banner.get("enabled", False))
    ends_dt = _parse_banner_ends_at(raw_banner.get("ends_at"), strict=strict)
    if strict and b_text:
        validate_user_facing_text(b_text, "Текст баннера")
    if strict and b_enabled and not b_text:
        raise ValueError("Введите текст баннера перед включением")
    if strict and b_enabled and ends_dt is not None and ends_dt <= now_utc():
        raise ValueError("Дата окончания баннера уже прошла. Укажите будущую дату или очистите поле.")

    if strict and visible_keys is not None:
        for vk in visible_keys:
            if vk.startswith("exit:") and not custom_names.get(vk):
                raise ValueError("Укажите название для каждой включённой локации")

    return {
        "visible_keys": visible_keys,
        "hidden_keys": sorted(hidden_keys),
        "row_order": row_order,
        "maintenance_keys": sorted(maintenance_keys),
        "custom_names": custom_names,
        "tg_show_all": bool(raw.get("tg_show_all", False)),
        "banner": {
            "enabled": b_enabled,
            "level": b_level,
            "text": b_text,
            "ends_at": ends_dt.isoformat() if ends_dt is not None else None,
        },
    }


def _filter_status_ui_keys(
    config: dict[str, Any],
    keep_fn: Callable[[str], bool],
) -> tuple[dict[str, Any], bool]:
    """Filter visible_keys, hidden_keys, row_order, maintenance_keys, and custom_names by predicate."""
    old_visible = config.get("visible_keys")
    new_visible = [k for k in old_visible if keep_fn(k)] if isinstance(old_visible, list) else None
    old_hidden = list(config.get("hidden_keys") or [])
    new_hidden = [k for k in old_hidden if keep_fn(k)]
    old_order = list(config.get("row_order") or [])
    new_order = [k for k in old_order if keep_fn(k)]
    old_maint = list(config.get("maintenance_keys") or [])
    new_maint = [k for k in old_maint if keep_fn(k)]
    old_names = dict(config.get("custom_names") or {})
    new_names = {k: v for k, v in old_names.items() if keep_fn(k)}

    visible_changed = isinstance(old_visible, list) and len(new_visible or []) != len(old_visible)
    changed = (
        visible_changed
        or len(new_hidden) != len(old_hidden)
        or len(new_order) != len(old_order)
        or len(new_maint) != len(old_maint)
        or len(new_names) != len(old_names)
    )
    if not changed:
        return config, False
    return (
        {
            **config,
            "visible_keys": new_visible,
            "hidden_keys": new_hidden,
            "row_order": new_order,
            "maintenance_keys": new_maint,
            "custom_names": new_names,
        },
        True,
    )


def prune_stale_status_ui_keys(
    config: dict[str, Any],
    valid_exit_ids: set[int],
) -> tuple[dict[str, Any], bool]:
    """Drop deleted exit:<id> keys from hidden_keys, maintenance_keys, and custom_names."""
    valid_keys = {f"exit:{int(eid)}" for eid in valid_exit_ids}
    return _filter_status_ui_keys(config, lambda k: k == "infra" or k in valid_keys)


def remove_exit_key_from_status_ui_config(
    config: dict[str, Any],
    server_id: int,
) -> tuple[dict[str, Any], bool]:
    """Remove a single exit:<server_id> key from status UI config lists and custom names."""
    target = f"exit:{int(server_id)}"
    return _filter_status_ui_keys(config, lambda k: k != target)


def resolve_active_banner(config: dict[str, Any] | None, now_dt: datetime) -> dict[str, Any] | None:
    cfg = config if isinstance(config, dict) else default_status_ui_config()
    banner = cfg.get("banner") if isinstance(cfg.get("banner"), dict) else {}
    text = str(banner.get("text") or "").strip()
    if not banner.get("enabled") or not text:
        return None
    ends_dt = _parse_banner_ends_at(banner.get("ends_at"), strict=False)
    if ends_dt is not None and now_dt >= ends_dt:
        return None
    level = str(banner.get("level") or "warn").lower()
    if level not in _VALID_BANNER_LEVELS:
        level = "warn"
    ends_label = ends_dt.astimezone(MSK_TZ).strftime("%d.%m %H:%M МСК") if ends_dt else ""
    return {
        "level": level,
        "text": text,
        "ends_at": ends_dt.isoformat() if ends_dt else None,
        "ends_label": ends_label,
    }


async def load_status_ui_config(session: AsyncSession) -> dict[str, Any]:
    raw = await get_system_setting(session, STATUS_UI_CONFIG_SETTING_KEY, "")
    return normalize_status_ui_config(raw, strict=False)


async def get_active_status_banner(
    session: AsyncSession,
    *,
    now_dt: datetime | None = None,
) -> dict[str, Any] | None:
    cfg = await load_status_ui_config(session)
    return resolve_active_banner(cfg, now_dt or now_utc())


def resolve_country_code(server: Any) -> str:
    extra = getattr(server, "extra_data", None) or {}
    cc = str(extra.get("country_code") or "").strip().upper()
    if cc == "UK":
        cc = "GB"
    if len(cc) == 2 and cc.isascii() and cc.isalpha():
        return cc
    return flag_emoji_to_country_code(str(getattr(server, "country_flag", "") or ""))


def format_updated_msk(iso_raw: object) -> str:
    dt = _parse_iso_dt(iso_raw)
    if dt is None:
        return ""
    return dt.astimezone(MSK_TZ).strftime("%d.%m %H:%M МСК")


def format_duration_ru(seconds: int) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return "меньше 1 мин"
    mins = sec // 60
    if mins < 60:
        return f"{mins} мин"
    hours = mins // 60
    rem_mins = mins % 60
    if hours < 24:
        return f"{hours} ч {rem_mins} мин" if rem_mins else f"{hours} ч"
    days = hours // 24
    rem_hours = hours % 24
    return f"{days} дн. {rem_hours} ч" if rem_hours else f"{days} дн."


def format_relative_short_ru(dt: datetime, now_dt: datetime) -> str:
    diff_sec = max(0, int((now_dt - dt).total_seconds()))
    if diff_sec < 60:
        return "только что"
    mins = diff_sec // 60
    if mins < 60:
        return f"{mins} мин назад"
    hours = mins // 60
    if hours < 24:
        return f"{hours} ч назад"
    days = hours // 24
    return f"{days} дн. назад"
