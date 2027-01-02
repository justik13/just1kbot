"""Configuration, compliance validation, and formatting helpers for server status."""

from __future__ import annotations

from datetime import datetime
import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from database.repositories.system_settings_repo import get_system_setting
from utils.datetime_helpers import MSK_TZ, now_utc, parse_iso_datetime as _parse_iso_dt

STATUS_UI_CONFIG_SETTING_KEY = "server_status_ui_config"
_VALID_BANNER_LEVELS = frozenset({"info", "warn", "down"})
_MAX_CUSTOM_NAME_LEN = 60
_MAX_BANNER_TEXT_LEN = 240

_COUNTRY_NAMES_RU: dict[str, str] = {
    "AE": "ОАЭ",
    "AT": "Австрия",
    "BE": "Бельгия",
    "BG": "Болгария",
    "CA": "Канада",
    "CH": "Швейцария",
    "CY": "Кипр",
    "CZ": "Чехия",
    "DE": "Германия",
    "DK": "Дания",
    "EE": "Эстония",
    "ES": "Испания",
    "FI": "Финляндия",
    "FR": "Франция",
    "GB": "Великобритания",
    "HK": "Гонконг",
    "HU": "Венгрия",
    "IE": "Ирландия",
    "IT": "Италия",
    "JP": "Япония",
    "KZ": "Казахстан",
    "LT": "Литва",
    "LV": "Латвия",
    "MD": "Молдова",
    "NL": "Нидерланды",
    "NO": "Норвегия",
    "PL": "Польша",
    "PT": "Португалия",
    "RO": "Румыния",
    "RS": "Сербия",
    "RU": "Россия",
    "SE": "Швеция",
    "SG": "Сингапур",
    "SK": "Словакия",
    "TR": "Турция",
    "UA": "Украина",
    "US": "США",
}

_STATE_META: dict[str, tuple[str, str]] = {
    "ok": ("Работает", "🟢"),
    "checking": ("Проверяется", "🟡"),
    "partial": ("Частичные перебои", "🟡"),
    "down": ("Временный сбой", "🔴"),
    "maintenance": ("Техработы", "⚪"),
}


def _validate_status_text_compliance(text: str, field_label: str) -> None:
    """Validate user-facing status names and banner text against YooKassa stop-words."""
    from services.promo_discount import _PROMO_LABEL_FORBIDDEN_PATTERNS

    for term, pattern in _PROMO_LABEL_FORBIDDEN_PATTERNS:
        if term == "пополнение":
            continue
        if pattern.search(text):
            raise ValueError(
                f"{field_label} содержит недопустимую формулировку ({term}). "
                "Укажите нейтральный текст."
            )


def _clean_status_key(raw: object) -> str:
    key = str(raw or "").strip()
    if key == "infra":
        return key
    if key.startswith("exit:") and key[5:].isdigit() and int(key[5:]) > 0:
        return f"exit:{int(key[5:])}"
    return ""


def _default_status_ui_config() -> dict[str, Any]:
    return {
        "hidden_keys": [],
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
    base = _default_status_ui_config()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        return base

    hidden_keys: list[str] = []
    seen_hidden: set[str] = set()
    for item in raw.get("hidden_keys") or []:
        k = _clean_status_key(item)
        if k and k not in seen_hidden:
            seen_hidden.add(k)
            hidden_keys.append(k)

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
                _validate_status_text_compliance(val, "Название локации")
            custom_names[k] = val

    raw_banner = raw.get("banner") if isinstance(raw.get("banner"), dict) else {}
    b_level = str(raw_banner.get("level") or "warn").strip().lower()
    if b_level not in _VALID_BANNER_LEVELS:
        b_level = "warn"
    b_text = str(raw_banner.get("text") or "").replace("\r", " ").strip()[:_MAX_BANNER_TEXT_LEN]
    b_enabled = bool(raw_banner.get("enabled", False))
    ends_dt = _parse_banner_ends_at(raw_banner.get("ends_at"), strict=strict)
    if strict and b_text:
        _validate_status_text_compliance(b_text, "Текст баннера")
    if strict and b_enabled and not b_text:
        raise ValueError("Введите текст баннера перед включением")
    if strict and b_enabled and ends_dt is not None and ends_dt <= now_utc():
        raise ValueError("Дата окончания баннера уже прошла. Укажите будущую дату или очистите поле.")

    return {
        "hidden_keys": sorted(hidden_keys),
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


def prune_stale_status_ui_keys(
    config: dict[str, Any],
    valid_exit_ids: set[int],
) -> tuple[dict[str, Any], bool]:
    """Drop deleted exit:<id> keys from hidden_keys, maintenance_keys, and custom_names."""
    valid_keys = {f"exit:{int(eid)}" for eid in valid_exit_ids}

    def _keep(k: str) -> bool:
        return k == "infra" or k in valid_keys

    old_hidden = list(config.get("hidden_keys") or [])
    new_hidden = [k for k in old_hidden if _keep(k)]
    old_maint = list(config.get("maintenance_keys") or [])
    new_maint = [k for k in old_maint if _keep(k)]
    old_names = dict(config.get("custom_names") or {})
    new_names = {k: v for k, v in old_names.items() if _keep(k)}

    changed = (
        len(new_hidden) != len(old_hidden)
        or len(new_maint) != len(old_maint)
        or len(new_names) != len(old_names)
    )
    if not changed:
        return config, False
    return (
        {
            **config,
            "hidden_keys": new_hidden,
            "maintenance_keys": new_maint,
            "custom_names": new_names,
        },
        True,
    )


def remove_exit_key_from_status_ui_config(
    config: dict[str, Any],
    server_id: int,
) -> tuple[dict[str, Any], bool]:
    """Remove a single exit:<server_id> key from status UI config lists and custom names."""
    target = f"exit:{int(server_id)}"
    old_hidden = list(config.get("hidden_keys") or [])
    new_hidden = [k for k in old_hidden if k != target]
    old_maint = list(config.get("maintenance_keys") or [])
    new_maint = [k for k in old_maint if k != target]
    old_names = dict(config.get("custom_names") or {})
    removed_name = old_names.pop(target, None)

    changed = (
        len(new_hidden) != len(old_hidden)
        or len(new_maint) != len(old_maint)
        or removed_name is not None
    )
    if not changed:
        return config, False
    return (
        {
            **config,
            "hidden_keys": new_hidden,
            "maintenance_keys": new_maint,
            "custom_names": old_names,
        },
        True,
    )


def resolve_active_banner(config: dict[str, Any] | None, now_dt: datetime) -> dict[str, Any] | None:
    cfg = config if isinstance(config, dict) else _default_status_ui_config()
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


def _country_code_to_flag(code: str) -> str:
    cc = (code or "").strip().upper()
    if cc == "UK":
        cc = "GB"
    if len(cc) != 2 or not cc.isalpha():
        return ""
    return chr(0x1F1E6 + ord(cc[0]) - ord("A")) + chr(0x1F1E6 + ord(cc[1]) - ord("A"))


def _flag_emoji_to_country_code(raw: str) -> str:
    chars = [ch for ch in (raw or "").strip() if 0x1F1E6 <= ord(ch) <= 0x1F1FF]
    if len(chars) >= 2:
        code = chr(ord("A") + ord(chars[0]) - 0x1F1E6) + chr(
            ord("A") + ord(chars[1]) - 0x1F1E6
        )
        return "GB" if code == "UK" else code
    return ""


def _resolve_country_code(server: Any) -> str:
    extra = getattr(server, "extra_data", None) or {}
    cc = str(extra.get("country_code") or "").strip().upper()
    if cc == "UK":
        cc = "GB"
    if len(cc) == 2 and cc.isalpha():
        return cc
    return _flag_emoji_to_country_code(str(getattr(server, "country_flag", "") or ""))


def _format_updated_msk(iso_raw: object) -> str:
    dt = _parse_iso_dt(iso_raw)
    if dt is None:
        return ""
    return dt.astimezone(MSK_TZ).strftime("%d.%m %H:%M МСК")


def _format_duration_ru(seconds: int) -> str:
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


def _format_relative_short_ru(dt: datetime, now_dt: datetime) -> str:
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
