"""Periodic health, disk usage (>85%), and availability monitor for VPN nodes.

Unified Server Health Monitor with persistent state machine:
ONLINE -> WAITING_CONFIRMATION -> PROBLEM -> ONLINE (or MANUAL_DISABLED)
"""
import asyncio
import logging
import os
import re
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiogram import Bot
from cachetools import TTLCache
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import flag_modified

from bot.keyboards.notifications import get_admin_node_keyboard
from bot.texts.backend import TIME_HOURS_LEFT
from bot.texts.runtime.alerts import (
    ALERT_BRIDGE_PARTIAL_EXIT_PROBLEM,
    ALERT_BRIDGE_TSPU_PROBLEM,
    ALERT_BRIDGE_TSPU_PROBLEM_REMINDER,
    ALERT_BRIDGE_TSPU_RESTORED,
    ALERT_CDN_INGRESS_PROBLEM,
    ALERT_CDN_INGRESS_PROBLEM_REMINDER,
    ALERT_CDN_INGRESS_RESTORED,
    ALERT_INGRESS_ERR_TIMEOUT,
    ALERT_INGRESS_PROBLEM,
    ALERT_INGRESS_PROBLEM_REMINDER,
    ALERT_INGRESS_RESTORED,
    ALERT_SERVER_DISK_CRITICAL,
    ALERT_SERVER_HOSTING_TRAFFIC_CRITICAL,
    ALERT_SERVER_HOSTING_TRAFFIC_RESTORED,
    ALERT_SERVER_HOSTING_TRAFFIC_WARN,
    ALERT_SERVER_LAST_APPLY_FAILED,
    ALERT_SERVER_OUTAGE_REMINDER,
    ALERT_SERVER_PROBLEM,
    ALERT_SERVER_RESTORED,
    ALERT_SERVER_SSL_CERT_EXPIRING,
)
from bot.texts.runtime.notifications import (
    TIME_HOURS_MINUTES_FORMAT,
    TIME_MINUTES_FORMAT,
)
from config.constants import (
    ServerHealthState,
    WHITE_INTERNET_CAPABILITY,
    WHITE_INTERNET_SUB_PATH_PREFIX,
)
from config.settings import get_settings
from database.connection import session_scope
from database.models import Server
from database.repositories.servers_repo import (
    V2_NODE_ROLES,
    derive_v2_capabilities,
    extract_extra_int_id_set,
    extract_reported_v2_role,
    get_all_servers,
    get_server_by_id,
    get_server_role,
    get_server_xray_api_url,
    has_caps_telemetry,
    is_eu_hub_enabled,
    is_v2_node_server,
    is_vless_capable_server,
    is_vless_sync_target_server,
    merge_v2_extra_data,
    prune_ru_hub_bridge_state,
    resolve_effective_eu_bridge_config,
    update_server,
    update_server_health_snapshot,
    update_server_xray_epoch_cas,
)
from services.topology_sync_service import _clean_code
from utils.datetime_helpers import now_utc
from utils.telegram import safe, safe_send_message
from utils.traffic_helpers import get_server_hosting_usage

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 60.0  # Частота тиков фонового воркера (1 минута)
CONFIRMATION_DELAY_SECONDS = 60.0  # Пауза между FAIL #1 и FAIL #2 (неблокирующая)
REQUIRED_STABLE_SUCCESSES = 3  # 3 успешных ответа подряд для подтверждения восстановления
DISK_ALERT_COOLDOWN_SECONDS = 3600.0  # 1 час между повторными уведомлениями о диске
REQUIRED_INGRESS_FAILS = 3  # Требуется 3 цикла сбоя подряд (>= 3 мин) перед отправкой алерта
REQUIRED_CDN_FAILS = 5  # Требуется 5 циклов сбоя подряд (~5 мин) для фильтрации трансграничного шума
REQUIRED_INGRESS_SUCCESSES = 2  # Требуется 2 цикла успеха подряд для подтверждения восстановления
REQUIRED_BRIDGE_FAILS = 2  # Требуется 2 цикла сбоя моста подряд (~2 мин) перед переключением и алертом
REQUIRED_BRIDGE_SUCCESSES = 5  # Требуется 5 циклов успеха моста подряд (~5 мин) для возврата в топологию
BRIDGE_BLOCK_COOLDOWN_SECONDS = 900.0  # Минимум 15 минут удержания блокировки моста перед возвратом
BRIDGE_FLAP_WINDOW_SECONDS = 3600.0  # Окно (1 час) для эскалации cooldown при повторном флаппинге
BRIDGE_MAX_FLAP_BACKOFF_EXP = 2  # Максимум x4 (15 -> 30 -> 60 мин) при повторном флаппинге
BRIDGE_HEALTH_DB_HEARTBEAT_SECONDS = 3600.0  # Редкая фиксация healthy heartbeat в БД без ежеминутных записей
INGRESS_RETRY_DELAY = 1.5  # Базовая задержка перед повторным запросом зонда при ошибке/таймауте
INGRESS_PROBE_TOTAL_TIMEOUT = 30.0  # Максимальное время синтетического ingress-зонда
INGRESS_PROBE_CONNECT_TIMEOUT = 25.0  # Запас на трансграничный TLS handshake при пиках нагрузки
OUTAGE_REMINDER_INTERVAL_SECONDS = 3600.0  # 1 час между повторными напоминаниями о продолжающейся аварии
# A hung node can hold a healthcheck for tens of seconds; checking servers in
# bounded parallel batches keeps one degraded node from freezing alerts for
# every other node in the cycle.
CHECK_PARALLELISM = 6


_REMOVABLE_EXTRA_KEYS = (
    "last_apply",
    "ssl_cert",
    "bridge_transport",
    "bridge_xhttp_path",
    "bridge_fp",
)


def _build_v2_extra_patch(
    existing_extra: dict[str, Any] | None,
    status_data: dict[str, Any] | None,
    health_data: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compute changed v2 discovery and health metadata keys without clobbering probe state."""
    base = dict(existing_extra) if isinstance(existing_extra, dict) else {}
    merged = merge_v2_extra_data(base, status_data, health_data)
    for payload in (status_data, health_data):
        if isinstance(payload, dict):
            if isinstance(payload.get("system_load"), dict):
                merged["system_load"] = payload["system_load"]
            if "cdn_domain" in payload and payload["cdn_domain"] is None:
                merged["cdn_domain"] = ""
            if "sub_path_prefix" in payload and not payload["sub_path_prefix"]:
                if "sub_path_prefix" in base:
                    merged["sub_path_prefix"] = base["sub_path_prefix"]
                else:
                    merged.pop("sub_path_prefix", None)

    has_reported_role = (
        (isinstance(status_data, dict) and status_data.get("role") is not None)
        or (isinstance(health_data, dict) and health_data.get("role") is not None)
    )
    if not has_reported_role:
        if "role" in base:
            merged["role"] = base["role"]
        else:
            merged.pop("role", None)

    patch: dict[str, Any] = {}
    for k, v in merged.items():
        if k not in base or base[k] != v:
            patch[k] = v
    for k in _REMOVABLE_EXTRA_KEYS:
        if k in base and k not in merged:
            patch[k] = None
    return patch


def apply_v2_extra_patch(
    existing_extra: dict[str, Any] | None,
    patch: dict[str, Any],
) -> dict[str, Any]:
    """Return a new extra_data dict with a _build_v2_extra_patch diff applied."""
    extra = dict(existing_extra) if isinstance(existing_extra, dict) else {}
    for pk, pv in patch.items():
        if pv is None and pk in _REMOVABLE_EXTRA_KEYS:
            extra.pop(pk, None)
        else:
            extra[pk] = pv
    return extra


def _format_outage_duration(seconds: float) -> str:
    total_mins = max(1, int(seconds // 60))
    hours = total_mins // 60
    minutes = total_mins % 60
    if hours > 0 and minutes > 0:
        return TIME_HOURS_MINUTES_FORMAT.format(hours=hours, minutes=minutes)
    if hours > 0:
        return TIME_HOURS_LEFT.format(hours=hours)
    return TIME_MINUTES_FORMAT.format(minutes=minutes)


_EU_BRIDGE_CONFIG_KEYS = frozenset({
    "relay_port",
    "bridge_transport",
    "bridge_xhttp_path",
    "bridge_fp",
})


def _has_effective_eu_bridge_cfg_change(
    old_extra: dict[str, Any] | None,
    new_extra: dict[str, Any] | None,
) -> bool:
    return resolve_effective_eu_bridge_config(old_extra) != resolve_effective_eu_bridge_config(new_extra)


def _has_ru_reverse_support_change(
    old_extra: dict[str, Any] | None,
    new_extra: dict[str, Any] | None,
) -> bool:
    """Return True if a ru_hub with reverse_eu_ids gained or lost vless_tls (:443) support."""
    if not extract_extra_int_id_set(new_extra, "reverse_eu_ids") and not extract_extra_int_id_set(
        old_extra, "reverse_eu_ids"
    ):
        return False

    def _vless_tls_enabled(extra: dict[str, Any] | None) -> bool | None:
        if not isinstance(extra, dict):
            return None
        mod_errors = extra.get("module_errors")
        if isinstance(mod_errors, dict) and "vless_tls" in mod_errors:
            return False
        mods = extra.get("modules")
        if isinstance(mods, dict) and "vless_tls" in mods:
            vm = mods.get("vless_tls")
            return isinstance(vm, dict) and bool(vm.get("enabled"))
        return None

    return _vless_tls_enabled(old_extra) != _vless_tls_enabled(new_extra)


class ServerMonitorState:
    def __init__(self, server_id: int):
        self.server_id = server_id
        self.health_state = ServerHealthState.ONLINE
        self.consecutive_fails = 0
        self.consecutive_successes = 0
        self.problem_started_at: float | None = None
        self.next_check_at: float | None = None
        self.last_check_monotonic: float = 0.0
        self.last_alert_sent_state: str | None = None
        self.disk_alert_last_sent: float | None = None
        self.last_core_reminder_at: float | None = None
        self.ingress_problem: bool = False
        self.consecutive_ingress_fails: int = 0
        self.consecutive_ingress_successes: int = 0
        self.ingress_problem_started_at: float | None = None
        self.last_ingress_reminder_at: float | None = None
        self.cdn_problem: bool = False
        self.consecutive_cdn_fails: int = 0
        self.consecutive_cdn_successes: int = 0
        self.cdn_problem_started_at: float | None = None
        self.last_cdn_reminder_at: float | None = None
        # Per-eu_hub runtime state (bot wall clock): {"probe_ts": float | None, "db_sync_ts": float, "succs": int}
        self.bridge_runtime: dict[int, dict[str, Any]] = {}

    def sync_from_db_server(self, db_server: Server):
        if db_server:
            if not db_server.is_active:
                self.health_state = ServerHealthState.MANUAL_DISABLED
            else:
                self.health_state = db_server.health_state or ServerHealthState.ONLINE

            self.consecutive_fails = db_server.consecutive_fails or 0
            self.consecutive_successes = db_server.consecutive_successes or 0
            self.last_alert_sent_state = db_server.last_alert_sent_state
            if isinstance(getattr(db_server, "extra_data", None), dict):
                self.ingress_problem = bool(db_server.extra_data.get("ingress_problem", False))
                self.consecutive_ingress_fails = int(db_server.extra_data.get("consecutive_ingress_fails", 0) or 0)
                self.consecutive_ingress_successes = int(db_server.extra_data.get("consecutive_ingress_successes", 0) or 0)
                self.cdn_problem = bool(db_server.extra_data.get("cdn_problem", False))
                self.consecutive_cdn_fails = int(db_server.extra_data.get("consecutive_cdn_fails", 0) or 0)
                self.consecutive_cdn_successes = int(db_server.extra_data.get("consecutive_cdn_successes", 0) or 0)
                saved_ing_start = db_server.extra_data.get("ingress_problem_started_at")
                if saved_ing_start is not None and isinstance(saved_ing_start, (int, float)):
                    now_m = time.monotonic()
                    diff = max(0.0, time.time() - float(saved_ing_start))
                    self.ingress_problem_started_at = now_m - diff
                else:
                    self.ingress_problem_started_at = None
                saved_cdn_start = db_server.extra_data.get("cdn_problem_started_at")
                if saved_cdn_start is not None and isinstance(saved_cdn_start, (int, float)):
                    now_m = time.monotonic()
                    diff = max(0.0, time.time() - float(saved_cdn_start))
                    self.cdn_problem_started_at = now_m - diff
                else:
                    self.cdn_problem_started_at = None
            else:
                self.ingress_problem = False
                self.consecutive_ingress_fails = 0
                self.consecutive_ingress_successes = 0
                self.ingress_problem_started_at = None
                self.last_ingress_reminder_at = None
                self.cdn_problem = False
                self.consecutive_cdn_fails = 0
                self.consecutive_cdn_successes = 0
                self.cdn_problem_started_at = None
                self.last_cdn_reminder_at = None

            if db_server.problem_started_at:
                now_m = time.monotonic()
                diff = (now_utc() - db_server.problem_started_at).total_seconds()
                self.problem_started_at = now_m - max(0.0, diff)
            else:
                self.problem_started_at = None

            if db_server.next_check_at:
                now_m = time.monotonic()
                rem = (db_server.next_check_at - now_utc()).total_seconds()
                self.next_check_at = now_m + max(0.0, rem)
            else:
                self.next_check_at = None


_monitor_states: dict[int, ServerMonitorState] = {}
_server_states = _monitor_states


def get_server_monitor_state(server_id: int, server: Server | None = None) -> ServerMonitorState:
    if server_id not in _monitor_states:
        st = ServerMonitorState(server_id)
        if server:
            st.sync_from_db_server(server)
        _monitor_states[server_id] = st
    return _monitor_states[server_id]


def peek_server_monitor_state(server_id: int) -> ServerMonitorState | None:
    """Return in-memory monitor state without creating or mutating entries."""
    return _monitor_states.get(server_id)


def reset_server_monitor_state(server_id: int, new_state: str = ServerHealthState.ONLINE) -> None:
    st = get_server_monitor_state(server_id)
    st.health_state = new_state
    st.consecutive_fails = 0
    st.consecutive_successes = 0
    st.problem_started_at = None
    st.next_check_at = None
    st.last_alert_sent_state = None
    st.disk_alert_last_sent = None
    st.last_core_reminder_at = None
    st.ingress_problem = False
    st.consecutive_ingress_fails = 0
    st.consecutive_ingress_successes = 0
    st.ingress_problem_started_at = None
    st.last_ingress_reminder_at = None
    st.cdn_problem = False
    st.consecutive_cdn_fails = 0
    st.consecutive_cdn_successes = 0
    st.cdn_problem_started_at = None
    st.last_cdn_reminder_at = None
    st.bridge_runtime.clear()


def clear_server_monitor_state(server_id: int) -> None:
    """Evict server monitor state from memory on server deletion."""
    _monitor_states.pop(server_id, None)


async def _send_admin_alert_msg(bot: Bot, text: str, reply_markup=None) -> bool:
    settings = get_settings()
    admin_ids = settings.ADMIN_IDS
    if not admin_ids:
        return False

    success = False
    for admin_id in admin_ids:
        try:
            msg_id = await safe_send_message(
                bot,
                chat_id=admin_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
            if msg_id:
                success = True
        except Exception as exc:
            logger.warning("Failed to send node monitor alert to admin %s: %s", admin_id, exc)
    return success


VALID_XHTTP_PROBE_STATUSES = frozenset({200, 400, 405, 409, 413})


async def _probe_http_endpoint(
    session: aiohttp.ClientSession,
    probe_url: str,
    *,
    xhttp_mode: bool = False,
) -> tuple[bool, str]:
    """Synthetic HTTP probe; for XHTTP routes allow only genuine Xray XHTTP HTTP status codes."""
    for attempt in range(3):
        try:
            async with session.get(
                probe_url,
                allow_redirects=False,
            ) as probe_resp:
                if xhttp_mode:
                    if probe_resp.status in VALID_XHTTP_PROBE_STATUSES:
                        return (True, str(probe_resp.status))
                elif probe_resp.status == 200:
                    return (True, "200")
                if attempt < 2 and probe_resp.status in (502, 503, 504):
                    await asyncio.sleep(INGRESS_RETRY_DELAY * (attempt + 1))
                    continue
                return (False, str(probe_resp.status))
        except Exception as probe_exc:
            if attempt < 2:
                await asyncio.sleep(INGRESS_RETRY_DELAY * (attempt + 1))
                continue
            err_msg = str(probe_exc).strip()
            if not err_msg:
                if isinstance(probe_exc, (asyncio.TimeoutError, TimeoutError)):
                    err_msg = ALERT_INGRESS_ERR_TIMEOUT
                else:
                    err_msg = type(probe_exc).__name__
            return (False, err_msg)
    return (False, "UNKNOWN")


def _collect_xhttp_paths_by_cdn(extra_dict: dict[str, Any]) -> list[tuple[str, str]]:
    """Collect all unique (cdn_type, normalized_path) pairs from xhttp_locations."""
    xhttp_locations = extra_dict.get("xhttp_locations")
    if not isinstance(xhttp_locations, list):
        return []
    result: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for loc in xhttp_locations:
        if not isinstance(loc, dict) or not loc.get("path"):
            continue
        cdn_hint = str(loc.get("cdn") or "").strip().lower()
        cdn_type = "cdn_turboflare" if cdn_hint == "cdn_turboflare" else "cdn_yandex"
        pair = (cdn_type, "/" + str(loc["path"]).lstrip("/"))
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            result.append(pair)
    return result


def _collect_origin_xhttp_paths(extra_dict: dict[str, Any]) -> list[str]:
    """Collect all unique XHTTP paths served locally by this node."""
    return list(dict.fromkeys(path for _, path in _collect_xhttp_paths_by_cdn(extra_dict)))


async def _probe_origin_paths(
    session: aiohttp.ClientSession,
    domain: str,
    sub_prefix: str,
    extra_dict: dict[str, Any],
) -> tuple[str, tuple[bool, str]]:
    """Probe /ping and all local XHTTP routes on the node domain in parallel."""
    origin_paths: list[tuple[str, bool]] = [(f"{sub_prefix}/ping", False)]
    for xp in _collect_origin_xhttp_paths(extra_dict):
        origin_paths.append((xp, True))
    results = await asyncio.gather(
        *[
            _probe_http_endpoint(session, f"https://{domain}{path}", xhttp_mode=is_xhttp)
            for path, is_xhttp in origin_paths
        ]
    )
    for (op_path, _), res in zip(origin_paths, results, strict=True):
        if not res[0]:
            return op_path, res
    return f"{sub_prefix}/ping", (True, results[0][1])


def _collect_cdn_probe_targets(
    extra_dict: dict[str, Any],
    origin_domain: str | None,
    primary_cdn: str | None,
    sub_prefix: str,
) -> list[tuple[str, str, str, bool]]:
    """Collect distinct (cdn_type, domain, path, is_xhttp) CDN probe targets for a WI hub."""
    cdn_domains_map = extra_dict.get("cdn_domains") if isinstance(extra_dict.get("cdn_domains"), dict) else {}
    explicit_yandex = str(cdn_domains_map.get("cdn_yandex") or "").strip()
    yandex_cdn = str(explicit_yandex or primary_cdn or "").strip()
    turbo_cdn = str(cdn_domains_map.get("cdn_turboflare") or extra_dict.get("turboflare_domain") or "").strip()

    targets: list[tuple[str, str, str, bool]] = []
    seen_url_keys: set[tuple[str, str, bool]] = set()
    origin_clean = str(origin_domain or "").strip().lower()

    def _add(cdn_type: str, dom: str, path: str, is_xhttp: bool) -> None:
        clean_dom = str(dom or "").strip()
        if not clean_dom or clean_dom.lower() == origin_clean:
            return
        clean_path = "/" + str(path or "").lstrip("/")
        url_key = (clean_dom.lower(), clean_path, is_xhttp)
        if url_key not in seen_url_keys:
            seen_url_keys.add(url_key)
            targets.append((cdn_type, clean_dom, clean_path, is_xhttp))

    for dom in (primary_cdn or "", yandex_cdn, turbo_cdn):
        if dom:
            is_turbo_only = (
                dom == turbo_cdn
                and dom != explicit_yandex
                and (dom != str(primary_cdn or "").strip() or bool(cdn_domains_map.get("cdn_turboflare") == dom or extra_dict.get("turboflare_domain") == dom))
            )
            _add("cdn_turboflare" if is_turbo_only else "cdn_yandex", dom, f"{sub_prefix}/ping", False)

    for cdn_type, clean_path in _collect_xhttp_paths_by_cdn(extra_dict):
        loc_cdn = turbo_cdn if cdn_type == "cdn_turboflare" else (yandex_cdn or str(primary_cdn or "").strip())
        if loc_cdn:
            _add(cdn_type, loc_cdn, clean_path, True)

    return targets


def _evaluate_cdn_probe_results(
    cdn_targets: list[tuple[str, str, str, bool]],
    cdn_results: list[tuple[bool, str]],
    primary_cdn: str | None,
    sub_prefix: str,
) -> tuple[str | None, str | None, tuple[bool, str] | None]:
    """Evaluate CDN probe results across active CDN domains."""
    for (_, dom, path, _), res in zip(cdn_targets, cdn_results, strict=True):
        if not res[0]:
            return dom, path, (False, res[1])
    if cdn_targets:
        active_doms = {t[1] for t in cdn_targets}
        display_dom = primary_cdn if (primary_cdn and primary_cdn in active_doms) else cdn_targets[0][1]
        return display_dom, f"{sub_prefix}/ping", (True, cdn_results[0][1])
    return None, None, None


async def _run_topology_sync_with_retry_tracking(context: str, *, only_changed: bool = False) -> None:
    """Run nonblocking v2 topology sync and log retry status (tracked centrally in topology_sync_service)."""
    try:
        from services.topology_sync_service import sync_v2_topology_to_nodes_nonblocking

        results = await sync_v2_topology_to_nodes_nonblocking(only_changed=only_changed)
        failed_ids = [sid for sid, ok in results.items() if not ok]
        if failed_ids:
            logger.warning(
                "v2 topology sync (%s) had failed nodes %s; retry armed for next monitor cycle.",
                context,
                failed_ids,
            )
    except Exception as topo_exc:
        logger.warning(
            "v2 topology sync (%s) failed (%s); retry armed for next monitor cycle.",
            context,
            topo_exc,
        )


def _build_bridge_problem_alert(
    ru_srv: Server,
    eu_srv: Server,
    eu_ip: str,
    err_detail: str,
    remaining_eu: int,
) -> str:
    """Format ALERT_BRIDGE_TSPU_PROBLEM with consistent fallback wording."""
    action_text = (
        f"Трафик автоматически переключён на резервный шлюз (доступно: {remaining_eu})."
        if remaining_eu >= 1
        else "Резервных шлюзов нет — маршрут оставлен в качестве fallback."
    )
    return ALERT_BRIDGE_TSPU_PROBLEM.format(
        ru_name=safe(ru_srv.name),
        ru_id=ru_srv.id,
        eu_name=safe(eu_srv.name),
        eu_id=eu_srv.id,
        eu_ip=safe(eu_ip),
        error_detail=safe(err_detail),
        action_text=action_text,
    )


def _build_bridge_reminder_alert(
    ru_srv: Server,
    eu_srv: Server,
    eu_ip: str,
    err_detail: str,
    started_at: float,
    now_wall: float,
) -> str:
    """Format ALERT_BRIDGE_TSPU_PROBLEM_REMINDER with outage duration."""
    return ALERT_BRIDGE_TSPU_PROBLEM_REMINDER.format(
        ru_name=safe(ru_srv.name),
        ru_id=ru_srv.id,
        eu_name=safe(eu_srv.name),
        eu_id=eu_srv.id,
        eu_ip=safe(eu_ip),
        error_detail=safe(err_detail),
        hours_text=_format_outage_duration(max(60.0, now_wall - started_at)),
    )


async def clear_eu_bridge_block_state_on_ru_hubs(
    session,
    eu_id: int,
    *,
    servers_cache: list[Server] | None = None,
) -> int:
    """Clear stale blocked_eu_ids and bridge_health_state entries for eu_id across RU hubs."""
    target_eu_id = int(eu_id)
    eu_key = str(target_eu_id)
    all_servers = await get_all_servers(session)
    cache_by_id = {s.id: s for s in (servers_cache or ())}
    cleared_count = 0

    for srv in all_servers:
        if get_server_role(srv) != "ru_hub":
            continue
        extra = srv.extra_data if isinstance(srv.extra_data, dict) else {}
        bh_state = extra.get("bridge_health_state") if isinstance(extra.get("bridge_health_state"), dict) else {}
        has_blocked = target_eu_id in extract_extra_int_id_set(extra, "blocked_eu_ids")
        has_bh = eu_key in bh_state
        if not has_blocked and not has_bh:
            continue

        fresh_ru = await get_server_by_id(session, srv.id, for_update=True)
        if fresh_ru is None:
            continue
        ru_extra = dict(fresh_ru.extra_data or {})
        changed = prune_ru_hub_bridge_state(ru_extra, {target_eu_id})
        if changed:
            ru_extra.pop("bridge_problem", None)

        if changed:
            await update_server(session, fresh_ru, extra_data=ru_extra)
            srv.extra_data = ru_extra
            cached_srv = cache_by_id.get(srv.id)
            if cached_srv is not None:
                cached_srv.extra_data = ru_extra
            st_ru = _monitor_states.get(srv.id)
            if st_ru is not None:
                st_ru.bridge_runtime.pop(target_eu_id, None)
            cleared_count += 1

    return cleared_count


def _format_hosting_traffic_alert(template: str, server_name: str, usage: Any) -> str:
    used_gb = usage.host_gb
    used_gb_fmt = (
        f"{int(round(used_gb))}" if abs(used_gb - round(used_gb)) < 0.05 else f"{used_gb:.1f}"
    )
    unit_label = "ГБ" if usage.unit == "gb" else "ГиБ"
    return template.format(
        server_name=safe(server_name),
        used_gb=used_gb_fmt,
        limit_gb=usage.limit_gb,
        unit_label=unit_label,
    )


async def _retry_hosting_limit_critical_alert(
    bot: Bot,
    server: Server,
    extra: dict[str, Any],
    usage: Any,
) -> None:
    """Retry critical 90% alert if a HOSTING_TRAFFIC_LIMIT server was auto-disabled before alert delivery."""
    if not (
        usage.limit_gb is not None
        and usage.pct >= 90.0
        and int(extra.get("hosting_alert_level", 0) or 0) < 90
    ):
        return
    sent_ok = False
    try:
        sent_ok = await _send_admin_alert_msg(
            bot,
            _format_hosting_traffic_alert(ALERT_SERVER_HOSTING_TRAFFIC_CRITICAL, server.name, usage),
            reply_markup=get_admin_node_keyboard(server.id),
        )
    except Exception as exc:
        logger.error(
            "Failed to retry hosting traffic critical alert for server %d: %s",
            server.id,
            exc,
        )
    if sent_ok:
        async with session_scope() as session:
            fresh = await get_server_by_id(session, server.id, for_update=True)
            if (
                fresh
                and not fresh.is_active
                and getattr(fresh, "disabled_reason", None) == "HOSTING_TRAFFIC_LIMIT"
            ):
                fresh_extra = dict(fresh.extra_data or {})
                fresh_usage = get_server_hosting_usage(fresh_extra)
                if fresh_usage.limit_gb is not None and fresh_usage.pct >= 90.0:
                    fresh_extra["hosting_alert_level"] = 90
                    fresh_extra["hosting_alert_cycle"] = fresh_usage.current_cycle
                    await update_server(session, fresh, extra_data=fresh_extra)
                    server.extra_data = fresh_extra


async def _try_reenable_hosting_limit_server(
    bot: Bot,
    server: Server,
    st: ServerMonitorState,
) -> tuple[bool, ServerMonitorState, bool]:
    """Re-enable a node disabled for HOSTING_TRAFFIC_LIMIT once a new billing cycle < 90% starts.

    Returns (re_enabled, monitor_state, topology_dirty).
    """
    if getattr(server, "disabled_reason", None) != "HOSTING_TRAFFIC_LIMIT":
        return False, st, False

    extra = dict(server.extra_data or {})
    usage = get_server_hosting_usage(extra)
    alert_cycle = extra.get("hosting_alert_cycle")
    if not (
        usage.limit_gb is not None
        and alert_cycle
        and usage.current_cycle != alert_cycle
        and usage.pct < 90.0
    ):
        await _retry_hosting_limit_critical_alert(bot, server, extra, usage)
        return False, st, False

    re_enabled = False
    async with session_scope() as session:
        fresh = await get_server_by_id(session, server.id, for_update=True)
        if (
            fresh
            and not fresh.is_active
            and getattr(fresh, "disabled_reason", None) == "HOSTING_TRAFFIC_LIMIT"
        ):
            fresh_extra = dict(fresh.extra_data or {})
            fresh_usage = get_server_hosting_usage(fresh_extra)
            fresh_alert_cycle = fresh_extra.get("hosting_alert_cycle")
            if (
                fresh_usage.limit_gb is not None
                and fresh_alert_cycle
                and fresh_usage.current_cycle != fresh_alert_cycle
                and fresh_usage.pct < 90.0
            ):
                fresh_extra["hosting_alert_level"] = 80 if fresh_usage.pct >= 80.0 else 0
                fresh_extra["hosting_alert_cycle"] = fresh_usage.current_cycle
                await update_server(
                    session,
                    fresh,
                    is_active=True,
                    disabled_reason=None,
                    disabled_at=None,
                    health_state=ServerHealthState.ONLINE,
                    consecutive_fails=0,
                    consecutive_successes=0,
                    problem_started_at=None,
                    next_check_at=None,
                    last_alert_sent_state=None,
                    extra_data=fresh_extra,
                )
                server.is_active = True
                server.disabled_reason = None
                server.disabled_at = None
                server.health_state = ServerHealthState.ONLINE
                server.extra_data = fresh_extra
                reset_server_monitor_state(server.id, ServerHealthState.ONLINE)
                st = get_server_monitor_state(server.id, server)
                re_enabled = True

    if re_enabled:
        try:
            await _send_admin_alert_msg(
                bot,
                ALERT_SERVER_HOSTING_TRAFFIC_RESTORED.format(
                    server_name=safe(server.name),
                    cycle=usage.current_cycle,
                ),
                reply_markup=get_admin_node_keyboard(server.id),
            )
        except Exception as exc:
            logger.error(
                "Failed to deliver hosting traffic recovery alert for server %d: %s",
                server.id,
                exc,
            )
    return re_enabled, st, re_enabled


_BRIDGE_TAG_PREFIXES = ("bridge-std-", "bridge-bi-")
_BRIDGE_EU_SUFFIX_RE = re.compile(r"^(.*)-eu(\d+)$", re.IGNORECASE)
_EXIT_ID_LOC_RE = re.compile(r"^exit(\d+)$", re.IGNORECASE)


def _resolve_partial_exit_server(
    tag: str,
    eu_id: int | None,
    exit_nodes_by_loc: dict[str, Server],
    exit_nodes_by_id: dict[int, Server],
) -> Server | None:
    """Resolve a bridge outbound tag like `bridge-std-exit27-eu33` to its exit_node Server."""
    clean = str(tag or "").strip().lower()
    for prefix in _BRIDGE_TAG_PREFIXES:
        if clean.startswith(prefix):
            clean = clean[len(prefix):]
            break
    m_eu = _BRIDGE_EU_SUFFIX_RE.match(clean)
    tag_eu_id = int(m_eu.group(2)) if m_eu else eu_id
    if m_eu:
        clean = m_eu.group(1)
    clean = _clean_code(clean, "")
    if not clean:
        return None
    if clean in exit_nodes_by_loc:
        return exit_nodes_by_loc[clean]
    if tag_eu_id is not None:
        max_loc_len = max(0, 32 - len(f"-eu{tag_eu_id}"))
        if len(clean) == max_loc_len:
            matches = [
                srv
                for loc, srv in exit_nodes_by_loc.items()
                if loc[:max_loc_len] == clean
            ]
            if len(matches) == 1:
                return matches[0]
    m = _EXIT_ID_LOC_RE.match(clean)
    if m:
        return exit_nodes_by_id.get(int(m.group(1)))
    return None


def _is_exit_node_online(server: Server) -> bool:
    """Return True when an exit node is active and ONLINE in both DB and monitor state."""
    return (
        bool(server.is_active)
        and server.health_state == ServerHealthState.ONLINE
        and get_server_monitor_state(server.id, server).health_state == ServerHealthState.ONLINE
    )


async def _evaluate_ru_hub_bridge_health(
    bot: Bot,
    server: Server,
    bridge_health_map: dict[str, Any],
    eu_hubs_by_id: dict[int, Server],
    eu_hubs_by_ip: dict[str, Server],
    eu_hubs_by_domain: dict[str, Server],
    all_enabled_eu_ids: set[int],
    *,
    skip_eu_ids: set[int] | None = None,
    exit_nodes: list[Server] | None = None,
) -> bool:
    """Persist per-bridge TSPU block/recovery state for a healthy ru_hub and dispatch alerts.

    Returns True if blocked_eu_ids changed and topology sync is needed.
    """
    exit_nodes_by_id: dict[int, Server] = {}
    exit_nodes_by_loc: dict[str, Server] = {}
    for ex in (exit_nodes or ()):
        exit_nodes_by_id[ex.id] = ex
        ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
        loc_code = _clean_code(ex_extra.get("location_code"), f"exit{ex.id}")
        exit_nodes_by_loc.setdefault(loc_code, ex)
        exit_nodes_by_loc.setdefault(f"exit{ex.id}", ex)

    topology_dirty = False
    bridge_alerts_to_send: list[tuple[str, str, str, float | None]] = []
    bridge_lock_key = 9_000_000_000 + int(server.id)
    st_ru_post: ServerMonitorState | None = None
    next_runtime_post: dict[int, dict[str, Any]] = {}
    bridge_runtime_should_prune = False
    bridge_runtime_active_ids: set[int] = set()

    async with session_scope() as session:
        bind = getattr(session, "bind", None)
        if not bind and hasattr(session, "sync_session"):
            bind = getattr(session.sync_session, "bind", None)
        if bind and getattr(bind, "dialect", None) and getattr(bind.dialect, "name", None) == "postgresql":
            got_bridge_lock = bool(await session.scalar(select(func.pg_try_advisory_xact_lock(bridge_lock_key))))
        else:
            got_bridge_lock = True

        if got_bridge_lock:
            fresh_ru = await get_server_by_id(session, server.id, for_update=True)
            if fresh_ru is None:
                logger.debug(
                    "ru_hub %d was deleted during health check; skipping bridge TSPU state/alerts.",
                    server.id,
                )
            else:
                ru_extra = dict(fresh_ru.extra_data or {})
                st_ru = get_server_monitor_state(server.id, fresh_ru)
                bh_state: dict[str, dict[str, Any]] = dict(ru_extra.get("bridge_health_state") or {})
                manual_blocked = extract_extra_int_id_set(ru_extra, "manual_blocked_eu_ids")
                live_online_eu_ids = {
                    eid
                    for eid, esrv in eu_hubs_by_id.items()
                    if eid in all_enabled_eu_ids
                    and esrv.is_active
                    and esrv.health_state == ServerHealthState.ONLINE
                    and get_server_monitor_state(eid, esrv).health_state == ServerHealthState.ONLINE
                }
                eff_online_eu_ids = (live_online_eu_ids - manual_blocked) or live_online_eu_ids
                raw_active_auto = all_enabled_eu_ids - manual_blocked
                active_auto_eu_ids = (raw_active_auto if raw_active_auto else all_enabled_eu_ids) | eff_online_eu_ids
                prev_blocked = extract_extra_int_id_set(ru_extra, "blocked_eu_ids")
                new_blocked = {eid for eid in prev_blocked if eid in active_auto_eu_ids}
                bh_changed = new_blocked != prev_blocked
                now_wall = time.time()
                next_runtime: dict[int, dict[str, Any]] = {}

                # Prune state entries only for deleted/disabled/manually-excluded eu_hubs (not transient WAITING_CONFIRMATION)
                for stale_k in list(bh_state.keys()):
                    if not stale_k.isdigit() or int(stale_k) not in active_auto_eu_ids:
                        bh_state.pop(stale_k, None)
                        bh_changed = True

                def _count_remaining_online_eus() -> int:
                    return len(eff_online_eu_ids - new_blocked)

                def _maybe_queue_reminder(entry: dict[str, Any], eu_key: str, eu_srv: Server, eu_ip: str, err_detail: str) -> None:
                    last_rem = entry.get("last_reminder_at")
                    if isinstance(last_rem, (int, float)) and (now_wall - float(last_rem)) >= OUTAGE_REMINDER_INTERVAL_SECONDS:
                        started = float(entry.get("started_at") or last_rem)
                        bridge_alerts_to_send.append((
                            "reminder",
                            eu_key,
                            _build_bridge_reminder_alert(server, eu_srv, eu_ip, err_detail, started, now_wall),
                            now_wall,
                        ))

                for eu_ip, probe_info in bridge_health_map.items():
                    if not isinstance(probe_info, dict):
                        continue
                    eu_srv = eu_hubs_by_ip.get(str(eu_ip).strip())
                    if eu_srv is None:
                        probe_sni = str(probe_info.get("sni") or "").strip().lower().rstrip(".")
                        if probe_sni:
                            eu_srv = eu_hubs_by_domain.get(probe_sni)
                    if (
                        not eu_srv
                        or (skip_eu_ids and eu_srv.id in skip_eu_ids)
                        or eu_srv.id not in active_auto_eu_ids
                        or not eu_srv.is_active
                        or eu_srv.health_state != ServerHealthState.ONLINE
                        or get_server_monitor_state(eu_srv.id, eu_srv).health_state != ServerHealthState.ONLINE
                    ):
                        continue

                    eu_key = str(eu_srv.id)
                    entry = dict(bh_state.get(eu_key) or {})
                    was_blocked = bool(entry.get("blocked", False))
                    prev_fails = int(entry.get("fails", 0) or 0)
                    prev_succs = int(entry.get("successes", 0) or 0)
                    prev_error = entry.get("last_error")
                    rt = st_ru.bridge_runtime.get(eu_srv.id) or {}
                    probe_ok = bool(probe_info.get("ok", False))
                    err_detail = str(probe_info.get("error") or "probe failed")
                    raw_checked_at = probe_info.get("checked_at")
                    probe_checked_at = float(raw_checked_at) if isinstance(raw_checked_at, (int, float)) else None
                    is_duplicate_sample = probe_checked_at is not None and (
                        entry.get("last_checked_at") == probe_checked_at
                        or rt.get("probe_ts") == probe_checked_at
                    )

                    if is_duplicate_sample:
                        if was_blocked:
                            new_blocked.add(eu_srv.id)
                            if entry.get("problem_alert_sent") is False:
                                bridge_alerts_to_send.append((
                                    "problem",
                                    eu_key,
                                    _build_bridge_problem_alert(
                                        server, eu_srv, eu_ip, err_detail, _count_remaining_online_eus()
                                    ),
                                    now_wall,
                                ))
                            else:
                                _maybe_queue_reminder(entry, eu_key, eu_srv, eu_ip, err_detail)
                        continue

                    if not probe_ok:
                        if probe_checked_at is not None:
                            entry["last_checked_at"] = probe_checked_at
                        fails = prev_fails + 1
                        entry["fails"] = fails
                        entry["successes"] = 0
                        entry["last_error"] = err_detail
                        entry.pop("partial_fails", None)
                        entry.pop("partial_fails_by_exit", None)
                        entry.pop("partial_failed_exits", None)
                        entry.pop("alerted_partial_exits", None)
                        entry.pop("last_partial_alert_at", None)
                        bh_changed = True
                        next_runtime[eu_srv.id] = {
                            "probe_ts": probe_checked_at,
                            "db_sync_ts": now_wall,
                            "succs": 0,
                        }

                        if not was_blocked and fails >= REQUIRED_BRIDGE_FAILS:
                            last_unblocked_at = entry.get("last_unblocked_at")
                            if (
                                isinstance(last_unblocked_at, (int, float))
                                and (now_wall - float(last_unblocked_at)) <= BRIDGE_FLAP_WINDOW_SECONDS
                            ):
                                flap_count = min(
                                    int(entry.get("flap_count", 0) or 0) + 1,
                                    BRIDGE_MAX_FLAP_BACKOFF_EXP,
                                )
                            else:
                                flap_count = 0
                            cooldown_sec = BRIDGE_BLOCK_COOLDOWN_SECONDS * (2**flap_count)
                            entry["blocked"] = True
                            entry["started_at"] = now_wall
                            entry["flap_count"] = flap_count
                            entry["unblock_not_before"] = now_wall + cooldown_sec
                            entry["problem_alert_sent"] = False
                            entry["last_reminder_at"] = None
                            new_blocked.add(eu_srv.id)
                            bridge_alerts_to_send.append((
                                "problem",
                                eu_key,
                                _build_bridge_problem_alert(
                                    server, eu_srv, eu_ip, err_detail, _count_remaining_online_eus()
                                ),
                                now_wall,
                            ))
                        elif was_blocked:
                            new_blocked.add(eu_srv.id)
                            if entry.get("problem_alert_sent") is False:
                                bridge_alerts_to_send.append((
                                    "problem",
                                    eu_key,
                                    _build_bridge_problem_alert(
                                        server, eu_srv, eu_ip, err_detail, _count_remaining_online_eus()
                                    ),
                                    now_wall,
                                ))
                            else:
                                last_rem = entry.get("last_reminder_at")
                                if not isinstance(last_rem, (int, float)):
                                    entry["last_reminder_at"] = now_wall
                                    bh_changed = True
                                else:
                                    _maybe_queue_reminder(entry, eu_key, eu_srv, eu_ip, err_detail)
                    else:
                        raw_failed_exits = probe_info.get("failed_exits")
                        failed_exits = (
                            sorted({str(t).strip() for t in raw_failed_exits if str(t).strip()})
                            if isinstance(raw_failed_exits, list)
                            else []
                        )
                        raw_fails_by_exit = entry.get("partial_fails_by_exit")
                        prev_fails_by_exit = (
                            {
                                str(k).strip(): int(v)
                                for k, v in raw_fails_by_exit.items()
                                if str(k).strip() and isinstance(v, (int, float)) and int(v) > 0
                            }
                            if isinstance(raw_fails_by_exit, dict)
                            else {}
                        )
                        prev_partial_fails = int(entry.get("partial_fails", 0) or 0)
                        prev_failed_exits = entry.get("partial_failed_exits")
                        prev_alerted_exits = entry.get("alerted_partial_exits")
                        prev_failed_exits_norm = (
                            sorted({str(t).strip() for t in prev_failed_exits if str(t).strip()})
                            if isinstance(prev_failed_exits, list)
                            else []
                        )
                        prev_last_partial_alert = entry.get("last_partial_alert_at")
                        has_partial_state = (
                            prev_partial_fails > 0
                            or bool(prev_fails_by_exit)
                            or bool(prev_failed_exits_norm)
                            or bool(prev_alerted_exits)
                            or prev_last_partial_alert is not None
                        )
                        has_online_failed_exits = False
                        partial_state_changed = False
                        pending_partial_alert: list[str] | None = None
                        if failed_exits:
                            entry.pop("partial_fails", None)
                            entry["partial_failed_exits"] = failed_exits
                            # Count consecutive failures only for exits that are ONLINE globally
                            # (or unresolved); already-down exits keep partial_failed_exits for
                            # diagnostics without bypassing debounce or spamming route alerts.
                            next_fails_by_exit: dict[str, int] = {}
                            for tag in failed_exits:
                                ex_srv = _resolve_partial_exit_server(
                                    tag, eu_srv.id, exit_nodes_by_loc, exit_nodes_by_id
                                )
                                if ex_srv is None or _is_exit_node_online(ex_srv):
                                    next_fails_by_exit[tag] = prev_fails_by_exit.get(tag, 0) + 1
                            has_online_failed_exits = bool(next_fails_by_exit)
                            if next_fails_by_exit:
                                entry["partial_fails_by_exit"] = next_fails_by_exit
                            else:
                                entry.pop("partial_fails_by_exit", None)

                            active_online_set = set(next_fails_by_exit)
                            alerted_pruned = (
                                sorted(
                                    {str(t).strip() for t in prev_alerted_exits if str(t).strip()}
                                    & active_online_set
                                )
                                if isinstance(prev_alerted_exits, list)
                                else []
                            )
                            if alerted_pruned:
                                entry["alerted_partial_exits"] = alerted_pruned
                            else:
                                entry.pop("alerted_partial_exits", None)
                                entry.pop("last_partial_alert_at", None)

                            partial_state_changed = (
                                prev_partial_fails > 0
                                or prev_failed_exits_norm != failed_exits
                                or next_fails_by_exit != prev_fails_by_exit
                                or bool(prev_alerted_exits) != bool(alerted_pruned)
                                or (
                                    isinstance(prev_alerted_exits, list)
                                    and sorted({str(t).strip() for t in prev_alerted_exits if str(t).strip()})
                                    != alerted_pruned
                                )
                                or (not alerted_pruned and prev_last_partial_alert is not None)
                            )

                            alertable_exits = [
                                tag for tag, cnt in next_fails_by_exit.items() if cnt >= REQUIRED_BRIDGE_FAILS
                            ]
                            if alertable_exits:
                                last_partial_alert = entry.get("last_partial_alert_at")
                                has_new_failed_exit = bool(set(alertable_exits) - set(alerted_pruned))
                                if (
                                    has_new_failed_exit
                                    or not isinstance(last_partial_alert, (int, float))
                                    or (now_wall - float(last_partial_alert)) >= OUTAGE_REMINDER_INTERVAL_SECONDS
                                ):
                                    pending_partial_alert = list(alertable_exits)
                        elif has_partial_state:
                            entry.pop("partial_fails", None)
                            entry.pop("partial_fails_by_exit", None)
                            entry.pop("partial_failed_exits", None)
                            entry.pop("alerted_partial_exits", None)
                            entry.pop("last_partial_alert_at", None)
                            partial_state_changed = True

                        # When every failed exit is globally offline and partial_failed_exits
                        # is unchanged, avoid rewriting bridge_health_state every minute.
                        only_offline_partial_steady = (
                            bool(failed_exits)
                            and not has_online_failed_exits
                            and not partial_state_changed
                        )
                        steady_healthy = (
                            (not was_blocked)
                            and prev_fails == 0
                            and not prev_error
                            and prev_succs >= 1
                            and ((not failed_exits and not has_partial_state) or only_offline_partial_steady)
                        )
                        base_succs = max(prev_succs, int(rt.get("succs") or 0)) if steady_healthy else prev_succs
                        succs = base_succs + 1
                        unblock_not_before = entry.get("unblock_not_before")
                        if isinstance(unblock_not_before, (int, float)):
                            cooldown_elapsed = now_wall >= float(unblock_not_before)
                        else:
                            started = entry.get("started_at")
                            cooldown_elapsed = (
                                not isinstance(started, (int, float))
                                or (now_wall - float(started)) >= BRIDGE_BLOCK_COOLDOWN_SECONDS
                            )
                        last_db_sync = rt.get("db_sync_ts")
                        heartbeat_due = (
                            not isinstance(last_db_sync, (int, float))
                            or (now_wall - float(last_db_sync)) >= BRIDGE_HEALTH_DB_HEARTBEAT_SECONDS
                        )
                        if not steady_healthy or heartbeat_due:
                            if probe_checked_at is not None:
                                entry["last_checked_at"] = probe_checked_at
                            entry["successes"] = succs
                            entry["fails"] = 0
                            entry["last_error"] = None
                            if was_blocked and succs >= REQUIRED_BRIDGE_SUCCESSES and cooldown_elapsed:
                                entry["blocked"] = False
                                entry["started_at"] = None
                                entry["last_reminder_at"] = None
                                entry["last_unblocked_at"] = now_wall
                                entry.pop("unblock_not_before", None)
                                entry.pop("problem_alert_sent", None)
                                new_blocked.discard(eu_srv.id)
                                bridge_alerts_to_send.append((
                                    "restored",
                                    eu_key,
                                    ALERT_BRIDGE_TSPU_RESTORED.format(
                                        ru_name=safe(server.name),
                                        ru_id=server.id,
                                        eu_name=safe(eu_srv.name),
                                        eu_id=eu_srv.id,
                                        eu_ip=safe(eu_ip),
                                    ),
                                    None,
                                ))
                            elif was_blocked:
                                new_blocked.add(eu_srv.id)
                            bh_changed = True
                            next_runtime[eu_srv.id] = {
                                "probe_ts": probe_checked_at,
                                "db_sync_ts": now_wall,
                                "succs": succs,
                            }
                        else:
                            next_runtime[eu_srv.id] = {
                                "probe_ts": probe_checked_at if probe_checked_at is not None else rt.get("probe_ts"),
                                "db_sync_ts": last_db_sync,
                                "succs": succs,
                            }
                        if pending_partial_alert is not None:
                            failed_labels: list[str] = []
                            for tag in pending_partial_alert:
                                ex_srv = _resolve_partial_exit_server(
                                    tag, eu_srv.id, exit_nodes_by_loc, exit_nodes_by_id
                                )
                                label = f"{ex_srv.name} (ID: {ex_srv.id})" if ex_srv is not None else tag
                                if label not in failed_labels:
                                    failed_labels.append(label)
                            status_note = (
                                "Внешний шлюз исключён из рабочей топологии по результатам проверки."
                                if entry.get("blocked")
                                else "Связь между шлюзами работает, остальные выходы доступны."
                            )
                            bridge_alerts_to_send.append((
                                "partial",
                                eu_key,
                                ALERT_BRIDGE_PARTIAL_EXIT_PROBLEM.format(
                                    ru_name=safe(server.name),
                                    ru_id=server.id,
                                    eu_name=safe(eu_srv.name),
                                    eu_id=eu_srv.id,
                                    eu_ip=safe(eu_ip),
                                    failed_exits=safe(", ".join(failed_labels)),
                                    status_note=status_note,
                                ),
                                (now_wall, pending_partial_alert),
                            ))

                    bh_state[eu_key] = entry

                all_bridges_down = bool(eff_online_eu_ids) and eff_online_eu_ids.issubset(new_blocked)
                prev_bridge_problem = bool(ru_extra.get("bridge_problem", False))
                bridge_problem_changed = all_bridges_down != prev_bridge_problem

                if (bh_changed or bridge_problem_changed) and fresh_ru:
                    sorted_blocked = sorted(new_blocked)

                    def _effective_bridge_partition(blocked: set[int]) -> tuple[tuple[int, ...], tuple[int, ...]]:
                        avail = sorted(active_auto_eu_ids - blocked)
                        if avail:
                            return tuple(avail), tuple(sorted(active_auto_eu_ids & blocked))
                        return tuple(sorted(active_auto_eu_ids)), ()

                    if bh_changed and _effective_bridge_partition(new_blocked) != _effective_bridge_partition(prev_blocked):
                        topology_dirty = True
                    ru_extra["bridge_health_state"] = bh_state
                    if sorted_blocked:
                        ru_extra["blocked_eu_ids"] = sorted_blocked
                    else:
                        ru_extra.pop("blocked_eu_ids", None)
                    if all_bridges_down:
                        ru_extra["bridge_problem"] = True
                    else:
                        ru_extra.pop("bridge_problem", None)
                    await update_server(session, fresh_ru, extra_data=ru_extra)
                    server.extra_data = ru_extra
                    st_ru_post = st_ru
                    next_runtime_post = next_runtime
                    bridge_runtime_should_prune = True
                    bridge_runtime_active_ids = set(active_auto_eu_ids)
                elif not (bh_changed or bridge_problem_changed) and next_runtime:
                    st_ru_post = st_ru
                    next_runtime_post = next_runtime

    if st_ru_post is not None:
        if bridge_runtime_should_prune:
            for stale_eid in [eid for eid in st_ru_post.bridge_runtime if eid not in bridge_runtime_active_ids]:
                st_ru_post.bridge_runtime.pop(stale_eid, None)
        if next_runtime_post:
            st_ru_post.bridge_runtime.update(next_runtime_post)

    sent_bridge_timestamps: list[tuple[str, str, float, list[str] | None]] = []
    for alert_kind, eu_key, b_alert, reminder_payload in bridge_alerts_to_send:
        try:
            sent_ok = await _send_admin_alert_msg(
                bot,
                b_alert,
                reply_markup=get_admin_node_keyboard(server.id),
            )
            if sent_ok:
                if alert_kind == "partial" and isinstance(reminder_payload, tuple):
                    rem_ts, partial_exits_ack = reminder_payload
                    sent_bridge_timestamps.append((alert_kind, eu_key, rem_ts, partial_exits_ack))
                elif alert_kind in ("problem", "reminder") and reminder_payload is not None:
                    sent_bridge_timestamps.append((alert_kind, eu_key, reminder_payload, None))
            else:
                logger.warning(
                    "Bridge TSPU %s alert not delivered for ru_hub %d (eu=%s); will retry.",
                    alert_kind,
                    server.id,
                    eu_key,
                )
        except Exception as exc:
            logger.error("Failed to deliver bridge TSPU alert for ru_hub %d: %s", server.id, exc)

    if sent_bridge_timestamps:
        try:
            async with session_scope() as session:
                fresh_ru_ack = await get_server_by_id(session, server.id, for_update=True)
                if fresh_ru_ack is not None:
                    ack_extra = dict(fresh_ru_ack.extra_data or {})
                    ack_bh = dict(ack_extra.get("bridge_health_state") or {})
                    ack_changed = False
                    for alert_kind, eu_key, reminder_ts, partial_exits_ack in sent_bridge_timestamps:
                        if eu_key in ack_bh and isinstance(ack_bh[eu_key], dict):
                            ack_entry = dict(ack_bh[eu_key])
                            if alert_kind == "partial":
                                current_online_fails = ack_entry.get("partial_fails_by_exit")
                                if isinstance(current_online_fails, dict) and current_online_fails:
                                    if partial_exits_ack is not None:
                                        acked = sorted(set(partial_exits_ack) & set(current_online_fails))
                                        if not acked:
                                            continue
                                        ack_entry["alerted_partial_exits"] = acked
                                    ack_entry["last_partial_alert_at"] = reminder_ts
                                    ack_bh[eu_key] = ack_entry
                                    ack_changed = True
                                continue
                            else:
                                ack_entry["last_reminder_at"] = reminder_ts
                                if alert_kind == "problem":
                                    ack_entry["problem_alert_sent"] = True
                            ack_bh[eu_key] = ack_entry
                            ack_changed = True
                    if ack_changed:
                        ack_extra["bridge_health_state"] = ack_bh
                        await update_server(session, fresh_ru_ack, extra_data=ack_extra)
                        server.extra_data = ack_extra
        except Exception as ack_exc:
            logger.warning(
                "Failed to persist bridge alert timestamps for ru_hub %d: %s",
                server.id,
                ack_exc,
            )

    return topology_dirty


@dataclass(slots=True)
class _MonitorCycleContext:
    bot: Bot
    now_m: float
    servers: list[Server]
    eu_hubs_by_id: dict[int, Server]
    eu_hubs_by_ip: dict[str, Server]
    eu_hubs_by_domain: dict[str, Server]
    all_enabled_eu_ids: set[int]
    eu_bridge_cfg_changed_ids: set[int]
    shared_probe_sess: aiohttp.ClientSession
    invalidate_pushed_topology_hash: Any
    topology_dirty: bool = False


def _sync_probe_problem_state(
    st: ServerMonitorState,
    db_extra: dict[str, Any],
    kind: str,
    now_m: float,
) -> bool:
    """Synchronize in-memory ingress/CDN failure counters from persisted server extra_data."""
    problem_attr = f"{kind}_problem"
    fails_key = f"consecutive_{kind}_fails"
    successes_key = f"consecutive_{kind}_successes"
    started_key = f"{kind}_problem_started_at"

    db_problem = bool(db_extra.get(problem_attr))
    if db_problem:
        setattr(st, problem_attr, True)
    if fails_key in db_extra:
        setattr(st, fails_key, int(db_extra.get(fails_key) or 0))
    if successes_key in db_extra:
        setattr(st, successes_key, int(db_extra.get(successes_key) or 0))

    saved_start = db_extra.get(started_key)
    if saved_start is not None and isinstance(saved_start, (int, float)):
        if getattr(st, started_key) is None:
            diff = max(0.0, time.time() - float(saved_start))
            setattr(st, started_key, now_m - diff)
    elif not db_problem and not getattr(st, problem_attr):
        setattr(st, started_key, None)
    return db_problem


async def _probe_xray_health(server: Server) -> tuple[bool, Any, Any]:
    """Run core Xray node health check with error isolation."""
    try:
        from services.xray_node_client import XrayNodeClient

        xray_url = get_server_xray_api_url(server)
        if not xray_url:
            logger.warning(
                "Xray capability advertised but no valid Xray API URL for server %s (%s)",
                server.id,
                server.name,
            )
            return False, None, None
        async with XrayNodeClient(timeout=10.0) as xray_client:
            return await xray_client.check_health(xray_url, server.api_key)
    except Exception as exc:
        logger.warning(
            "Xray healthcheck exception for server %s (%s): %s",
            server.id, server.name, exc,
        )
        return False, None, None


async def _probe_server_ingress_and_cdn(
    shared_probe_sess: aiohttp.ClientSession,
    server: Server,
    sub_prefix: str,
) -> tuple[
    str | None,
    str | None,
    str | None,
    tuple[bool, str] | None,
    str | None,
    str | None,
    tuple[bool, str] | None,
]:
    """Run synthetic origin and CDN ingress probes for White Internet hubs."""
    origin_probe_result: tuple[bool, str] | None = None
    cdn_probe_result: tuple[bool, str] | None = None
    origin_domain: str | None = None
    cdn_domain: str | None = None
    origin_probe_endpoint: str | None = None
    cdn_probe_domain: str | None = None
    cdn_probe_endpoint: str | None = None

    try:
        node_role = get_server_role(server)
        extra_dict = server.extra_data if isinstance(getattr(server, "extra_data", None), dict) else {}
        has_bot_proxy = bool(extra_dict.get("bot_domain")) or bool((extra_dict.get("modules") or {}).get("bot_proxy"))
        is_wi_hub = has_bot_proxy and node_role not in ("eu_hub", "exit_node") and (
            node_role == "ru_hub"
            or WHITE_INTERNET_CAPABILITY in (getattr(server, "capabilities", None) or [])
            or bool(extra_dict.get("cdn_domain"))
            or bool(extra_dict.get("cdn_domains"))
        )
        if is_wi_hub:
            origin_domain = extra_dict.get("domain")
            cdn_domain = extra_dict.get("cdn_domain")
            if not origin_domain and server.api_url:
                parsed = urlsplit(server.api_url)
                if parsed.hostname and not parsed.hostname.replace(".", "").isdigit() and parsed.hostname != "localhost":
                    origin_domain = parsed.hostname

            if origin_domain:
                origin_domain = str(origin_domain).strip()
            if cdn_domain:
                cdn_domain = str(cdn_domain).strip()

            cdn_targets = _collect_cdn_probe_targets(
                extra_dict, origin_domain, cdn_domain, sub_prefix
            )

            if origin_domain and cdn_targets:
                # Dual probe: probe local Origin (/ping + all XHTTP routes) and active CDN targets in parallel
                cdn_tasks = [
                    _probe_http_endpoint(
                        shared_probe_sess,
                        f"https://{dom}{path}",
                        xhttp_mode=is_xhttp,
                    )
                    for _, dom, path, is_xhttp in cdn_targets
                ]
                (origin_probe_endpoint, origin_probe_result), *cdn_results = await asyncio.gather(
                    _probe_origin_paths(shared_probe_sess, origin_domain, sub_prefix, extra_dict),
                    *cdn_tasks,
                )
                (
                    cdn_probe_domain,
                    cdn_probe_endpoint,
                    cdn_probe_result,
                ) = _evaluate_cdn_probe_results(
                    cdn_targets,
                    cdn_results,
                    cdn_domain,
                    sub_prefix,
                )
            elif origin_domain:
                origin_probe_endpoint, origin_probe_result = await _probe_origin_paths(
                    shared_probe_sess, origin_domain, sub_prefix, extra_dict
                )
            else:
                target_domain = (
                    cdn_targets[0][1]
                    if cdn_targets
                    else (cdn_domain or None)
                )
                if target_domain:
                    origin_probe_endpoint, origin_probe_result = await _probe_origin_paths(
                        shared_probe_sess, target_domain, sub_prefix, extra_dict
                    )
    except Exception as outer_probe_exc:
        logger.warning(
            "Unexpected error preparing ingress probe for server %s: %s",
            server.id, outer_probe_exc,
        )

    return (
        origin_domain,
        cdn_domain,
        origin_probe_endpoint,
        origin_probe_result,
        cdn_probe_domain,
        cdn_probe_endpoint,
        cdn_probe_result,
    )


async def _evaluate_ingress_and_cdn_alerts(
    bot: Bot,
    server: Server,
    st: ServerMonitorState,
    now_m: float,
    sub_prefix: str,
    origin_domain: str | None,
    cdn_domain: str | None,
    origin_probe_endpoint: str | None,
    origin_probe_result: tuple[bool, str],
    cdn_probe_domain: str | None,
    cdn_probe_endpoint: str | None,
    cdn_probe_result: tuple[bool, str] | None,
) -> None:
    """Persist ingress/CDN probe counters under advisory lock and send threshold alerts."""
    ingress_alerts_to_send: list[tuple[str, str, bool, float | None]] = []
    lock_key = 8_000_000_000 + int(server.id)

    async with session_scope() as session:
        bind = getattr(session, "bind", None)
        if not bind and hasattr(session, "sync_session"):
            bind = getattr(session.sync_session, "bind", None)
        if bind and getattr(bind, "dialect", None) and getattr(bind.dialect, "name", None) == "postgresql":
            got_lock = bool(await session.scalar(select(func.pg_try_advisory_xact_lock(lock_key))))
            if not got_lock:
                logger.debug(
                    "Ingress/relay alert evaluation for server %d locked by peer worker. Skipping alert dispatch.",
                    server.id,
                )
        else:
            got_lock = True

        if got_lock:
            fresh_server = await get_server_by_id(session, server.id, for_update=True)
            if fresh_server is None:
                logger.debug(
                    "Server %d was deleted during ingress probe; skipping ingress state/alerts.",
                    server.id,
                )
            else:
                db_extra = dict(fresh_server.extra_data or {})
                db_ingress_problem = _sync_probe_problem_state(st, db_extra, "ingress", now_m)
                db_cdn_problem = _sync_probe_problem_state(st, db_extra, "cdn", now_m)
                has_ingress_problem = db_ingress_problem or st.ingress_problem
                has_cdn_problem = db_cdn_problem or st.cdn_problem
                extra_changed = False

                origin_ok, origin_detail = origin_probe_result
                active_origin_domain = origin_domain or cdn_domain or server.name
                effective_origin_endpoint = origin_probe_endpoint or f"{sub_prefix}/ping"

                # 1. Evaluate Origin Ingress
                if not origin_ok:
                    st.consecutive_ingress_fails += 1
                    st.consecutive_ingress_successes = 0
                    if (
                        db_extra.get("consecutive_ingress_fails") != st.consecutive_ingress_fails
                        or db_extra.get("consecutive_ingress_successes") != 0
                    ):
                        db_extra["consecutive_ingress_fails"] = st.consecutive_ingress_fails
                        db_extra["consecutive_ingress_successes"] = 0
                        extra_changed = True

                    if not has_ingress_problem and st.consecutive_ingress_fails >= REQUIRED_INGRESS_FAILS:
                        st.ingress_problem = True
                        st.ingress_problem_started_at = now_m
                        db_extra["ingress_problem"] = True
                        db_extra["ingress_problem_started_at"] = time.time()
                        extra_changed = True
                        ingress_alerts_to_send.append((
                            "ingress",
                            ALERT_INGRESS_PROBLEM.format(
                                server_name=safe(server.name),
                                server_id=server.id,
                                domain=safe(active_origin_domain),
                                status_or_err=safe(origin_detail),
                                endpoint=safe(effective_origin_endpoint),
                            ),
                            True,
                            now_m,
                        ))
                    elif has_ingress_problem:
                        if st.last_ingress_reminder_at is None:
                            st.last_ingress_reminder_at = now_m
                        elif (now_m - st.last_ingress_reminder_at) >= OUTAGE_REMINDER_INTERVAL_SECONDS:
                            outage_dur = (
                                (now_m - st.ingress_problem_started_at)
                                if st.ingress_problem_started_at
                                else OUTAGE_REMINDER_INTERVAL_SECONDS
                            )
                            ingress_alerts_to_send.append((
                                "ingress",
                                ALERT_INGRESS_PROBLEM_REMINDER.format(
                                    server_name=safe(server.name),
                                    server_id=server.id,
                                    domain=safe(active_origin_domain),
                                    endpoint=safe(effective_origin_endpoint),
                                    hours_text=_format_outage_duration(outage_dur),
                                ),
                                True,
                                now_m,
                            ))
                else:
                    st.consecutive_ingress_successes += 1
                    st.consecutive_ingress_fails = 0
                    if (
                        db_extra.get("consecutive_ingress_successes") != st.consecutive_ingress_successes
                        or db_extra.get("consecutive_ingress_fails") != 0
                    ):
                        db_extra["consecutive_ingress_successes"] = st.consecutive_ingress_successes
                        db_extra["consecutive_ingress_fails"] = 0
                        extra_changed = True

                    if st.consecutive_ingress_successes >= REQUIRED_INGRESS_SUCCESSES:
                        st.ingress_problem = False
                        st.ingress_problem_started_at = None
                        st.last_ingress_reminder_at = None
                        if "ingress_problem" in db_extra or "ingress_problem_started_at" in db_extra:
                            db_extra.pop("ingress_problem", None)
                            db_extra.pop("ingress_problem_started_at", None)
                            extra_changed = True
                        if has_ingress_problem:
                            ingress_alerts_to_send.append((
                                "ingress",
                                ALERT_INGRESS_RESTORED.format(
                                    server_name=safe(server.name),
                                    server_id=server.id,
                                    domain=safe(active_origin_domain),
                                    endpoint=safe(effective_origin_endpoint),
                                ),
                                False,
                                None,
                            ))

                # 2. Evaluate CDN Delivery (only in dual probe mode when origin is healthy)
                effective_cdn_domain = cdn_probe_domain or cdn_domain
                effective_cdn_endpoint = cdn_probe_endpoint or f"{sub_prefix}/ping"
                if cdn_probe_result is not None and effective_cdn_domain and origin_ok:
                    cdn_ok, cdn_detail = cdn_probe_result
                    if cdn_ok:
                        st.consecutive_cdn_successes += 1
                        st.consecutive_cdn_fails = 0
                        if (
                            db_extra.get("consecutive_cdn_successes") != st.consecutive_cdn_successes
                            or db_extra.get("consecutive_cdn_fails") != 0
                        ):
                            db_extra["consecutive_cdn_successes"] = st.consecutive_cdn_successes
                            db_extra["consecutive_cdn_fails"] = 0
                            extra_changed = True

                        if st.consecutive_cdn_successes >= REQUIRED_INGRESS_SUCCESSES:
                            st.cdn_problem = False
                            st.cdn_problem_started_at = None
                            st.last_cdn_reminder_at = None
                            if "cdn_problem" in db_extra or "cdn_problem_started_at" in db_extra:
                                db_extra.pop("cdn_problem", None)
                                db_extra.pop("cdn_problem_started_at", None)
                                extra_changed = True
                            if has_cdn_problem:
                                ingress_alerts_to_send.append((
                                    "cdn",
                                    ALERT_CDN_INGRESS_RESTORED.format(
                                        server_name=safe(server.name),
                                        server_id=server.id,
                                        domain=safe(effective_cdn_domain),
                                        endpoint=safe(effective_cdn_endpoint),
                                    ),
                                    False,
                                    None,
                                ))
                    else:
                        st.consecutive_cdn_fails += 1
                        st.consecutive_cdn_successes = 0
                        if (
                            db_extra.get("consecutive_cdn_fails") != st.consecutive_cdn_fails
                            or db_extra.get("consecutive_cdn_successes") != 0
                        ):
                            db_extra["consecutive_cdn_fails"] = st.consecutive_cdn_fails
                            db_extra["consecutive_cdn_successes"] = 0
                            extra_changed = True

                        if st.consecutive_cdn_fails < REQUIRED_CDN_FAILS:
                            logger.info(
                                "Xray origin node %s Origin (%s) is healthy (200), but CDN (%s %s) returned %s (%d/%d fails). Suppressing transient alert.",
                                server.id, active_origin_domain, effective_cdn_domain, effective_cdn_endpoint, cdn_detail, st.consecutive_cdn_fails, REQUIRED_CDN_FAILS,
                            )
                        elif not has_cdn_problem:
                            st.cdn_problem = True
                            st.cdn_problem_started_at = now_m
                            db_extra["cdn_problem"] = True
                            db_extra["cdn_problem_started_at"] = time.time()
                            extra_changed = True
                            logger.warning(
                                "Xray origin node %s CDN (%s %s) persistent failure (%d fails): %s (Origin %s is 200 OK). Sending CDN alert.",
                                server.id, effective_cdn_domain, effective_cdn_endpoint, st.consecutive_cdn_fails, cdn_detail, active_origin_domain,
                            )
                            ingress_alerts_to_send.append((
                                "cdn",
                                ALERT_CDN_INGRESS_PROBLEM.format(
                                    server_name=safe(server.name),
                                    server_id=server.id,
                                    domain=safe(effective_cdn_domain),
                                    origin_domain=safe(active_origin_domain),
                                    status_or_err=safe(cdn_detail),
                                    endpoint=safe(effective_cdn_endpoint),
                                ),
                                True,
                                now_m,
                            ))
                        elif has_cdn_problem:
                            if st.last_cdn_reminder_at is None:
                                st.last_cdn_reminder_at = now_m
                            elif (now_m - st.last_cdn_reminder_at) >= OUTAGE_REMINDER_INTERVAL_SECONDS:
                                outage_dur = (
                                    (now_m - st.cdn_problem_started_at)
                                    if st.cdn_problem_started_at
                                    else OUTAGE_REMINDER_INTERVAL_SECONDS
                                )
                                ingress_alerts_to_send.append((
                                    "cdn",
                                    ALERT_CDN_INGRESS_PROBLEM_REMINDER.format(
                                        server_name=safe(server.name),
                                        server_id=server.id,
                                        domain=safe(effective_cdn_domain),
                                        endpoint=safe(effective_cdn_endpoint),
                                        hours_text=_format_outage_duration(outage_dur),
                                    ),
                                    True,
                                    now_m,
                                ))

                if extra_changed and fresh_server:
                    merged_extra = dict(fresh_server.extra_data or {})
                    merged_extra.update(db_extra)
                    for _health_key in (
                        "ingress_problem",
                        "ingress_problem_started_at",
                        "cdn_problem",
                        "cdn_problem_started_at",
                    ):
                        if _health_key not in db_extra:
                            merged_extra.pop(_health_key, None)
                    await update_server(session, fresh_server, extra_data=merged_extra)
                    server.extra_data = merged_extra

    # Decoupled alert dispatch outside DB transaction and advisory lock (notifications only)
    for alert_kind, alert_text, is_problem, reminder_ts in ingress_alerts_to_send:
        try:
            sent_ok = await _send_admin_alert_msg(
                bot,
                alert_text,
                reply_markup=get_admin_node_keyboard(server.id),
            )
            if sent_ok and is_problem and reminder_ts is not None:
                if alert_kind == "ingress":
                    st.last_ingress_reminder_at = reminder_ts
                elif alert_kind == "cdn":
                    st.last_cdn_reminder_at = reminder_ts
            elif not sent_ok:
                logger.warning(
                    "Failed to deliver %s alert for server %d (send returned False)",
                    alert_kind,
                    server.id,
                )
        except Exception as e:
            logger.error("Failed to deliver %s alert for server %d: %s", alert_kind, server.id, e)


async def _evaluate_disk_and_hosting_limits(
    bot: Bot,
    server: Server,
    st: ServerMonitorState,
    now_m: float,
    xray_data: Any,
    is_xray_node: bool,
    alerts_to_send: list[dict],
) -> tuple[bool, bool]:
    """Check disk pressure and hosting monthly traffic quota, auto-disabling when critical."""
    hosting_auto_disabled = False
    topology_dirty = False

    # Проверка диска (с 1-часовым кулдауном) для Xray узлов
    disk_percent = None
    if is_xray_node and xray_data and isinstance(xray_data, dict):
        try:
            sys_load = xray_data.get("system_load")
            if isinstance(sys_load, dict) and sys_load.get("disk_percent") is not None:
                disk_percent = float(sys_load["disk_percent"])
            else:
                disk_usage = xray_data.get("disk_usage", {})
                if isinstance(disk_usage, dict):
                    raw_dp = disk_usage.get("used_percent")
                    if raw_dp is not None and isinstance(raw_dp, (int, float)):
                        disk_percent = float(raw_dp)
        except Exception as exc:
            logger.warning("Error reading disk usage for Xray server %s: %s", server.id, exc)

    if disk_percent is not None:
        if disk_percent > 85.0:
            if st.disk_alert_last_sent is None or (now_m - st.disk_alert_last_sent) >= DISK_ALERT_COOLDOWN_SECONDS:
                alerts_to_send.append({
                    "text": ALERT_SERVER_DISK_CRITICAL.format(
                        server_name=safe(server.name),
                        server_id=server.id,
                        disk_percent=disk_percent,
                    ),
                })
                st.disk_alert_last_sent = now_m
        elif disk_percent <= 80.0:
            st.disk_alert_last_sent = None

    # Проверка лимита хостинга (hosting_limit_gb)
    extra = dict(server.extra_data or {})
    usage = get_server_hosting_usage(extra)
    if usage.limit_gb is not None:
        current_cycle = usage.current_cycle
        pct = usage.pct

        alert_cycle = extra.get("hosting_alert_cycle")
        alert_level = int(extra.get("hosting_alert_level", 0) or 0)
        if alert_cycle != current_cycle:
            alert_cycle = current_cycle
            alert_level = 0

        hosting_alert_to_send = None
        new_alert_level = alert_level
        should_disable = False

        if pct >= 90.0 and alert_level < 90:
            should_disable = True
            new_alert_level = 90
            hosting_alert_to_send = {
                "text": _format_hosting_traffic_alert(
                    ALERT_SERVER_HOSTING_TRAFFIC_CRITICAL, server.name, usage
                ),
            }
        elif pct >= 80.0 and alert_level < 80:
            new_alert_level = 80
            hosting_alert_to_send = {
                "text": _format_hosting_traffic_alert(
                    ALERT_SERVER_HOSTING_TRAFFIC_WARN, server.name, usage
                ),
            }
        elif pct < 80.0 and alert_level > 0:
            new_alert_level = 0

        # Decoupled immediate alert delivery: critical alerts must not be dropped when server is auto-disabled
        if hosting_alert_to_send:
            sent_ok = False
            try:
                sent_ok = await _send_admin_alert_msg(
                    bot,
                    hosting_alert_to_send["text"],
                    reply_markup=get_admin_node_keyboard(server.id),
                )
            except Exception as e:
                logger.error("Failed to deliver hosting traffic alert for server %d: %s", server.id, e)

            if not sent_ok:
                # Delivery failed; retain current alert_level so next tick retries
                new_alert_level = alert_level

        if new_alert_level != alert_level or should_disable or alert_cycle != extra.get("hosting_alert_cycle"):
            extra["hosting_alert_level"] = new_alert_level
            extra["hosting_alert_cycle"] = current_cycle
            server.extra_data = extra
            if should_disable:
                server.is_active = False
                server.disabled_reason = "HOSTING_TRAFFIC_LIMIT"
                st.health_state = ServerHealthState.MANUAL_DISABLED
                st.consecutive_fails = 0
                st.consecutive_successes = 0
                st.problem_started_at = None
                st.next_check_at = None
                st.last_alert_sent_state = None

            async with session_scope() as session:
                fresh = await get_server_by_id(session, server.id, for_update=True)
                if fresh:
                    fresh_extra = dict(fresh.extra_data or {})
                    fresh_extra["hosting_alert_level"] = new_alert_level
                    fresh_extra["hosting_alert_cycle"] = current_cycle
                    if should_disable:
                        fresh.is_active = False
                        await update_server(
                            session,
                            fresh,
                            is_active=False,
                            disabled_reason="HOSTING_TRAFFIC_LIMIT",
                            disabled_at=now_utc(),
                            health_state=ServerHealthState.MANUAL_DISABLED,
                            consecutive_fails=0,
                            consecutive_successes=0,
                            problem_started_at=None,
                            next_check_at=None,
                            last_alert_sent_state=None,
                            extra_data=fresh_extra,
                        )
                        hosting_auto_disabled = True
                        topology_dirty = True
                    else:
                        await update_server(session, fresh, extra_data=fresh_extra)

    return hosting_auto_disabled, topology_dirty


def _advance_server_health_state(
    server: Server,
    st: ServerMonitorState,
    now_m: float,
    is_healthy: bool,
    alerts_to_send: list[dict],
) -> None:
    """Transition in-memory monitor health state machine and queue core transition/reminder alerts."""
    if is_healthy:
        if st.health_state == ServerHealthState.WAITING_CONFIRMATION:
            st.health_state = ServerHealthState.ONLINE
            st.consecutive_fails = 0
            st.consecutive_successes = 0
            st.next_check_at = None
            st.problem_started_at = None
        elif st.health_state == ServerHealthState.ONLINE:
            st.consecutive_fails = 0
            st.consecutive_successes += 1
            st.next_check_at = None
            st.problem_started_at = None

            if st.last_alert_sent_state == ServerHealthState.PROBLEM:
                alerts_to_send.append({
                    "text": ALERT_SERVER_RESTORED.format(
                        server_name=safe(server.name),
                        server_id=server.id,
                    ),
                    "target_alert_state": ServerHealthState.ONLINE,
                })
        elif st.health_state == ServerHealthState.PROBLEM:
            st.consecutive_fails = 0
            st.consecutive_successes += 1

            if st.consecutive_successes >= REQUIRED_STABLE_SUCCESSES:
                st.health_state = ServerHealthState.ONLINE
                st.problem_started_at = None
                st.next_check_at = None
                st.last_core_reminder_at = None

                alerts_to_send.append({
                    "text": ALERT_SERVER_RESTORED.format(
                        server_name=safe(server.name),
                        server_id=server.id,
                    ),
                    "target_alert_state": ServerHealthState.ONLINE,
                })
    else:
        st.consecutive_successes = 0

        if st.health_state == ServerHealthState.ONLINE:
            st.health_state = ServerHealthState.WAITING_CONFIRMATION
            st.consecutive_fails = 1
            st.next_check_at = now_m + CONFIRMATION_DELAY_SECONDS
        elif st.health_state == ServerHealthState.WAITING_CONFIRMATION:
            st.health_state = ServerHealthState.PROBLEM
            st.consecutive_fails = 2
            st.problem_started_at = now_m
            st.next_check_at = None

            alerts_to_send.append({
                "text": ALERT_SERVER_PROBLEM.format(
                    server_name=safe(server.name),
                    server_id=server.id,
                ),
                "target_alert_state": ServerHealthState.PROBLEM,
            })
        elif st.health_state == ServerHealthState.PROBLEM:
            st.consecutive_fails += 1
            st.next_check_at = None

    # Повторная попытка отправки не доставленных алертов или напоминаний о сбое
    if not alerts_to_send and st.health_state == ServerHealthState.PROBLEM:
        if st.last_alert_sent_state != ServerHealthState.PROBLEM:
            alerts_to_send.append({
                "text": ALERT_SERVER_PROBLEM.format(
                    server_name=safe(server.name),
                    server_id=server.id,
                ),
                "target_alert_state": ServerHealthState.PROBLEM,
            })
        else:
            last_rem = st.last_core_reminder_at
            if last_rem is None:
                st.last_core_reminder_at = now_m
            elif (now_m - last_rem) >= OUTAGE_REMINDER_INTERVAL_SECONDS:
                outage_dur = (now_m - st.problem_started_at) if st.problem_started_at else (now_m - last_rem)
                alerts_to_send.append({
                    "text": ALERT_SERVER_OUTAGE_REMINDER.format(
                        server_name=safe(server.name),
                        server_id=server.id,
                        hours_text=_format_outage_duration(outage_dur),
                    ),
                    "is_reminder": True,
                    "reminder_ts": now_m,
                })


_ROLE_OVERWRITE_ALERT_COOLDOWN_SECONDS = 6 * 3600.0
_role_overwrite_alert_cache: TTLCache[tuple[int, str], bool] = TTLCache(
    maxsize=512, ttl=_ROLE_OVERWRITE_ALERT_COOLDOWN_SECONDS
)
_capabilities_overwrite_alert_cache: TTLCache[tuple[int, tuple[str, ...]], bool] = TTLCache(
    maxsize=512, ttl=_ROLE_OVERWRITE_ALERT_COOLDOWN_SECONDS
)


def _normalize_capabilities(caps: Any) -> list[str]:
    if not isinstance(caps, (list, tuple, set)):
        return []
    return sorted({str(c).strip().lower() for c in caps if isinstance(c, str) and c.strip()})


def _has_assigned_v2_role(role: str | None) -> bool:
    return role in V2_NODE_ROLES


async def _persist_server_health_and_epoch(
    ctx: _MonitorCycleContext,
    server: Server,
    st: ServerMonitorState,
    expected_health_state: ServerHealthState,
    expected_consecutive_fails: int,
    expected_consecutive_successes: int,
    is_healthy: bool,
    is_xray_node: bool,
    xray_epoch: Any,
    xray_data: Any,
    hosting_auto_disabled: bool,
) -> bool:
    """Persist CAS Xray epoch metadata and atomic health snapshot; update cycle topology flags."""
    now_m = ctx.now_m
    update_kwargs: dict[str, Any] = {
        "health_state": st.health_state,
        "consecutive_fails": st.consecutive_fails,
        "consecutive_successes": st.consecutive_successes,
        "last_alert_sent_state": st.last_alert_sent_state,
    }

    current_col_role = str(server.role or "").strip().lower()
    has_assigned_role = _has_assigned_v2_role(current_col_role)
    norm_existing_caps = _normalize_capabilities(server.capabilities)
    reported_role: str | None = None
    role_mismatch_blocked = False
    has_role_or_caps_payload = bool(
        is_healthy
        and is_xray_node
        and isinstance(xray_data, dict)
        and (
            xray_data.get("role")
            or has_caps_telemetry(xray_data)
        )
    )
    if has_role_or_caps_payload:
        reported_role = extract_reported_v2_role(xray_data)
        role_mismatch_blocked = bool(
            reported_role
            and reported_role != current_col_role
            and has_assigned_role
        )

    if is_xray_node and isinstance(xray_data, dict) and xray_data:
        extra_update = _build_v2_extra_patch(server.extra_data, None, xray_data)
        if role_mismatch_blocked or not is_healthy:
            extra_update.pop("role", None)
        if extra_update:
            update_kwargs["extra_data"] = extra_update

    if is_healthy:
        update_kwargs["last_successful_check"] = now_utc()
        if has_role_or_caps_payload:
            if reported_role and reported_role != current_col_role and not role_mismatch_blocked:
                update_kwargs["role"] = reported_role
            if not role_mismatch_blocked:
                effective_role_for_caps = (
                    update_kwargs.get("role")
                    or (current_col_role if has_assigned_role else None)
                    or get_server_role(server)
                )
                caps_telemetry_present = has_caps_telemetry(xray_data)
                can_update_caps = (
                    (not has_assigned_role or reported_role == current_col_role)
                    and reported_role in V2_NODE_ROLES
                )
                derived_caps = derive_v2_capabilities(
                    None,
                    xray_data,
                    role=effective_role_for_caps,
                )
                norm_derived_caps = _normalize_capabilities(derived_caps)
                if (
                    norm_derived_caps
                    and norm_derived_caps != norm_existing_caps
                    and (
                        caps_telemetry_present
                        or not norm_existing_caps
                        or effective_role_for_caps != "ru_hub"
                    )
                ):
                    if not can_update_caps:
                        logger.warning(
                            "Node monitor blocked capabilities overwrite for server %d (%s): reported role missing/unknown for assigned role %s (reported caps %s vs assigned %s)",
                            server.id,
                            server.name,
                            current_col_role or "none",
                            norm_derived_caps,
                            norm_existing_caps,
                        )
                    elif has_assigned_role and norm_existing_caps:
                        logger.warning(
                            "Node monitor blocked capabilities overwrite for server %d (%s): reported %s vs assigned %s",
                            server.id,
                            server.name,
                            norm_derived_caps,
                            norm_existing_caps,
                        )
                        cap_alert_key = (server.id, tuple(norm_derived_caps))
                        if cap_alert_key not in _capabilities_overwrite_alert_cache:
                            cap_alert_text = (
                                f"Node {safe(server.name)} (ID {server.id}) reported capabilities "
                                f"{safe(', '.join(norm_derived_caps))} instead of assigned "
                                f"{safe(', '.join(norm_existing_caps))}; auto-overwrite was blocked."
                            )
                            try:
                                sent_ok = await _send_admin_alert_msg(
                                    ctx.bot,
                                    cap_alert_text,
                                    reply_markup=get_admin_node_keyboard(server.id),
                                )
                                if sent_ok:
                                    _capabilities_overwrite_alert_cache[cap_alert_key] = True
                            except Exception as alert_exc:
                                logger.error("Failed to deliver capabilities overwrite alert: %s", alert_exc)
                    else:
                        update_kwargs["capabilities"] = derived_caps
            if role_mismatch_blocked:
                logger.warning(
                    "Node monitor blocked role/capabilities overwrite for server %d (%s): reported %s vs assigned %s",
                    server.id,
                    server.name,
                    reported_role,
                    current_col_role,
                )
                alert_key = (server.id, reported_role)
                if alert_key not in _role_overwrite_alert_cache:
                    alert_text = (
                        f"Node {safe(server.name)} (ID {server.id}) reported role {safe(reported_role)} "
                        f"instead of assigned {safe(current_col_role)}; auto-overwrite was blocked."
                    )
                    try:
                        sent_ok = await _send_admin_alert_msg(
                            ctx.bot,
                            alert_text,
                            reply_markup=get_admin_node_keyboard(server.id),
                        )
                        if sent_ok:
                            _role_overwrite_alert_cache[alert_key] = True
                    except Exception as alert_exc:
                        logger.error("Failed to deliver role overwrite alert: %s", alert_exc)

        if st.health_state == ServerHealthState.ONLINE:
            update_kwargs["problem_started_at"] = None
            update_kwargs["next_check_at"] = None

    if st.health_state == ServerHealthState.WAITING_CONFIRMATION and st.next_check_at:
        rem = st.next_check_at - now_m
        next_dt = datetime.fromtimestamp(time.time() + max(0.0, rem), tz=timezone.utc)
        update_kwargs["next_check_at"] = next_dt

    if st.health_state == ServerHealthState.PROBLEM and st.consecutive_fails == 2:
        update_kwargs["problem_started_at"] = now_utc()
        update_kwargs["next_check_at"] = None

    applied = False
    trigger_vless_sync_id: int | None = None
    trigger_wi_sync_id: int | None = None
    async with session_scope() as session:
        eu_bridge_cfg_changed = False
        epoch_cas_srv: Server | None = None
        epoch_prev: str | None = None
        # Monotonic CAS update for Xray generation
        if is_healthy and is_xray_node and xray_epoch:
            prev_epoch = server.xray_instance_epoch
            boot_id = xray_data.get("boot_id") if xray_data else None
            starttime = xray_data.get("starttime") if xray_data else None
            cas_ok, updated_srv = await update_server_xray_epoch_cas(
                session,
                server.id,
                expected_boot_id=server.xray_instance_boot_id,
                expected_starttime=server.xray_instance_starttime,
                new_epoch=xray_epoch,
                new_boot_id=boot_id,
                new_starttime=starttime,
            )
            if cas_ok and updated_srv:
                epoch_cas_srv = updated_srv
                epoch_prev = prev_epoch
                server.xray_instance_epoch = updated_srv.xray_instance_epoch
                server.xray_instance_boot_id = updated_srv.xray_instance_boot_id
                server.xray_instance_starttime = updated_srv.xray_instance_starttime

                # Синхронизация динамических метаданных и health-полей при изменениях на ноде
                if xray_data and isinstance(xray_data, dict):
                    extra_patch = _build_v2_extra_patch(
                        updated_srv.extra_data, None, xray_data
                    )
                    if role_mismatch_blocked or not is_healthy:
                        extra_patch.pop("role", None)
                    extra = apply_v2_extra_patch(updated_srv.extra_data, extra_patch)
                    extra_changed = bool(extra_patch)
                    cdn_domains = xray_data.get("cdn_domains")
                    if isinstance(cdn_domains, dict) and not cdn_domains.get("cdn_turboflare") and "turboflare_domain" in extra:
                        extra.pop("turboflare_domain", None)
                        extra_changed = True
                    if extra_changed:
                        prev_extra = updated_srv.extra_data
                        updated_srv.extra_data = extra
                        flag_modified(updated_srv, "extra_data")
                        server.extra_data = extra
                        await session.flush()
                        if (
                            any(k in extra_patch for k in _EU_BRIDGE_CONFIG_KEYS)
                            and get_server_role(updated_srv) == "eu_hub"
                            and _has_effective_eu_bridge_cfg_change(prev_extra, extra)
                        ):
                            ctx.topology_dirty = True
                            eu_bridge_cfg_changed = True
                        elif (
                            ("modules" in extra_patch or "module_errors" in extra_patch)
                            and get_server_role(updated_srv) == "ru_hub"
                            and _has_ru_reverse_support_change(prev_extra, extra)
                        ):
                            ctx.topology_dirty = True
                    update_kwargs.pop("extra_data", None)

        db_server: Server | None = None
        if not hosting_auto_disabled:
            db_server, applied = await update_server_health_snapshot(
                session,
                server.id,
                expected_health_state=expected_health_state,
                expected_consecutive_fails=expected_consecutive_fails,
                expected_consecutive_successes=expected_consecutive_successes,
                new_health_state=st.health_state,
                **update_kwargs,
            )
            if applied and db_server is not None:
                server.health_state = db_server.health_state
                server.is_active = db_server.is_active
                if str(db_server.role or "").strip().lower() != current_col_role:
                    logger.warning(
                        "Node monitor synced DB role for server %d (%s): %s -> %s",
                        server.id,
                        server.name,
                        current_col_role or "none",
                        db_server.role,
                    )
                    server.role = db_server.role
                    ctx.topology_dirty = True
                raw_extra_patch = update_kwargs.get("extra_data")
                if (
                    isinstance(raw_extra_patch, dict)
                    and any(k in raw_extra_patch for k in _EU_BRIDGE_CONFIG_KEYS)
                    and get_server_role(db_server) == "eu_hub"
                ):
                    merged_fallback_extra = apply_v2_extra_patch(server.extra_data, raw_extra_patch)
                    if _has_effective_eu_bridge_cfg_change(server.extra_data, merged_fallback_extra):
                        ctx.topology_dirty = True
                        eu_bridge_cfg_changed = True
                elif (
                    isinstance(raw_extra_patch, dict)
                    and ("modules" in raw_extra_patch or "module_errors" in raw_extra_patch)
                    and get_server_role(db_server) == "ru_hub"
                ):
                    merged_fallback_extra = apply_v2_extra_patch(server.extra_data, raw_extra_patch)
                    if _has_ru_reverse_support_change(server.extra_data, merged_fallback_extra):
                        ctx.topology_dirty = True
            if applied and expected_health_state != st.health_state:
                if (
                    expected_health_state == ServerHealthState.MANUAL_DISABLED
                    or st.health_state == ServerHealthState.MANUAL_DISABLED
                    or st.health_state == ServerHealthState.ONLINE
                ):
                    # Configured active nodes remain in links.json during transient health
                    # flaps; sync on manual enable/disable or when a node returns to ONLINE
                    # (from PROBLEM/WAITING_CONFIRMATION) so missed links/UFW updates are
                    # delivered (only_changed=True skips unchanged nodes without restarts).
                    ctx.topology_dirty = True
            if db_server and not applied:
                st.sync_from_db_server(db_server)

        if epoch_cas_srv is not None and not hosting_auto_disabled:
            sync_srv = db_server if (applied and db_server is not None) else epoch_cas_srv
            if is_vless_sync_target_server(sync_srv):
                cur_synced = (dict(sync_srv.extra_data or {})).get("vless_synced_epoch")
                if epoch_prev != sync_srv.xray_instance_epoch or cur_synced != sync_srv.xray_instance_epoch:
                    trigger_vless_sync_id = sync_srv.id

            from database.repositories.servers_repo import is_wi_sync_target_server
            if is_wi_sync_target_server(sync_srv):
                cur_wi_synced = (dict(sync_srv.extra_data or {})).get("wi_synced_epoch")
                if epoch_prev != sync_srv.xray_instance_epoch or cur_wi_synced != sync_srv.xray_instance_epoch:
                    trigger_wi_sync_id = sync_srv.id

        if eu_bridge_cfg_changed:
            ctx.eu_bridge_cfg_changed_ids.add(server.id)
            await clear_eu_bridge_block_state_on_ru_hubs(session, server.id, servers_cache=ctx.servers)

    # Dispatch background re-provisioning strictly after DB commit so workers read updated role/capabilities/epoch.
    if trigger_vless_sync_id is not None:
        from services.vless_subscription_service import VlessSubscriptionService
        VlessSubscriptionService.sync_all_active_to_server_background(trigger_vless_sync_id)
    if trigger_wi_sync_id is not None:
        from services.white_internet_service import WhiteInternetService
        WhiteInternetService.sync_all_active_to_server_background(trigger_wi_sync_id)

    return applied


async def _dispatch_server_core_alerts(
    bot: Bot,
    server: Server,
    st: ServerMonitorState,
    alerts_to_send: list[dict],
) -> None:
    """Deliver core monitor alerts after CAS DB update and persist sent state."""
    for alert_to_send in alerts_to_send:
        target_state = alert_to_send.get("target_alert_state")
        reminder_ts = alert_to_send.get("reminder_ts")
        try:
            sent_ok = await _send_admin_alert_msg(
                bot,
                alert_to_send["text"],
                reply_markup=get_admin_node_keyboard(server.id),
            )
        except Exception as e:
            logger.error("Failed to deliver node monitor alert: %s", e)
            sent_ok = False

        if sent_ok:
            if reminder_ts is not None:
                st.last_core_reminder_at = reminder_ts
            if target_state:
                st.last_alert_sent_state = target_state

                async with session_scope() as session:
                    fresh_server = await get_server_by_id(session, server.id)
                    if fresh_server and fresh_server.health_state != ServerHealthState.MANUAL_DISABLED:
                        await update_server(
                            session,
                            fresh_server,
                            last_alert_sent_state=st.last_alert_sent_state,
                        )
        else:
            logger.warning(
                "Failed to deliver core node monitor alert for server %d; state flag not advanced.",
                server.id,
            )


async def _evaluate_telemetry_and_ssl_alerts(
    ctx: _MonitorCycleContext,
    server: Server,
) -> None:
    """Check last_apply failures and TLS cert expiry telemetry alerts."""
    tel_extra = dict(server.extra_data or {})
    tel_extra_patch: dict[str, Any] = {}
    tel_alerts_to_send: list[tuple[str, str, Any]] = []

    last_apply = tel_extra.get("last_apply")
    apply_failed_active = False
    if isinstance(last_apply, dict):
        apply_status_raw = str(last_apply.get("status") or "").strip().lower()
        apply_failed = (
            last_apply.get("ok") is False
            or apply_status_raw in ("failed", "error", "rollback")
            or bool(
                last_apply.get("rollback_error")
                or last_apply.get("error")
                or last_apply.get("rolled_back")
            )
        )
        if apply_failed:
            apply_failed_active = True
            err_text = str(
                last_apply.get("rollback_error")
                or last_apply.get("error")
                or last_apply.get("status")
                or "rollback"
            ).strip()[:300]
            applied_at_raw = str(
                last_apply.get("applied_at")
                or last_apply.get("timestamp")
                or last_apply.get("ts")
                or last_apply.get("at")
                or ""
            ).strip()
            apply_key = applied_at_raw or f"{apply_status_raw}:{err_text[:60]}"
            if not tel_extra.get("last_apply_retried"):
                ctx.invalidate_pushed_topology_hash(server.id)
                ctx.topology_dirty = True
                tel_extra_patch["last_apply_retried"] = True
            if str(tel_extra.get("last_apply_alert_ts") or "").strip() != apply_key:
                tel_alerts_to_send.append((
                    "last_apply_alert_ts",
                    ALERT_SERVER_LAST_APPLY_FAILED.format(
                        server_name=safe(server.name),
                        server_id=server.id,
                        applied_at=safe(applied_at_raw or "неизвестно"),
                        error_text=safe(err_text),
                    ),
                    apply_key,
                ))
    if not apply_failed_active:
        for _clr_key in ("last_apply_alert_ts", "last_apply_retried"):
            if _clr_key in tel_extra:
                tel_extra_patch[_clr_key] = None

    ssl_cert = tel_extra.get("ssl_cert")
    if isinstance(ssl_cert, dict):
        raw_days = ssl_cert.get("days_left")
        if isinstance(raw_days, (int, float)) and not isinstance(raw_days, bool):
            days_left = int(raw_days)
            now_wall = time.time()
            if days_left <= 7:
                last_ssl_sent = tel_extra.get("ssl_alert_last_sent_at")
                if not isinstance(last_ssl_sent, (int, float)) or (now_wall - float(last_ssl_sent)) >= 86400.0:
                    exp_str = str(ssl_cert.get("expires_at") or "—").strip()
                    tel_alerts_to_send.append((
                        "ssl_alert_last_sent_at",
                        ALERT_SERVER_SSL_CERT_EXPIRING.format(
                            server_name=safe(server.name),
                            server_id=server.id,
                            days_left=days_left,
                            expires_at=safe(exp_str),
                        ),
                        now_wall,
                    ))
            elif days_left > 14 and "ssl_alert_last_sent_at" in tel_extra:
                tel_extra_patch["ssl_alert_last_sent_at"] = None

    for meta_key, alert_text, meta_val in tel_alerts_to_send:
        try:
            sent_ok = await _send_admin_alert_msg(
                ctx.bot,
                alert_text,
                reply_markup=get_admin_node_keyboard(server.id),
            )
            if sent_ok:
                tel_extra_patch[meta_key] = meta_val
        except Exception as exc:
            logger.error(
                "Failed to deliver telemetry alert (%s) for server %d: %s",
                meta_key,
                server.id,
                exc,
            )

    if tel_extra_patch:
        try:
            async with session_scope() as session:
                fresh_tel = await get_server_by_id(session, server.id, for_update=True)
                if fresh_tel is not None:
                    fresh_extra = dict(fresh_tel.extra_data or {})
                    for k, v in tel_extra_patch.items():
                        if v is None:
                            fresh_extra.pop(k, None)
                        else:
                            fresh_extra[k] = v
                    await update_server(session, fresh_tel, extra_data=fresh_extra)
                    server.extra_data = fresh_extra
        except Exception as exc:
            logger.warning("Failed to persist telemetry alert state for server %d: %s", server.id, exc)


async def _check_single_server(ctx: _MonitorCycleContext, server: Server) -> None:
    """Evaluate health, ingress probes, bridge health, limits, and telemetry for one server."""
    st = get_server_monitor_state(server.id, server)
    now_m = ctx.now_m

    if not server.is_active:
        _re_enabled, st, dirty_delta = await _try_reenable_hosting_limit_server(ctx.bot, server, st)
        if dirty_delta:
            ctx.topology_dirty = True
        if not server.is_active:
            st.health_state = ServerHealthState.MANUAL_DISABLED
            return

    if st.health_state == ServerHealthState.MANUAL_DISABLED:
        st.health_state = ServerHealthState.ONLINE
        st.consecutive_fails = 0
        st.consecutive_successes = 0
        st.problem_started_at = None
        st.next_check_at = None
        st.last_alert_sent_state = None

    if (
        st.health_state == ServerHealthState.WAITING_CONFIRMATION
        and st.next_check_at
        and now_m < st.next_check_at
    ):
        return

    expected_health_state = st.health_state
    expected_consecutive_fails = st.consecutive_fails
    expected_consecutive_successes = st.consecutive_successes
    st.last_check_monotonic = now_m

    has_xray = is_vless_capable_server(server) or is_v2_node_server(server)
    if not has_xray:
        logger.warning(
            "Server %s (%s) has unsupported or unassigned protocol '%s', skipping healthcheck",
            server.id, server.name, getattr(server, "protocol", "unknown"),
        )
        return

    is_xray_node = has_xray
    is_healthy, xray_epoch, xray_data = await _probe_xray_health(server)

    raw_sub_prefix = (
        server.extra_data.get("sub_path_prefix")
        if isinstance(getattr(server, "extra_data", None), dict)
        else None
    )
    sub_prefix = (
        raw_sub_prefix if isinstance(raw_sub_prefix, str) and raw_sub_prefix.strip()
        else (os.getenv("WHITE_INTERNET_SUB_PATH_PREFIX") or WHITE_INTERNET_SUB_PATH_PREFIX)
    ).strip().rstrip("/")
    if not sub_prefix.startswith("/"):
        sub_prefix = f"/{sub_prefix}"

    origin_domain = cdn_domain = origin_probe_endpoint = origin_probe_result = None
    cdn_probe_domain = cdn_probe_endpoint = cdn_probe_result = None
    if is_xray_node and is_healthy:
        (
            origin_domain,
            cdn_domain,
            origin_probe_endpoint,
            origin_probe_result,
            cdn_probe_domain,
            cdn_probe_endpoint,
            cdn_probe_result,
        ) = await _probe_server_ingress_and_cdn(ctx.shared_probe_sess, server, sub_prefix)

    alerts_to_send: list[dict] = []
    if origin_probe_result is not None:
        await _evaluate_ingress_and_cdn_alerts(
            ctx.bot,
            server,
            st,
            now_m,
            sub_prefix,
            origin_domain,
            cdn_domain,
            origin_probe_endpoint,
            origin_probe_result,
            cdn_probe_domain,
            cdn_probe_endpoint,
            cdn_probe_result,
        )

    if (
        is_healthy
        and get_server_role(server) == "ru_hub"
        and isinstance(xray_data, dict)
        and isinstance(xray_data.get("bridge_health"), dict)
        and await _evaluate_ru_hub_bridge_health(
            ctx.bot,
            server,
            xray_data["bridge_health"],
            ctx.eu_hubs_by_id,
            ctx.eu_hubs_by_ip,
            ctx.eu_hubs_by_domain,
            ctx.all_enabled_eu_ids,
            skip_eu_ids=ctx.eu_bridge_cfg_changed_ids,
            exit_nodes=[s for s in ctx.servers if get_server_role(s) == "exit_node"],
        )
    ):
        ctx.topology_dirty = True

    hosting_auto_disabled = False
    if is_healthy:
        _advance_server_health_state(server, st, now_m, True, alerts_to_send)
        if st.health_state == ServerHealthState.ONLINE:
            hosting_auto_disabled, limit_dirty = await _evaluate_disk_and_hosting_limits(
                ctx.bot, server, st, now_m, xray_data, is_xray_node, alerts_to_send,
            )
            if limit_dirty:
                ctx.topology_dirty = True
    else:
        _advance_server_health_state(server, st, now_m, False, alerts_to_send)

    applied = await _persist_server_health_and_epoch(
        ctx,
        server,
        st,
        expected_health_state,
        expected_consecutive_fails,
        expected_consecutive_successes,
        is_healthy,
        is_xray_node,
        xray_epoch,
        xray_data,
        hosting_auto_disabled,
    )

    if applied and alerts_to_send:
        await _dispatch_server_core_alerts(ctx.bot, server, st, alerts_to_send)

    if is_healthy and is_xray_node and isinstance(server.extra_data, dict):
        await _evaluate_telemetry_and_ssl_alerts(ctx, server)


async def check_node_resources_and_alerts(bot: Bot):
    async with session_scope() as session:
        servers = await get_all_servers(session)

    if not servers:
        _monitor_states.clear()
        return

    # Auto-prune monitor states for servers no longer present in DB
    active_ids = {s.id for s in servers}
    for sid in list(_monitor_states.keys()):
        if sid not in active_ids:
            _monitor_states.pop(sid, None)

    from services.topology_sync_service import (
        _extract_domain,
        _extract_ipv4,
        invalidate_pushed_topology_hash,
        is_topology_retry_pending,
    )

    now_m = time.monotonic()
    eu_hubs_by_id: dict[int, Server] = {}
    eu_hubs_by_ip: dict[str, Server] = {}
    eu_hubs_by_domain: dict[str, Server] = {}
    all_enabled_eu_ids: set[int] = set()
    for _srv in servers:
        if get_server_role(_srv) == "eu_hub":
            eu_hubs_by_id[_srv.id] = _srv
            _ip = _extract_ipv4(_srv)
            if _ip:
                eu_hubs_by_ip[_ip] = _srv
            _dom = _extract_domain(_srv)
            if _dom:
                eu_hubs_by_domain[_dom] = _srv
            if is_eu_hub_enabled(_srv):
                all_enabled_eu_ids.add(_srv.id)

    probe_timeout = aiohttp.ClientTimeout(
        total=INGRESS_PROBE_TOTAL_TIMEOUT,
        connect=INGRESS_PROBE_CONNECT_TIMEOUT,
    )
    probe_connector = aiohttp.TCPConnector(family=socket.AF_INET)
    shared_probe_sess = aiohttp.ClientSession(timeout=probe_timeout, connector=probe_connector)
    try:
        ctx = _MonitorCycleContext(
            bot=bot,
            now_m=now_m,
            servers=servers,
            eu_hubs_by_id=eu_hubs_by_id,
            eu_hubs_by_ip=eu_hubs_by_ip,
            eu_hubs_by_domain=eu_hubs_by_domain,
            all_enabled_eu_ids=all_enabled_eu_ids,
            eu_bridge_cfg_changed_ids=set(),
            shared_probe_sess=shared_probe_sess,
            invalidate_pushed_topology_hash=invalidate_pushed_topology_hash,
            topology_dirty=is_topology_retry_pending(),
        )

        # Bounded parallel fan-out: evaluate non-ru_hub nodes (including eu_hubs) first so
        # ru_hub bridge health evaluation always sees settled eu_hub states in the same cycle.
        non_ru_servers = [s for s in servers if get_server_role(s) != "ru_hub"]
        ru_servers = [s for s in servers if get_server_role(s) == "ru_hub"]

        async def _run_group(group: list[Server]) -> None:
            for batch_start in range(0, len(group), CHECK_PARALLELISM):
                batch = group[batch_start:batch_start + CHECK_PARALLELISM]
                batch_results = await asyncio.gather(
                    *(_check_single_server(ctx, s) for s in batch),
                    return_exceptions=True,
                )
                for res in batch_results:
                    if isinstance(res, Exception):
                        logger.error("Error in node_monitor batch check: %s", res)

        await _run_group(non_ru_servers)
        if ctx.eu_bridge_cfg_changed_ids:
            await _run_topology_sync_with_retry_tracking("monitor_cycle", only_changed=True)
            ctx.topology_dirty = is_topology_retry_pending()
        await _run_group(ru_servers)
    finally:
        await shared_probe_sess.close()

    if ctx.topology_dirty or is_topology_retry_pending():
        await _run_topology_sync_with_retry_tracking("monitor_cycle", only_changed=True)

    try:
        from services.server_status_service import reconcile_server_incidents

        async with session_scope() as session:
            fresh_servers = await get_all_servers(session)
            await reconcile_server_incidents(
                session,
                fresh_servers,
                monitor_states=_monitor_states,
            )
    except Exception as inc_exc:
        logger.warning("Failed to reconcile server_incidents in monitor cycle: %s", inc_exc)

    try:
        from utils.http_rate_limiter import refresh_dynamic_trusted_proxies

        await refresh_dynamic_trusted_proxies(servers)
    except Exception as proxy_sync_exc:
        logger.debug("Dynamic trusted proxies refresh skipped in monitor cycle: %s", proxy_sync_exc)


async def node_monitor_loop(bot: Bot, shutdown_event: asyncio.Event):
    from services.topology_sync_service import is_topology_retry_pending

    logger.info("Starting node_monitor_loop background worker...")
    await _run_topology_sync_with_retry_tracking("startup")
    if not is_topology_retry_pending():
        logger.info("Initial v2 topology sync to all nodes completed on worker startup.")

    while not shutdown_event.is_set():
        try:
            await check_node_resources_and_alerts(bot)
        except Exception as exc:
            logger.error("Error in node_monitor_loop: %s", exc, exc_info=True)

        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=CHECK_INTERVAL_SECONDS)
            break
        except asyncio.TimeoutError:
            pass
    logger.info("Stopped node_monitor_loop background worker.")
