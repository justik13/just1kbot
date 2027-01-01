"""Safe, user-facing live server status builder for Telegram bot and Mini App."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from config.enums import ServerHealthState, ServerLifecycleStatus
from database.repositories.servers_repo import get_all_servers, get_server_role
from services.admin_nodes_service import country_code_to_flag
from services.workers.node_monitor import get_server_monitor_state
from utils.datetime_helpers import now_utc

_STATUS_CACHE_TTL_SEC = 15.0
_MSK_TZ = timezone(timedelta(hours=3))
_status_cache: tuple[float, dict[str, Any]] | None = None

_COUNTRY_NAMES_RU: dict[str, str] = {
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


def _resolve_server_state(server: Any) -> str:
    """Resolve safe user-facing state key strictly from DB and monitor state."""
    if not bool(getattr(server, "is_active", False)):
        return "maintenance"
    db_state = str(getattr(server, "health_state", "") or "").upper()
    if db_state == ServerHealthState.MANUAL_DISABLED:
        return "maintenance"
    mon = get_server_monitor_state(server.id, server)
    mon_state = str(mon.health_state or "").upper()
    if mon_state == ServerHealthState.MANUAL_DISABLED:
        return "maintenance"
    if ServerHealthState.PROBLEM in (db_state, mon_state):
        return "down"
    if ServerHealthState.WAITING_CONFIRMATION in (db_state, mon_state):
        return "checking"
    if get_server_role(server) == "ru_hub" and (
        bool(getattr(mon, "ingress_problem", False))
        or bool(getattr(mon, "cdn_problem", False))
    ):
        return "partial"
    return "ok"


def _resolve_country_code(server: Any) -> str:
    extra = getattr(server, "extra_data", None) or {}
    cc = str(extra.get("country_code") or "").strip().upper()
    if cc == "UK":
        cc = "GB"
    if len(cc) == 2 and cc.isalpha():
        return cc
    return ""


def _build_infra_item(ru_states: list[str], eu_states: list[str]) -> dict[str, str] | None:
    if not ru_states and not eu_states:
        return None

    ru_ok = any(s in ("ok", "partial") for s in ru_states) if ru_states else True
    eu_ok = any(s == "ok" for s in eu_states) if eu_states else True
    all_states = ru_states + eu_states

    if ru_ok and eu_ok:
        state_key = "ok" if all(s == "ok" for s in all_states) else "partial"
    elif any(s == "down" for s in all_states):
        state_key = "down"
    elif any(s == "checking" for s in all_states):
        state_key = "checking"
    else:
        state_key = "maintenance"

    label, emoji = _STATE_META[state_key]
    return {
        "flag": "🌐",
        "name": "Инфраструктура подключения",
        "state": state_key,
        "label": label,
        "emoji": emoji,
    }


def build_servers_status_from_rows(servers: list[Any]) -> dict[str, Any]:
    """Build sanitized user-facing status snapshot from Server ORM rows."""
    ru_states: list[str] = []
    eu_states: list[str] = []
    exit_rows: list[tuple[str, str, str, int]] = []

    for srv in servers:
        lifecycle = getattr(srv, "lifecycle_status", None)
        if lifecycle not in (None, ServerLifecycleStatus.ACTIVE):
            continue
        role = get_server_role(srv)
        state_key = _resolve_server_state(srv)
        if role == "ru_hub":
            ru_states.append(state_key)
        elif role == "eu_hub":
            eu_states.append(state_key)
        elif role == "exit_node":
            cc = _resolve_country_code(srv)
            base_name = _COUNTRY_NAMES_RU.get(cc, "Локация")
            flag = str(getattr(srv, "country_flag", "") or "").strip() or country_code_to_flag(cc) or "🌍"
            exit_rows.append((base_name, flag, state_key, int(getattr(srv, "id", 0) or 0)))

    # Sort deterministically by country name, then server ID, and number duplicates.
    exit_rows.sort(key=lambda item: (item[0], item[3]))
    totals_by_name: dict[str, int] = {}
    for base_name, _, _, _ in exit_rows:
        totals_by_name[base_name] = totals_by_name.get(base_name, 0) + 1

    seen_by_name: dict[str, int] = {}
    items: list[dict[str, str]] = []

    infra_item = _build_infra_item(ru_states, eu_states)
    if infra_item is not None:
        items.append(infra_item)

    for base_name, flag, state_key, _ in exit_rows:
        seen_by_name[base_name] = seen_by_name.get(base_name, 0) + 1
        display_name = (
            f"{base_name} #{seen_by_name[base_name]}"
            if totals_by_name[base_name] > 1
            else base_name
        )
        label, emoji = _STATE_META[state_key]
        items.append({
            "flag": flag,
            "name": display_name,
            "state": state_key,
            "label": label,
            "emoji": emoji,
        })

    states = [it["state"] for it in items]
    if not states:
        overall_state = "maintenance"
        summary = "Данные о статусе временно недоступны"
    elif any(s == "down" for s in states):
        overall_state = "down"
        summary = "Есть временные перебои"
    elif any(s in ("partial", "checking") for s in states):
        overall_state = "partial"
        summary = "Наблюдаются частичные перебои"
    elif any(s == "maintenance" for s in states):
        overall_state = "maintenance"
        summary = "Активные локации работают, часть на техработах"
    else:
        overall_state = "ok"
        summary = "Все серверы работают"

    return {
        "overall_state": overall_state,
        "summary": summary,
        "updated_at": now_utc().isoformat(),
        "items": items,
    }


async def get_user_servers_status(session: AsyncSession) -> dict[str, Any]:
    """Return cached user-facing server status snapshot (15s TTL, no node HTTP calls)."""
    global _status_cache
    mono_now = time.monotonic()
    if _status_cache is not None and (mono_now - _status_cache[0]) < _STATUS_CACHE_TTL_SEC:
        return _status_cache[1]

    servers = await get_all_servers(session)
    payload = build_servers_status_from_rows(servers)
    _status_cache = (mono_now, payload)
    return payload


def _format_updated_msk(iso_raw: object) -> str:
    text = str(iso_raw or "").strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_MSK_TZ).strftime("%d.%m %H:%M МСК")
    except ValueError:
        return ""


def format_servers_status_tg_html(payload: dict[str, Any]) -> str:
    """Render concise HTML status text safe for Telegram Bot API."""
    summary = html.escape(str(payload.get("summary") or "Статус серверов"))
    items = payload.get("items") or []
    lines = ["<b>Статус серверов</b>", f"{summary}", ""]
    if not items:
        lines.append("Список локаций пока пуст.")
    else:
        for item in items:
            emoji = str(item.get("emoji") or "•")
            flag = html.escape(str(item.get("flag") or ""))
            name = html.escape(str(item.get("name") or "Локация"))
            label = html.escape(str(item.get("label") or ""))
            lines.append(f"{emoji} {flag} {name} — <b>{label}</b>")
    updated_msk = _format_updated_msk(payload.get("updated_at"))
    if updated_msk:
        lines.append("")
        lines.append(f"<i>Обновлено: {html.escape(updated_msk)}</i>")
    return "\n".join(lines)
