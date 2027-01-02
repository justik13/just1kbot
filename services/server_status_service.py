"""Native user-facing server status and admin incident history service.

Replaces external Uptime Kuma monitoring using existing node_monitor signals
and the lightweight server_incidents table (writes only on incident open/close).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import html
import json
import logging
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from config.enums import ServerHealthState, ServerLifecycleStatus
from config.settings import get_settings
from database.models import ServerIncident
from database.repositories.server_incidents_repo import (
    get_open_incidents,
    insert_open_incident,
    list_incidents_overlapping,
    list_recent_incidents,
    resolve_incidents,
    serialize_incident_admin,
)
from database.repositories.servers_repo import (
    extract_extra_int_id_set,
    get_all_servers,
    get_server_role,
    is_eu_hub_enabled,
)
from database.repositories.system_settings_repo import (
    get_system_setting,
    set_system_setting,
)
from utils.datetime_helpers import MSK_TZ, now_utc

logger = logging.getLogger(__name__)

_STATUS_CACHE_TTL_SEC = 15.0
_MAX_30D_INCIDENTS = 10_000
_TRACKING_STARTED_KEY = "server_status_tracking_started_at"
STATUS_UI_CONFIG_SETTING_KEY = "server_status_ui_config"
_VALID_BANNER_LEVELS = frozenset({"info", "warn", "down"})
_MAX_CUSTOM_NAME_LEN = 60
_MAX_BANNER_TEXT_LEN = 240
_status_cache: tuple[float, dict[str, Any]] | None = None
_status_cache_lock: asyncio.Lock | None = None
_status_cache_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_status_cache_lock() -> asyncio.Lock:
    global _status_cache_lock, _status_cache_lock_loop
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if _status_cache_lock is None or _status_cache_lock_loop is not current_loop:
        _status_cache_lock = asyncio.Lock()
        _status_cache_lock_loop = current_loop
    return _status_cache_lock


def _fresh_cached_payload(cached_payload: dict[str, Any]) -> dict[str, Any]:
    banner = cached_payload.get("banner")
    if isinstance(banner, dict) and banner.get("ends_at"):
        ends_dt = _parse_iso_dt(banner["ends_at"])
        if ends_dt is not None and now_utc() >= ends_dt:
            return {**cached_payload, "banner": None}
    return cached_payload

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


def invalidate_status_cache() -> None:
    global _status_cache
    _status_cache = None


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


async def save_status_ui_config(
    session: AsyncSession,
    payload: dict[str, Any],
    *,
    updated_by: int | None = None,
) -> dict[str, Any]:
    normalized = normalize_status_ui_config(payload, strict=True)
    await set_system_setting(
        session,
        STATUS_UI_CONFIG_SETTING_KEY,
        json.dumps(normalized, ensure_ascii=False),
        updated_by=updated_by,
    )
    invalidate_status_cache()
    return normalized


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


def _is_exit_visible(server: Any) -> bool:
    extra = getattr(server, "extra_data", None)
    if not isinstance(extra, dict):
        return True
    raw_in_std = extra.get("in_standard")
    in_standard = True if raw_in_std is None else bool(raw_in_std)
    in_white_internet = bool(extra.get("in_white_internet", False))
    return in_standard or in_white_internet


def _is_server_lifecycle_active(server: Any) -> bool:
    lifecycle = getattr(server, "lifecycle_status", None)
    return lifecycle in (None, ServerLifecycleStatus.ACTIVE)


def _is_server_manually_disabled(server: Any, mon: Any | None) -> bool:
    if not bool(getattr(server, "is_active", False)):
        return True
    db_state = str(getattr(server, "health_state", "") or "").upper()
    if db_state == ServerHealthState.MANUAL_DISABLED:
        return True
    if mon is not None and str(getattr(mon, "health_state", "") or "").upper() == ServerHealthState.MANUAL_DISABLED:
        return True
    return False


def _get_active_auto_blocked_eu_ids(
    ru_server: Any,
    enabled_eu_ids: set[int],
) -> set[int]:
    if not enabled_eu_ids:
        return set()
    extra = getattr(ru_server, "extra_data", None) or {}
    blocked = extract_extra_int_id_set(extra, "blocked_eu_ids")
    manual_blocked = extract_extra_int_id_set(extra, "manual_blocked_eu_ids")
    effective_eu_ids = (enabled_eu_ids - manual_blocked) or enabled_eu_ids
    return blocked & effective_eu_ids


def _resolve_server_state(
    server: Any,
    mon: Any | None,
    enabled_eu_ids: set[int],
) -> str:
    if _is_server_manually_disabled(server, mon):
        return "maintenance"
    db_state = str(getattr(server, "health_state", "") or "").upper()
    mon_state = str(getattr(mon, "health_state", "") or "").upper() if mon is not None else ""
    if ServerHealthState.PROBLEM in (db_state, mon_state):
        return "down"
    if ServerHealthState.WAITING_CONFIRMATION in (db_state, mon_state):
        return "checking"
    if get_server_role(server) == "ru_hub":
        extra = getattr(server, "extra_data", None) or {}
        has_ingress_err = bool(getattr(mon, "ingress_problem", False)) or bool(
            extra.get("ingress_problem", False)
        )
        has_cdn_err = bool(getattr(mon, "cdn_problem", False)) or bool(
            extra.get("cdn_problem", False)
        )
        if has_ingress_err or has_cdn_err:
            return "partial"
        auto_blocked = _get_active_auto_blocked_eu_ids(server, enabled_eu_ids)
        if auto_blocked:
            manual_blocked = extract_extra_int_id_set(extra, "manual_blocked_eu_ids")
            effective_eu_ids = (enabled_eu_ids - manual_blocked) or enabled_eu_ids
            if effective_eu_ids and auto_blocked >= effective_eu_ids:
                return "down"
            return "partial"
    return "ok"


def _build_infra_item(ru_states: list[str], eu_states: list[str]) -> dict[str, Any] | None:
    if not ru_states and not eu_states:
        return None

    def _role_summary(states: list[str]) -> str:
        if not states:
            return "ok"
        active_states = [s for s in states if s != "maintenance"]
        if not active_states:
            return "maintenance"
        if any(s == "ok" for s in active_states):
            # Healthy hub available; ignore standby hubs in maintenance.
            if any(s in ("down", "partial") for s in active_states):
                return "partial"
            return "ok"
        if any(s == "partial" for s in active_states):
            return "partial"
        if any(s == "checking" for s in active_states):
            return "checking"
        return "down"

    ru_sum = _role_summary(ru_states)
    eu_sum = _role_summary(eu_states)
    pair = [s for s in (ru_sum, eu_sum) if s != "ok"]
    if not pair:
        state_key = "ok"
    elif "down" in (ru_sum, eu_sum):
        state_key = "down"
    elif "partial" in (ru_sum, eu_sum):
        state_key = "partial"
    elif "checking" in (ru_sum, eu_sum):
        state_key = "checking"
    else:
        state_key = "maintenance"

    label, emoji = _STATE_META[state_key]
    return {
        "key": "infra",
        "kind": "infra",
        "country_code": "",
        "flag": "🌐",
        "name": "Инфраструктура подключения",
        "state": state_key,
        "label": label,
        "emoji": emoji,
    }


def _parse_iso_dt(raw: object, *, naive_tz: timezone = timezone.utc) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=naive_tz)
    except ValueError:
        return None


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


def _overlap_seconds(
    inc_start: datetime,
    inc_end: datetime,
    win_start: datetime,
    win_end: datetime,
) -> float:
    start = max(inc_start, win_start)
    end = min(inc_end, win_end)
    if end <= start:
        return 0.0
    return (end - start).total_seconds()


def _merge_intervals(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda pair: pair[0])
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _opaque_exit_key(server_id: int) -> str:
    """Derive a stable non-reversible key for user-facing exit rows (hides DB server IDs)."""
    secret = get_settings().BOT_TOKEN.encode("utf-8")
    digest = hmac.new(
        secret,
        f"status-exit:v1:{int(server_id)}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:12]
    return f"loc:{digest}"


def _build_window_series(
    incidents: list[ServerIncident],
    *,
    now_dt: datetime,
    tracking_started_at: datetime,
    bucket_count: int,
    bucket_delta: timedelta,
    is_hourly: bool,
) -> dict[str, Any]:
    """Compute honest uptime buckets and percentage strictly over observed intervals."""
    if is_hourly:
        current_start = now_dt.replace(minute=0, second=0, microsecond=0)
    else:
        msk_now = now_dt.astimezone(MSK_TZ)
        current_start = msk_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(
            timezone.utc
        )

    first_start = current_start - bucket_delta * (bucket_count - 1)
    obs_start = max(first_start, tracking_started_at)
    obs_total_sec = max(1.0, (now_dt - obs_start).total_seconds())

    down_merged = _merge_intervals([
        (inc.started_at, inc.resolved_at or now_dt)
        for inc in incidents
        if inc.severity == "down"
    ])
    partial_merged = _merge_intervals([
        (inc.started_at, inc.resolved_at or now_dt)
        for inc in incidents
        if inc.severity == "partial"
    ])
    all_merged = _merge_intervals(down_merged + partial_merged)
    affected_total_sec = sum(
        _overlap_seconds(s, e, obs_start, now_dt) for s, e in all_merged
    )
    uptime_pct = round(max(0.0, min(100.0, 100.0 * (obs_total_sec - affected_total_sec) / obs_total_sec)), 2)

    bars: list[dict[str, Any]] = []
    observed_buckets = 0
    for i in range(bucket_count):
        b_start = first_start + bucket_delta * i
        b_end = min(now_dt, b_start + bucket_delta)
        msk_label = (
            b_start.astimezone(MSK_TZ).strftime("%d.%m %H:00")
            if is_hourly
            else b_start.astimezone(MSK_TZ).strftime("%d.%m")
        )
        if b_end <= tracking_started_at:
            bars.append({
                "st": "empty",
                "ts": b_start.isoformat(),
                "label": f"{msk_label}: нет данных",
                "affected_sec": 0,
            })
            continue

        observed_buckets += 1
        eff_start = max(b_start, tracking_started_at)
        down_sec = sum(
            _overlap_seconds(s, e, eff_start, b_end) for s, e in down_merged
        )
        partial_sec = sum(
            _overlap_seconds(s, e, eff_start, b_end) for s, e in partial_merged
        )
        aff_sec = sum(
            _overlap_seconds(s, e, eff_start, b_end) for s, e in all_merged
        )
        if down_sec > 0:
            st = "down"
            label = f"{msk_label}: сбой ({_format_duration_ru(int(down_sec))})"
        elif partial_sec > 0:
            st = "partial"
            label = f"{msk_label}: перебои ({_format_duration_ru(int(partial_sec))})"
        else:
            st = "ok"
            label = f"{msk_label}: норма (100%)"
        bars.append({
            "st": st,
            "ts": b_start.isoformat(),
            "label": label,
            "affected_sec": int(aff_sec),
        })

    return {
        "uptime_pct": uptime_pct,
        "observed_units": max(1, observed_buckets),
        "bars": bars,
    }


def _pick_latest_incident(incs: list[ServerIncident]) -> ServerIncident | None:
    if not incs:
        return None
    for inc in incs:
        if inc.resolved_at is None:
            return inc
    return incs[0]


def _incident_summary_obj(inc: ServerIncident | None, now_dt: datetime) -> dict[str, Any] | None:
    if inc is None:
        return None
    end_dt = inc.resolved_at or now_dt
    dur_sec = max(0, int((end_dt - inc.started_at).total_seconds()))
    active = inc.resolved_at is None
    rel_text = (
        f"идёт {_format_duration_ru(dur_sec)}"
        if active
        else f"{_format_relative_short_ru(inc.resolved_at or inc.started_at, now_dt)}, {_format_duration_ru(dur_sec)}"
    )
    return {
        "started_at": inc.started_at.isoformat(),
        "resolved_at": inc.resolved_at.isoformat() if inc.resolved_at else None,
        "duration_sec": dur_sec,
        "active": active,
        "severity": inc.severity,
        "text": rel_text,
    }


def _peek_monitor_state(srv: Any, mon_map: dict[int, Any]) -> Any | None:
    if srv.id in mon_map:
        return mon_map[srv.id]
    try:
        from services.workers.node_monitor import peek_server_monitor_state

        return peek_server_monitor_state(srv.id)
    except Exception:
        return None


def _collect_status_rows(
    servers: list[Any],
    *,
    hidden_keys: set[str],
    monitor_states: dict[int, Any] | None = None,
) -> tuple[list[Any], dict[str, Any] | None, list[dict[str, Any]], dict[int, str]]:
    """Collect active infra and exit status rows with consistent auto-numbering."""
    mon_map = monitor_states or {}
    active_servers = [s for s in servers if _is_server_lifecycle_active(s)]
    enabled_eu_ids = {
        int(s.id)
        for s in active_servers
        if get_server_role(s) == "eu_hub" and is_eu_hub_enabled(s)
    }

    ru_states: list[str] = []
    eu_states: list[str] = []
    exit_entries: list[dict[str, Any]] = []
    server_id_to_item_key: dict[int, str] = {}

    for srv in active_servers:
        role = get_server_role(srv)
        mon = _peek_monitor_state(srv, mon_map)
        state_key = _resolve_server_state(srv, mon, enabled_eu_ids)
        if role == "ru_hub":
            ru_states.append(state_key)
            server_id_to_item_key[int(srv.id)] = "infra"
        elif role == "eu_hub":
            eu_states.append(state_key)
            server_id_to_item_key[int(srv.id)] = "infra"
        elif role == "exit_node" and _is_exit_visible(srv):
            srv_id = int(srv.id)
            item_key = f"exit:{srv_id}"
            cc = _resolve_country_code(srv)
            base_name = _COUNTRY_NAMES_RU.get(cc, "Локация")
            exit_entries.append({
                "srv": srv,
                "srv_id": srv_id,
                "item_key": item_key,
                "cc": cc,
                "base_name": base_name,
                "flag": _country_code_to_flag(cc) or "🌍",
                "state": state_key,
                "hidden": item_key in hidden_keys,
            })

    exit_entries.sort(key=lambda item: (item["base_name"], item["srv_id"]))
    # Number duplicates strictly across visible rows so admin placeholders match user view.
    visible_totals: dict[str, int] = {}
    for entry in exit_entries:
        if not entry["hidden"]:
            bn = entry["base_name"]
            visible_totals[bn] = visible_totals.get(bn, 0) + 1
    visible_seen: dict[str, int] = {}
    for entry in exit_entries:
        bn = entry["base_name"]
        if entry["hidden"]:
            entry["auto_name"] = bn
        else:
            visible_seen[bn] = visible_seen.get(bn, 0) + 1
            entry["auto_name"] = (
                f"{bn} #{visible_seen[bn]}" if visible_totals[bn] > 1 else bn
            )
            server_id_to_item_key[entry["srv_id"]] = entry["item_key"]

    infra_item = _build_infra_item(ru_states, eu_states)
    return active_servers, infra_item, exit_entries, server_id_to_item_key


def build_servers_status_from_rows(
    servers: list[Any],
    *,
    incidents: list[ServerIncident] | None = None,
    tracking_started_at: datetime | None = None,
    monitor_states: dict[int, Any] | None = None,
    ui_config: dict[str, Any] | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Build sanitized user-facing status snapshot with 24h/30d history."""
    ref_now = now_dt or now_utc()
    track_start = tracking_started_at or ref_now
    all_incidents = incidents or []
    mon_map = monitor_states or {}
    cfg = normalize_status_ui_config(ui_config, strict=False) if ui_config is not None else _default_status_ui_config()
    hidden_keys = set(cfg["hidden_keys"])
    maintenance_keys = set(cfg["maintenance_keys"])
    custom_names: dict[str, str] = cfg["custom_names"]
    active_banner = resolve_active_banner(cfg, ref_now)

    active_servers, infra_item, exit_entries, server_id_to_item_key = _collect_status_rows(
        servers,
        hidden_keys=hidden_keys,
        monitor_states=mon_map,
    )

    server_id_to_meta: dict[int, tuple[str, str, str]] = {}
    items: list[dict[str, Any]] = []

    if "infra" not in hidden_keys and infra_item is not None:
        if "infra" in custom_names:
            infra_item["name"] = custom_names["infra"]
        if "infra" in maintenance_keys:
            infra_item["state"] = "maintenance"
            infra_item["label"], infra_item["emoji"] = _STATE_META["maintenance"]
        items.append(infra_item)

    for entry in exit_entries:
        if entry["hidden"]:
            continue
        srv_id = entry["srv_id"]
        item_key = entry["item_key"]
        cc = entry["cc"]
        flag = entry["flag"]
        display_name = custom_names.get(item_key) or entry["auto_name"]
        eff_state = "maintenance" if item_key in maintenance_keys else entry["state"]
        server_id_to_meta[srv_id] = (cc, flag, display_name)
        label, emoji = _STATE_META[eff_state]
        items.append({
            "key": item_key,
            "kind": "exit",
            "country_code": cc,
            "flag": flag,
            "name": display_name,
            "state": eff_state,
            "label": label,
            "emoji": emoji,
        })

    # Map incidents only to visible items so hidden nodes never leak into user status.
    visible_keys = {it["key"] for it in items}
    visible_incidents: list[ServerIncident] = []
    incidents_by_key: dict[str, list[ServerIncident]] = {}
    for inc in all_incidents:
        if inc.server_role in ("ru_hub", "eu_hub") or inc.scope in ("ingress", "cdn", "bridge"):
            target_key = "infra"
        elif inc.server_id is not None and int(inc.server_id) in server_id_to_item_key:
            target_key = server_id_to_item_key[int(inc.server_id)]
        else:
            continue
        if target_key not in visible_keys:
            continue
        visible_incidents.append(inc)
        incidents_by_key.setdefault(target_key, []).append(inc)

    for item in items:
        item_incs = incidents_by_key.get(item["key"], [])
        latest = _pick_latest_incident(item_incs)
        item["last_incident"] = _incident_summary_obj(latest, ref_now)
        item["windows"] = {
            "24h": _build_window_series(
                item_incs,
                now_dt=ref_now,
                tracking_started_at=track_start,
                bucket_count=24,
                bucket_delta=timedelta(hours=1),
                is_hourly=True,
            ),
            "30d": _build_window_series(
                item_incs,
                now_dt=ref_now,
                tracking_started_at=track_start,
                bucket_count=30,
                bucket_delta=timedelta(days=1),
                is_hourly=False,
            ),
        }

    # Build sanitized recent events feed (max 8 entries, strictly visible nodes)
    # Collapse secondary bridge incidents caused by an overlapping eu_hub core
    # outage or repeated per-ru_hub rows for the same eu_hub outage.
    core_hub_windows: dict[int, list[tuple[datetime, datetime]]] = {}
    for inc in visible_incidents:
        if inc.scope == "core" and inc.server_role == "eu_hub" and inc.server_id is not None:
            core_hub_windows.setdefault(int(inc.server_id), []).append(
                (inc.started_at, inc.resolved_at or ref_now)
            )

    def _overlaps_core_hub(eu_id: int, inc_start: datetime, inc_end: datetime) -> bool:
        pad = timedelta(minutes=5)
        for c_start, c_end in core_hub_windows.get(eu_id, ()):
            if inc_start <= (c_end + pad) and (inc_end + pad) >= c_start:
                return True
        return False

    seen_bridge_times: dict[tuple[int, bool], list[datetime]] = {}
    recent_incidents: list[dict[str, Any]] = []
    infra_display_name = custom_names.get("infra") or "Инфраструктура подключения"
    for inc in visible_incidents:
        if len(recent_incidents) >= 8:
            break
        ev_active = inc.resolved_at is None
        end_dt = inc.resolved_at or ref_now
        if inc.scope == "bridge" and inc.related_server_id is not None:
            rel_eu_id = int(inc.related_server_id)
            if _overlaps_core_hub(rel_eu_id, inc.started_at, end_dt):
                continue
            bridge_key = (rel_eu_id, ev_active)
            prev_times = seen_bridge_times.get(bridge_key, ())
            if any(abs((prev_ts - inc.started_at).total_seconds()) <= 300 for prev_ts in prev_times):
                continue
            seen_bridge_times.setdefault(bridge_key, []).append(inc.started_at)
        if inc.server_role in ("ru_hub", "eu_hub") or inc.scope in ("ingress", "cdn", "bridge"):
            ev_cc = ""
            ev_flag = "🌐"
            ev_name = infra_display_name
        elif inc.server_id is not None and int(inc.server_id) in server_id_to_meta:
            ev_cc, ev_flag, ev_name = server_id_to_meta[int(inc.server_id)]
        else:
            continue
        ev_state = inc.severity if ev_active else "ok"
        ev_note = ("Сбой" if inc.severity == "down" else "Перебои") if ev_active else "Восстановлено"
        dur_sec = max(0, int((end_dt - inc.started_at).total_seconds()))
        time_text = (
            f"Идёт {_format_duration_ru(dur_sec)}"
            if ev_active
            else f"{_format_relative_short_ru(inc.resolved_at or inc.started_at, ref_now)}, {_format_duration_ru(dur_sec)}"
        )
        recent_incidents.append({
            "country_code": ev_cc,
            "flag": ev_flag,
            "name": ev_name,
            "state": ev_state,
            "note": ev_note,
            "time_text": time_text,
            "started_at": inc.started_at.isoformat(),
            "resolved_at": inc.resolved_at.isoformat() if inc.resolved_at else None,
            "duration_sec": dur_sec,
            "active": ev_active,
        })

    states = [it["state"] for it in items]
    if not states:
        overall_state = "maintenance"
        summary = "Данные о статусе временно недоступны"
        subtitle = "Попробуйте обновить позже."
    elif any(s == "down" for s in states):
        overall_state = "down"
        summary = "Есть временные перебои"
        subtitle = "Часть локаций недоступна. Выберите другую в приложении."
    elif any(s in ("partial", "checking") for s in states):
        overall_state = "partial"
        summary = "Наблюдаются частичные перебои"
        subtitle = "Резервный маршрут активен, часть узлов восстанавливается."
    elif all(s == "maintenance" for s in states):
        overall_state = "maintenance"
        summary = "Идут технические работы"
        subtitle = "Скоро всё вернётся в обычный режим."
    elif any(it["key"] == "infra" and it["state"] == "maintenance" for it in items):
        overall_state = "maintenance"
        summary = "Идут технические работы"
        subtitle = "Основная инфраструктура на обслуживании."
    elif any(s == "maintenance" for s in states):
        overall_state = "ok"
        summary = "Активные локации работают"
        subtitle = "Часть локаций на обслуживании."
    else:
        overall_state = "ok"
        summary = "Все серверы работают"
        has_standby_maint = any(
            _is_server_manually_disabled(s, _peek_monitor_state(s, mon_map))
            for s in active_servers
            if get_server_role(s) in ("ru_hub", "eu_hub")
        )
        if has_standby_maint:
            subtitle = "Резервный узел на обслуживании. Доступ не затронут."
        elif (ref_now - track_start) < timedelta(hours=24):
            subtitle = "История доступности копится с сегодняшнего дня."
        else:
            subtitle = "Все активные локации отвечают."

    for item in items:
        if item["kind"] == "exit" and item["key"].startswith("exit:"):
            raw_id = item["key"].split(":", 1)[1]
            if raw_id.isascii() and raw_id.isdigit():
                item["key"] = _opaque_exit_key(int(raw_id))

    last_global = _incident_summary_obj(_pick_latest_incident(visible_incidents), ref_now)
    return {
        "overall_state": overall_state,
        "summary": summary,
        "subtitle": subtitle,
        "banner": active_banner,
        "tg_show_all": bool(cfg["tg_show_all"]),
        "updated_at": ref_now.isoformat(),
        "last_incident": last_global,
        "items": items,
        "recent_incidents": recent_incidents,
    }


async def reconcile_server_incidents(
    session: AsyncSession,
    servers: list[Any],
    *,
    monitor_states: dict[int, Any] | None = None,
    now_dt: datetime | None = None,
) -> tuple[int, int]:
    """Idempotently open/close confirmed server_incidents rows to match live state."""
    ref_now = now_dt or now_utc()
    mon_map = monitor_states or {}

    existing_track = await get_system_setting(session, _TRACKING_STARTED_KEY, "")
    if not existing_track or _parse_iso_dt(existing_track) is None:
        await set_system_setting(session, _TRACKING_STARTED_KEY, ref_now.isoformat())

    active_servers = [s for s in servers if _is_server_lifecycle_active(s)]
    enabled_eu_ids = {
        int(s.id)
        for s in active_servers
        if get_server_role(s) == "eu_hub" and is_eu_hub_enabled(s)
    }

    desired: dict[str, dict[str, Any]] = {}
    for srv in active_servers:
        mon = mon_map.get(srv.id)
        if _is_server_manually_disabled(srv, mon):
            continue
        role = get_server_role(srv)
        db_state = str(getattr(srv, "health_state", "") or "").upper()
        mon_state = str(getattr(mon, "health_state", "") or "").upper() if mon is not None else ""
        cc = _resolve_country_code(srv)
        name_snap = str(getattr(srv, "name", "") or f"Server #{srv.id}")
        extra = getattr(srv, "extra_data", None) or {}

        if ServerHealthState.PROBLEM in (db_state, mon_state):
            key = f"{srv.id}:core:0"
            desired[key] = {
                "incident_key": key,
                "server_id": int(srv.id),
                "related_server_id": None,
                "server_role": role,
                "country_code": cc,
                "server_name_snapshot": name_snap,
                "scope": "core",
                "severity": "down",
                "cause": "healthcheck PROBLEM",
            }

        if role == "ru_hub":
            if bool(getattr(mon, "ingress_problem", False)) or bool(extra.get("ingress_problem", False)):
                key = f"{srv.id}:ingress:0"
                desired[key] = {
                    "incident_key": key,
                    "server_id": int(srv.id),
                    "related_server_id": None,
                    "server_role": role,
                    "country_code": cc,
                    "server_name_snapshot": name_snap,
                    "scope": "ingress",
                    "severity": "partial",
                    "cause": "origin probe failed",
                }
            if bool(getattr(mon, "cdn_problem", False)) or bool(extra.get("cdn_problem", False)):
                key = f"{srv.id}:cdn:0"
                desired[key] = {
                    "incident_key": key,
                    "server_id": int(srv.id),
                    "related_server_id": None,
                    "server_role": role,
                    "country_code": cc,
                    "server_name_snapshot": name_snap,
                    "scope": "cdn",
                    "severity": "partial",
                    "cause": "cdn probe failed",
                }
            for eu_id in sorted(_get_active_auto_blocked_eu_ids(srv, enabled_eu_ids)):
                key = f"{srv.id}:bridge:{eu_id}"
                desired[key] = {
                    "incident_key": key,
                    "server_id": int(srv.id),
                    "related_server_id": int(eu_id),
                    "server_role": role,
                    "country_code": cc,
                    "server_name_snapshot": name_snap,
                    "scope": "bridge",
                    "severity": "partial",
                    "cause": f"bridge to eu_hub #{eu_id} blocked",
                }

    open_rows = await get_open_incidents(session)
    open_keys = {row.incident_key for row in open_rows}

    to_resolve = [row.id for row in open_rows if row.incident_key not in desired]
    to_open = [payload for key, payload in desired.items() if key not in open_keys]

    resolved_count = await resolve_incidents(session, to_resolve, ref_now) if to_resolve else 0
    opened_count = 0
    for payload in to_open:
        if await insert_open_incident(session, started_at=ref_now, **payload):
            opened_count += 1

    if opened_count or resolved_count:
        invalidate_status_cache()
    return opened_count, resolved_count


async def get_user_servers_status(session: AsyncSession) -> dict[str, Any]:
    """Return cached sanitized user-facing server status (15s TTL, single-flight, no node HTTP calls)."""
    global _status_cache
    mono_now = time.monotonic()
    if _status_cache is not None and (mono_now - _status_cache[0]) < _STATUS_CACHE_TTL_SEC:
        return _fresh_cached_payload(_status_cache[1])

    async with _get_status_cache_lock():
        mono_now = time.monotonic()
        if _status_cache is not None and (mono_now - _status_cache[0]) < _STATUS_CACHE_TTL_SEC:
            return _fresh_cached_payload(_status_cache[1])

        ref_now = now_utc()
        since_dt = ref_now - timedelta(days=30)
        servers = await get_all_servers(session)
        incidents = await list_incidents_overlapping(session, since_dt, limit=_MAX_30D_INCIDENTS)
        if len(incidents) >= _MAX_30D_INCIDENTS:
            logger.warning(
                "user servers status hit 30d incident cap (%d); uptime may be slightly overestimated",
                _MAX_30D_INCIDENTS,
            )
        raw_track = await get_system_setting(session, _TRACKING_STARTED_KEY, "")
        track_dt = _parse_iso_dt(raw_track) or ref_now
        ui_config = await load_status_ui_config(session)

        payload = build_servers_status_from_rows(
            servers,
            incidents=incidents,
            tracking_started_at=track_dt,
            ui_config=ui_config,
            now_dt=ref_now,
        )
        _status_cache = (mono_now, payload)
        return payload


async def get_admin_servers_status_config(session: AsyncSession) -> dict[str, Any]:
    """Return status UI config plus all editable status rows with real admin names."""
    servers = await get_all_servers(session)
    cfg = await load_status_ui_config(session)
    hidden_keys = set(cfg["hidden_keys"])
    maintenance_keys = set(cfg["maintenance_keys"])
    custom_names: dict[str, str] = cfg["custom_names"]

    _, infra_item, exit_entries, _ = _collect_status_rows(
        servers,
        hidden_keys=hidden_keys,
    )

    rows: list[dict[str, Any]] = []
    if infra_item is not None:
        rows.append({
            "key": "infra",
            "kind": "infra",
            "server_id": None,
            "admin_name": "Все RU / EU хабы",
            "country_code": "",
            "auto_name": "Инфраструктура подключения",
            "custom_name": custom_names.get("infra", ""),
            "hidden": "infra" in hidden_keys,
            "mode": "maintenance" if "infra" in maintenance_keys else "auto",
            "live_state": infra_item["state"],
        })

    for entry in exit_entries:
        srv_id = entry["srv_id"]
        item_key = entry["item_key"]
        srv = entry["srv"]
        rows.append({
            "key": item_key,
            "kind": "exit",
            "server_id": srv_id,
            "admin_name": str(getattr(srv, "name", "") or f"Server #{srv_id}"),
            "country_code": entry["cc"],
            "auto_name": entry["auto_name"],
            "custom_name": custom_names.get(item_key, ""),
            "hidden": entry["hidden"],
            "mode": "maintenance" if item_key in maintenance_keys else "auto",
            "live_state": entry["state"],
        })

    return {
        "config": cfg,
        "active_banner": resolve_active_banner(cfg, now_utc()),
        "rows": rows,
    }


async def get_admin_servers_incidents(
    session: AsyncSession,
    *,
    limit: int = 60,
) -> dict[str, Any]:
    """Return technical server incident history strictly for admin views."""
    ref_now = now_utc()
    since_30d = ref_now - timedelta(days=30)
    raw_track = await get_system_setting(session, _TRACKING_STARTED_KEY, "")
    track_dt = _parse_iso_dt(raw_track) or ref_now
    rows = await list_recent_incidents(session, limit=limit)
    rows_30d = await list_incidents_overlapping(session, since_30d, limit=_MAX_30D_INCIDENTS)
    if len(rows_30d) >= _MAX_30D_INCIDENTS:
        logger.warning(
            "admin servers incidents hit 30d incident cap (%d); aggregates may be truncated",
            _MAX_30D_INCIDENTS,
        )
    obs_start = max(since_30d, track_dt)
    obs_sec = max(1.0, (ref_now - obs_start).total_seconds())
    merged = _merge_intervals([(r.started_at, r.resolved_at or ref_now) for r in rows_30d])
    aff_sec = sum(_overlap_seconds(s, e, obs_start, ref_now) for s, e in merged)
    uptime_30d = round(max(0.0, min(100.0, 100.0 * (obs_sec - aff_sec) / obs_sec)), 2)

    return {
        "tracking_started_at": track_dt.isoformat(),
        "uptime_30d_pct": uptime_30d,
        "total_30d": len(rows_30d),
        "open_count": sum(1 for r in rows_30d if r.resolved_at is None),
        "incidents": [serialize_incident_admin(r, now_dt=ref_now) for r in rows],
    }


def format_servers_status_tg_html(payload: dict[str, Any]) -> str:
    """Render concise HTML status summary safe for Telegram Bot API."""
    summary = html.escape(str(payload.get("summary") or "Статус серверов"))
    items = payload.get("items") or []
    show_all = bool(payload.get("tg_show_all", False))
    problem_items = [it for it in items if it.get("state") != "ok"]
    display_items = items if show_all else problem_items
    lines = ["<b>Статус серверов</b>", summary]

    banner = payload.get("banner")
    if isinstance(banner, dict) and banner.get("text"):
        b_level = str(banner.get("level") or "warn")
        b_icon = "⚠️" if b_level == "down" else ("🛠" if b_level == "warn" else "ℹ️")
        b_ends = f" (до {html.escape(str(banner['ends_label']))})" if banner.get("ends_label") else ""
        lines.append("")
        lines.append(f"{b_icon} {html.escape(str(banner['text']))}{b_ends}")

    lines.append("")
    if not items:
        lines.append("Список локаций пока пуст.")
    elif not display_items:
        lines.append("🟢 Все локации работают штатно.")
    else:
        for item in display_items:
            emoji = str(item.get("emoji") or "•")
            flag = html.escape(str(item.get("flag") or ""))
            name = html.escape(str(item.get("name") or "Локация"))
            label = html.escape(str(item.get("label") or ""))
            flag_part = f"{flag} " if flag else ""
            lines.append(f"{emoji} {flag_part}{name} — <b>{label}</b>")

    last_inc = payload.get("last_incident")
    if isinstance(last_inc, dict) and last_inc.get("text"):
        lines.append("")
        inc_label = "Текущий сбой" if last_inc.get("active") else "Последний сбой"
        lines.append(f"{inc_label}: {html.escape(str(last_inc['text']))}")

    updated_msk = _format_updated_msk(payload.get("updated_at"))
    lines.append("")
    if updated_msk:
        lines.append(f"<i>Обновлено: {html.escape(updated_msk)} · история в кабинете</i>")
    else:
        lines.append("<i>Подробная история доступна в кабинете</i>")
    return "\n".join(lines)
