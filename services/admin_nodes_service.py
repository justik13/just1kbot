"""Admin domain service for v2 just1knode management and cascade link orchestration."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import time
from typing import Any
from urllib.parse import urlparse

import aiohttp
from sqlalchemy import cast, exists, func, literal, or_, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import VLESS_PROTOCOL
from config.enums import AdminAuditAction, ServerHealthState, ServerLifecycleStatus
from database.models import Server, VlessSubscription, WhiteInternetSubscription
from database.repositories.servers_repo import (
    V2_NODE_ROLES,
    create_server,
    delete_server,
    derive_v2_capabilities,
    extract_extra_int_id_set,
    extract_reported_v2_role,
    get_all_servers,
    get_server_by_api_url,
    get_server_by_id,
    get_server_role,
    get_server_xray_api_url,
    has_caps_telemetry,
    is_eu_hub_enabled,
    merge_v2_extra_data,
    prune_ru_hub_bridge_state,
    prune_ru_hub_eu_links,
    prune_ru_hub_exit_links,
    resolve_effective_eu_bridge_config,
    update_server,
)
from database.connection import queue_post_commit_task, session_scope
from services.audit_service import AuditService
from utils.formatters import country_code_to_flag as country_code_to_flag
from services.workers.node_monitor import (
    _build_v2_extra_patch,
    _has_effective_eu_bridge_cfg_change,
    apply_v2_extra_patch,
    clear_eu_bridge_block_state_on_ru_hubs,
    get_server_monitor_state,
    reset_server_monitor_state,
)
from services.xray_node_client import XrayNodeClient
from utils.datetime_helpers import get_hosting_billing_cycle, now_utc
from utils.security import is_safe_url, validate_public_fqdn
from utils.traffic_helpers import (
    HOSTING_TRAFFIC_MODES,
    HOSTING_TRAFFIC_UNITS,
    get_server_hosting_reset_day,
    get_server_hosting_traffic_mode,
    get_server_hosting_unit_bytes,
    get_server_hosting_usage,
)

logger = logging.getLogger(__name__)


class AdminNodeServiceError(ValueError):
    """Structured domain error mapped cleanly to HTTP responses."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _normalize_api_url(raw_url: str) -> str:
    clean = (raw_url or "").strip().rstrip("/")
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AdminNodeServiceError("Invalid api_url format", status_code=400)
    is_ip_literal = False
    try:
        ipaddress.ip_address(parsed.hostname)
        is_ip_literal = True
    except ValueError:
        pass
    if is_ip_literal or not validate_public_fqdn(parsed.hostname):
        raise AdminNodeServiceError(
            "Добавление узла разрешено исключительно по доменному имени (FQDN). Прямые IP-адреса запрещены.",
            status_code=400,
        )
    return clean


def _derive_default_name(api_url: str, status_data: dict | None, role: str | None) -> str:
    if isinstance(status_data, dict):
        domain = str(status_data.get("domain") or "").strip()
        if domain:
            return domain
    host = urlparse(api_url).hostname or "node"
    prefix = role.upper() if role else "NODE"
    return f"{prefix}-{host}"[:120]


async def _fetch_ip_geo_info(ip: str) -> dict[str, str]:
    """Query geoip providers with lang=ru for localized country name, code and flag."""
    try:
        timeout = aiohttp.ClientTimeout(total=3.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 1. Try ipwho.is with lang=ru
            try:
                async with session.get(f"https://ipwho.is/{ip}?lang=ru") as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if isinstance(data, dict) and data.get("success"):
                            country = str(data.get("country") or "").strip()
                            code = str(data.get("country_code") or "").strip().lower()
                            flag = str(data.get("flag", {}).get("emoji") or "").strip()
                            if not flag and code:
                                flag = country_code_to_flag(code)
                            return {"country": country, "code": code, "flag": flag}
            except Exception:
                pass

            # 2. Fallback to ip-api.com with lang=ru
            try:
                async with session.get(f"http://ip-api.com/json/{ip}?lang=ru") as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if isinstance(data, dict) and data.get("status") == "success":
                            country = str(data.get("country") or "").strip()
                            code = str(data.get("countryCode") or "").strip().lower()
                            flag = country_code_to_flag(code) if code else ""
                            return {"country": country, "code": code, "flag": flag}
            except Exception:
                pass
    except Exception as exc:
        logger.debug("GeoIP lookup failed for %s: %s", ip, exc)
    return {}


async def _resolve_hostname_ipv4(hostname: str) -> str:
    """Resolve hostname or domain to an IPv4 string, or empty string on failure."""
    if not hostname:
        return ""
    try:
        ip = ipaddress.ip_address(hostname)
        return hostname if ip.version == 4 else ""
    except ValueError:
        pass
    try:
        loop = asyncio.get_running_loop()
        addr_info = await loop.getaddrinfo(hostname, None, family=socket.AF_INET)
        if addr_info and addr_info[0] and addr_info[0][4]:
            return str(addr_info[0][4][0])
    except Exception as exc:
        logger.debug("Could not resolve hostname %s to IPv4: %s", hostname, exc)
    return ""


async def auto_detect_node_geo(
    api_url: str,
    status_data: dict[str, Any] | None = None,
    role: str | None = None,
    *,
    resolved_ip: str | None = None,
) -> tuple[str, str]:
    """Auto-detect localized country name and flag emoji from node metadata or IP geolocation."""
    detected_flag = ""
    if isinstance(status_data, dict):
        flag_val = str(status_data.get("country_flag") or "").strip()
        if flag_val:
            detected_flag = flag_val[:10]
        else:
            code_val = str(status_data.get("country_code") or "").strip()
            if code_val:
                detected_flag = country_code_to_flag(code_val)

    ip_to_lookup = (resolved_ip or "").strip()
    if not ip_to_lookup:
        hostname = urlparse(api_url).hostname or ""
        if hostname:
            ip_to_lookup = await _resolve_hostname_ipv4(hostname)

    if ip_to_lookup:
        geo = await _fetch_ip_geo_info(ip_to_lookup)
        country = geo.get("country") or ""
        flag = geo.get("flag") or (country_code_to_flag(geo.get("code")) if geo.get("code") else "")
        if country or flag:
            final_flag = detected_flag or flag or (
                "🇷🇺" if role == "ru_hub" else "🌐"
            )
            return country, final_flag

    final_flag = detected_flag or ("🇷🇺" if role == "ru_hub" else "🌐")
    return "", final_flag


def serialize_server_node(server: Server) -> dict[str, Any]:
    """Serialize Server row into admin-safe v2 node payload (never exposes api_key)."""
    extra = server.extra_data if isinstance(server.extra_data, dict) else {}
    caps = list(server.capabilities or []) if isinstance(server.capabilities, (list, tuple, set)) else []
    role = get_server_role(server) or str(extra.get("role") or "unconfigured")

    flag = server.country_flag
    if not flag:
        flag = "🇷🇺" if role == "ru_hub" else "🌐"

    raw_in_std = extra.get("in_standard")
    in_standard = True if raw_in_std is None else bool(raw_in_std)
    in_white_internet = bool(extra.get("in_white_internet", False))
    location_code = str(extra.get("location_code") or "").strip().lower()
    if role == "exit_node" and not location_code:
        location_code = f"exit{server.id}"

    module_errors = extra.get("module_errors") if isinstance(extra.get("module_errors"), dict) else {}
    eff_relay_port, eff_bridge_tr, _eff_bridge_xp, eff_bridge_fp = resolve_effective_eu_bridge_config(extra)
    from services.topology_sync_service import ru_hub_supports_reverse
    return {
        "id": server.id,
        "name": server.name,
        "country_flag": flag,
        "country_code": extra.get("country_code") or "",
        "api_url": server.api_url,
        "has_api_key": bool(server.api_key),
        "role": role,
        "is_active": bool(server.is_active),
        "health_state": server.health_state,
        "lifecycle_status": server.lifecycle_status,
        "disabled_reason": server.disabled_reason,
        "consecutive_fails": int(server.consecutive_fails or 0),
        "consecutive_ingress_fails": int(extra.get("consecutive_ingress_fails", 0) or 0),
        "consecutive_cdn_fails": int(extra.get("consecutive_cdn_fails", 0) or 0),
        "ingress_problem": bool(extra.get("ingress_problem", False)),
        "cdn_problem": bool(extra.get("cdn_problem", False)),
        "bridge_problem": bool(extra.get("bridge_problem", False)),
        "problem_started_at": (
            server.problem_started_at.isoformat() if server.problem_started_at else None
        ),
        "vless_synced_epoch": extra.get("vless_synced_epoch") or None,
        "xray_instance_epoch": server.xray_instance_epoch,
        "system_load": extra.get("system_load") if isinstance(extra.get("system_load"), dict) else None,
        "disk_usage": extra.get("disk_usage") if isinstance(extra.get("disk_usage"), dict) else None,
        "capabilities": caps,
        "in_standard": in_standard,
        "in_white_internet": in_white_internet,
        "location_code": location_code,
        "vless_name": str(extra.get("vless_name") or "").strip(),
        "server_description": str(extra.get("server_description") or "").strip(),
        "std_fp": str(extra.get("fp") or "").strip().lower(),
        "fragment_enabled": bool(extra.get("fragment_enabled", False)),
        "fragment_packets": str(extra.get("fragment_packets") or "").strip().lower(),
        "fragment_length": str(extra.get("fragment_length") or "").strip(),
        "fragment_interval": str(extra.get("fragment_interval") or "").strip(),
        "wi_fp": str(extra.get("wi_fp") or "").strip().lower(),
        "domain": extra.get("domain") or "",
        "cdn_domain": extra.get("cdn_domain") or "",
        "cdn_domains": extra.get("cdn_domains") if isinstance(extra.get("cdn_domains"), dict) else {},
        "sub_path_prefix": extra.get("sub_path_prefix") or "",
        "secret_base_path": extra.get("secret_base_path") or "",
        "bridge_uuid": extra.get("bridge_uuid") or "",
        "relay_port": eff_relay_port,
        "bridge_transport": eff_bridge_tr,
        "bridge_fp": eff_bridge_fp,
        "modules": extra.get("modules") if isinstance(extra.get("modules"), dict) else {},
        "module_errors": module_errors,
        "module_errors_count": len(module_errors),
        "links": extra.get("links") if isinstance(extra.get("links"), dict) else {},
        "xhttp_locations": extra.get("xhttp_locations") if isinstance(extra.get("xhttp_locations"), list) else [],
        "inbounds": extra.get("inbounds") if isinstance(extra.get("inbounds"), list) else [],
        "traffic_limit": (
            {
                "used_bytes": usage.host_bytes,
                "limit_bytes": usage.limit_gb * usage.unit_bytes if usage.limit_gb and usage.limit_gb > 0 else 0,
                "limit_gb": usage.limit_gb or 0,
                "pct": round(usage.pct, 1),
                "exceeded": bool(
                    usage.limit_gb and usage.limit_gb > 0
                    and usage.host_bytes >= usage.limit_gb * usage.unit_bytes
                ),
                "reset_day": usage.reset_day,
                "mode": usage.mode,
                "unit": usage.unit,
                "unit_bytes": usage.unit_bytes,
                "tx_bytes": usage.tx_bytes,
                "rx_bytes": usage.rx_bytes,
            }
            if (usage := get_server_hosting_usage(extra))
            and (
                usage.host_bytes > 0
                or (usage.limit_gb and usage.limit_gb > 0)
                or usage.tx_bytes > 0
                or usage.rx_bytes > 0
            )
            else None
        ),
        "hosting_limit_gb": (usage.limit_gb or 0) if usage else 0,
        "hosting_reset_day": usage.reset_day if usage else get_server_hosting_reset_day(extra),
        "hosting_traffic_mode": usage.mode if usage else "rx_tx",
        "hosting_traffic_unit": usage.unit if usage else "gib",
        "last_apply": extra.get("last_apply") if isinstance(extra.get("last_apply"), dict) else None,
        "ssl_cert": extra.get("ssl_cert") if isinstance(extra.get("ssl_cert"), dict) else None,
        "bridge_health_state": (
            extra.get("bridge_health_state")
            if isinstance(extra.get("bridge_health_state"), dict)
            else {}
        ),
        "blocked_eu_ids": sorted(extract_extra_int_id_set(extra, "blocked_eu_ids")),
        "manual_blocked_eu_ids": sorted(extract_extra_int_id_set(extra, "manual_blocked_eu_ids")),
        "reverse_eu_ids": sorted(extract_extra_int_id_set(extra, "reverse_eu_ids")),
        "supports_reverse": bool(role == "ru_hub" and ru_hub_supports_reverse(server)),
        "last_successful_check": (
            server.last_successful_check.isoformat() if server.last_successful_check else None
        ),
        "created_at": server.created_at.isoformat() if server.created_at else None,
    }


async def _probe_v2_node(
    api_url: str,
    api_key: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool, str | None]:
    if not await is_safe_url(api_url):
        raise AdminNodeServiceError("Unsafe or forbidden node URL", status_code=400)

    async with XrayNodeClient(
        timeout=8.0,
        max_retries=1,
    ) as client:
        # /v1/health already embeds the full /v1/node/status payload; fall back to /v1/node/status only if health fails.
        health_ok, _epoch, health_data = await client.check_health(api_url, api_key)
        if isinstance(health_data, dict):
            return health_data, health_data, bool(health_ok), None
        status_ok, status_data, status_err = await client.get_node_status(api_url, api_key)

    return status_data, None, status_ok, status_err


async def list_nodes(session: AsyncSession) -> list[dict[str, Any]]:
    servers = await get_all_servers(session)
    return [serialize_server_node(s) for s in servers]


_refresh_lock: asyncio.Lock | None = None
_refresh_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_refresh_lock() -> asyncio.Lock:
    global _refresh_lock, _refresh_lock_loop
    loop = asyncio.get_running_loop()
    if _refresh_lock is None or _refresh_lock_loop is not loop:
        _refresh_lock = asyncio.Lock()
        _refresh_lock_loop = loop
    return _refresh_lock


async def _execute_refresh_nodes() -> dict[str, Any]:
    async with session_scope() as session:
        servers = await get_all_servers(session)
        targets: list[tuple[int, str, str | None, str, bool, str]] = []
        for s in servers:
            if not s.is_active:
                continue
            probe_url = get_server_xray_api_url(s)
            if probe_url and s.api_key:
                extra_snap = s.extra_data if isinstance(s.extra_data, dict) else {}
                needs_country_ru = (
                    get_server_role(s) == "exit_node"
                    and not str(extra_snap.get("country_name_ru") or "").strip()
                )
                existing_ip = str(extra_snap.get("ip") or "").strip()
                targets.append(
                    (int(s.id), str(probe_url), s.api_url, str(s.api_key), needs_country_ru, existing_ip)
                )

    if not targets:
        async with session_scope() as session:
            nodes = await list_nodes(session)
        probe_meta: dict[str, Any] = {
            "probed_count": 0,
            "succeeded_count": 0,
            "failed_node_ids": [],
            "probed_at": now_utc().isoformat(),
            "cached": False,
        }
        return {"nodes": nodes, "probe": probe_meta}

    target_snapshots = {
        sid: (probe_url, raw_api_url, key)
        for sid, probe_url, raw_api_url, key, _need_geo, _ip in targets
    }
    sem = asyncio.Semaphore(6)

    async def _probe_one(
        client: XrayNodeClient,
        server_id: int,
        probe_url: str,
        api_key: str,
        needs_country_ru: bool,
        existing_ip: str,
    ) -> tuple[int, bool, dict[str, Any] | None, dict[str, Any] | None, str]:
        async with sem:
            try:
                if not await is_safe_url(probe_url):
                    return server_id, False, None, None, ""
                health_ok, _epoch, health_data = await client.check_health(probe_url, api_key)
                if isinstance(health_data, dict):
                    detected_country_ru = ""
                    if needs_country_ru:
                        detected_country_ru, _ = await auto_detect_node_geo(
                            probe_url, health_data, "exit_node", resolved_ip=existing_ip
                        )
                    return server_id, bool(health_ok), health_data, None, detected_country_ru
                _status_ok, status_data, _err = await client.get_node_status(probe_url, api_key)
                status_dict = status_data if isinstance(status_data, dict) else None
                detected_country_ru = ""
                if needs_country_ru and status_dict is not None:
                    detected_country_ru, _ = await auto_detect_node_geo(
                        probe_url, status_dict, "exit_node", resolved_ip=existing_ip
                    )
                # /v1/health failed (e.g., Xray down): persist status telemetry without updating last_successful_check.
                return server_id, False, None, status_dict, detected_country_ru
            except Exception as exc:
                logger.debug("Live node refresh probe failed for server %d: %s", server_id, exc)
                return server_id, False, None, None, ""

    async with XrayNodeClient(timeout=5.0, max_retries=0) as client:
        results = await asyncio.gather(
            *(
                _probe_one(client, sid, probe_url, key, need_geo, existing_ip)
                for sid, probe_url, _raw_url, key, need_geo, existing_ip in targets
            ),
            return_exceptions=False,
        )

    probed_count = len(results)
    succeeded_count = sum(1 for _, ok, _, _, _ in results if ok)
    failed_node_ids = sorted(sid for sid, ok, _, _, _ in results if not ok)

    changed_eu_ids: list[int] = []
    role_changed_ids: list[int] = []
    exit_loc_changed_ids: list[int] = []
    async with session_scope() as session:
        for server_id, probe_ok, health_data, status_data, detected_country_ru in sorted(
            results, key=lambda r: r[0]
        ):
            payload = health_data if isinstance(health_data, dict) else status_data
            if not isinstance(payload, dict):
                continue
            srv = await get_server_by_id(session, server_id, for_update=True)
            if srv is None:
                continue
            snap_probe_url, snap_api_url, snap_key = target_snapshots[server_id]
            if (
                srv.api_url != snap_api_url
                or get_server_xray_api_url(srv) != snap_probe_url
                or srv.api_key != snap_key
            ):
                logger.info(
                    "Skipping telemetry write for server %d: api_url/api_key changed mid-flight",
                    server_id,
                )
                continue

            update_kwargs: dict[str, Any] = {}
            role_mismatch_blocked = False
            if probe_ok and (
                payload.get("role")
                or has_caps_telemetry(payload)
            ):
                reported_role = extract_reported_v2_role(payload)
                current_role = str(srv.role or "").strip().lower()
                has_assigned_role = current_role in V2_NODE_ROLES
                norm_existing_caps = sorted(
                    {str(c).strip().lower() for c in (srv.capabilities or []) if isinstance(c, str) and c.strip()}
                )
                role_mismatch_blocked = bool(
                    reported_role
                    and reported_role != current_role
                    and has_assigned_role
                )
                if role_mismatch_blocked:
                    logger.warning(
                        "Live refresh blocked role/capabilities overwrite for server %d (%s): reported %s vs assigned %s",
                        server_id,
                        srv.name,
                        reported_role,
                        current_role,
                    )
                else:
                    if reported_role and reported_role != current_role:
                        update_kwargs["role"] = reported_role
                        role_changed_ids.append(server_id)
                        logger.warning(
                            "Live refresh synced DB role for server %d (%s): %s -> %s",
                            server_id,
                            srv.name,
                            current_role or "none",
                            reported_role,
                        )
                    can_update_caps = (
                        (not has_assigned_role or reported_role == current_role)
                        and reported_role in V2_NODE_ROLES
                    )
                    effective_role_for_caps = (
                        update_kwargs.get("role")
                        or (current_role if has_assigned_role else None)
                        or get_server_role(srv)
                    )
                    caps_telemetry_present = has_caps_telemetry(payload)
                    derived_caps = derive_v2_capabilities(
                        None, payload, role=effective_role_for_caps
                    )
                    norm_derived_caps = sorted(
                        {str(c).strip().lower() for c in derived_caps if isinstance(c, str) and c.strip()}
                    )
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
                                "Live refresh blocked capabilities overwrite for server %d (%s): reported role missing/unknown for assigned role %s (reported caps %s vs assigned %s)",
                                server_id,
                                srv.name,
                                current_role or "none",
                                norm_derived_caps,
                                norm_existing_caps,
                            )
                        else:
                            update_kwargs["capabilities"] = derived_caps
                            logger.info(
                                "Live refresh updated DB capabilities for server %d (%s): %s -> %s",
                                server_id,
                                srv.name,
                                norm_existing_caps,
                                norm_derived_caps,
                            )
            prev_extra = srv.extra_data
            prev_loc_code = (
                str(prev_extra.get("location_code") or "").strip().lower()
                if isinstance(prev_extra, dict)
                else ""
            )
            extra_patch = _build_v2_extra_patch(prev_extra, status_data, health_data)
            if not probe_ok or role_mismatch_blocked:
                extra_patch.pop("role", None)
            if extra_patch:
                next_extra = apply_v2_extra_patch(prev_extra, extra_patch)
                if next_extra != prev_extra:
                    update_kwargs["extra_data"] = next_extra
                if (
                    get_server_role(srv) == "eu_hub"
                    and _has_effective_eu_bridge_cfg_change(prev_extra, next_extra)
                ):
                    changed_eu_ids.append(server_id)
            effective_role = update_kwargs.get("role") or get_server_role(srv)
            if effective_role == "exit_node" and (
                update_kwargs.get("role") == "exit_node" or "location_code" in extra_patch
            ):
                exit_extra = dict(
                    update_kwargs.get("extra_data")
                    if isinstance(update_kwargs.get("extra_data"), dict)
                    else (prev_extra if isinstance(prev_extra, dict) else {})
                )
                unique_loc = await _ensure_unique_exit_location_code(
                    session, server_id, exit_extra.get("location_code")
                )
                if exit_extra.get("location_code") != unique_loc:
                    exit_extra["location_code"] = unique_loc
                    update_kwargs["extra_data"] = exit_extra
            next_extra_final = update_kwargs.get("extra_data")
            next_loc_code = (
                str(next_extra_final.get("location_code") or "").strip().lower()
                if isinstance(next_extra_final, dict)
                else prev_loc_code
            )
            if effective_role == "exit_node" and next_loc_code != prev_loc_code:
                exit_loc_changed_ids.append(server_id)
            if effective_role == "exit_node" and detected_country_ru:
                geo_extra = dict(
                    update_kwargs.get("extra_data")
                    if isinstance(update_kwargs.get("extra_data"), dict)
                    else (prev_extra if isinstance(prev_extra, dict) else {})
                )
                if not str(geo_extra.get("country_name_ru") or "").strip():
                    geo_extra["country_name_ru"] = detected_country_ru[:60]
                    update_kwargs["extra_data"] = geo_extra
            if probe_ok:
                update_kwargs["last_successful_check"] = now_utc()

            if update_kwargs:
                await update_server(session, srv, **update_kwargs)

        if changed_eu_ids:
            all_servers_cache = await get_all_servers(session)
            for eu_id in changed_eu_ids:
                await clear_eu_bridge_block_state_on_ru_hubs(
                    session, eu_id, servers_cache=all_servers_cache
                )

        nodes = await list_nodes(session)

    _invalidate_status_cache()
    if changed_eu_ids or role_changed_ids or exit_loc_changed_ids:
        from services.topology_sync_service import sync_v2_topology_to_nodes_nonblocking

        try:
            await sync_v2_topology_to_nodes_nonblocking(only_changed=True)
        except Exception as exc:
            logger.warning("Post-refresh topology sync failed: %s", exc)

    probe_meta = {
        "probed_count": probed_count,
        "succeeded_count": succeeded_count,
        "failed_node_ids": failed_node_ids,
        "probed_at": now_utc().isoformat(),
        "cached": False,
    }
    return {"nodes": nodes, "probe": probe_meta}


async def refresh_nodes() -> dict[str, Any]:
    """Probe active reachable v2 nodes outside DB transaction, persist fresh telemetry, and return nodes + probe summary."""
    async with _get_refresh_lock():
        return await _execute_refresh_nodes()


_checking_node_ids: set[int] = set()
_SAFE_CHECK_TELEMETRY_KEYS = (
    "system_load",
    "disk_usage",
    "module_errors",
    "last_apply",
    "ssl_cert",
    "modules",
)


def _format_single_check_error(
    status_code: int,
    core_running: bool | None,
    grpc_ok: bool | None,
    raw_err: str | None,
    source: str,
    fallback_err: str | None = None,
) -> str | None:
    if status_code == 503:
        if core_running is True and grpc_ok is True:
            return "HTTP 503: не завершена синхронизация epoch на ноде"
        if core_running is False or grpc_ok is False:
            return "HTTP 503: ядро или gRPC не готовы"
        return raw_err or "HTTP 503: сервис на ноде недоступен"
    if status_code == 401:
        return "HTTP 401: неверный API-ключ"
    if status_code == 429:
        return "HTTP 429: временная блокировка на ноде из-за частых ошибок ключа"
    if source == "status" and status_code == 404:
        return "Эндпоинт /v1/health не найден, метаданные получены через /v1/node/status"
    if source == "none" and fallback_err:
        base = raw_err or (f"HTTP {status_code}" if status_code else "Ошибка /v1/health")
        return f"{base}; fallback /v1/node/status: {fallback_err}"
    if raw_err:
        return raw_err
    return f"HTTP {status_code}" if status_code else "Нода недоступна"


async def check_single_node(server_id: int) -> dict[str, Any]:
    """Probe a single node (including disabled) without changing active/health state or topology."""
    if server_id in _checking_node_ids:
        raise AdminNodeServiceError("Проверка этой ноды уже выполняется", status_code=409)

    _checking_node_ids.add(server_id)
    try:
        try:
            async with session_scope() as session:
                server = await get_server_by_id(session, server_id, for_update=False)
                if server is None:
                    raise AdminNodeServiceError("Node not found", status_code=404)
                probe_url = get_server_xray_api_url(server)
                raw_api_url = server.api_url
                api_key = server.api_key
                node_snapshot = serialize_server_node(server)
        except AdminNodeServiceError:
            raise
        except RuntimeError as exc:
            if not str(exc).startswith("CRITICAL:"):
                raise
            logger.error("Failed to decrypt node %d credentials during check: %s", server_id, exc)
            raise AdminNodeServiceError("Не удалось расшифровать ключ доступа ноды", status_code=500) from exc

        if not probe_url or not api_key:
            raise AdminNodeServiceError("У ноды не заданы api_url или api_key", status_code=400)

        started = time.monotonic()
        if not await is_safe_url(probe_url):
            return {
                "node": node_snapshot,
                "check": {
                    "ok": False,
                    "http_status": 0,
                    "core_running": None,
                    "grpc_ok": None,
                    "error": "Небезопасный или недопустимый URL ноды",
                    "latency_ms": max(0, int(round((time.monotonic() - started) * 1000))),
                    "checked_at": now_utc().isoformat(),
                    "source": "none",
                },
            }

        async with XrayNodeClient(timeout=5.0, max_retries=0) as client:
            health_ok, status_code, health_data, health_err = await client.check_health_detailed(
                probe_url, api_key, timeout=5.0
            )
            has_valid_health_payload = isinstance(health_data, dict) and status_code in (200, 503)
            source = "health" if has_valid_health_payload else "none"
            telemetry_payload: dict[str, Any] | None = health_data if has_valid_health_payload else None
            fallback_err: str | None = None

            if status_code == 404 or (status_code == 200 and not isinstance(health_data, dict)):
                st_ok, st_data, st_err = await client.get_node_status(probe_url, api_key, timeout=5.0)
                if st_ok and isinstance(st_data, dict):
                    telemetry_payload = st_data
                    source = "status"
                elif st_err:
                    fallback_err = st_err

        latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        raw_core = health_data.get("xray_running") if has_valid_health_payload else None
        raw_grpc = health_data.get("grpc_ok") if has_valid_health_payload else None
        core_running = raw_core if isinstance(raw_core, bool) else None
        grpc_ok = raw_grpc if isinstance(raw_grpc, bool) else None
        error_msg = None if health_ok else _format_single_check_error(
            status_code, core_running, grpc_ok, health_err, source, fallback_err=fallback_err
        )

        try:
            async with session_scope() as session:
                srv = await get_server_by_id(session, server_id, for_update=True)
                if srv is None:
                    raise AdminNodeServiceError("Node not found", status_code=404)
                same_target = (
                    srv.api_url == raw_api_url
                    and get_server_xray_api_url(srv) == probe_url
                    and srv.api_key == api_key
                )
                if same_target and isinstance(telemetry_payload, dict):
                    extra = dict(srv.extra_data) if isinstance(srv.extra_data, dict) else {}
                    changed = False
                    for key in _SAFE_CHECK_TELEMETRY_KEYS:
                        if key not in telemetry_payload:
                            continue
                        val = telemetry_payload[key]
                        if val is None and key in ("last_apply", "ssl_cert"):
                            if key in extra:
                                extra.pop(key, None)
                                changed = True
                            continue
                        if not isinstance(val, dict):
                            continue
                        if key == "module_errors" and not val:
                            if extra.get(key):
                                extra[key] = {}
                                changed = True
                            continue
                        if not val:
                            continue
                        if extra.get(key) != val:
                            extra[key] = val
                            changed = True
                    if changed:
                        srv = await update_server(session, srv, extra_data=extra)
                        _invalidate_status_cache()
                serialized = serialize_server_node(srv)
        except AdminNodeServiceError:
            raise
        except RuntimeError as exc:
            if not str(exc).startswith("CRITICAL:"):
                raise
            logger.error("Failed to decrypt node %d credentials after check: %s", server_id, exc)
            raise AdminNodeServiceError("Не удалось расшифровать ключ доступа ноды", status_code=500) from exc

        return {
            "node": serialized,
            "check": {
                "ok": bool(health_ok),
                "http_status": status_code,
                "core_running": core_running,
                "grpc_ok": grpc_ok,
                "error": error_msg,
                "latency_ms": latency_ms,
                "checked_at": now_utc().isoformat(),
                "source": source,
            },
        }
    finally:
        _checking_node_ids.discard(server_id)


async def _ensure_unique_exit_location_code(
    session: AsyncSession,
    server_id: int,
    raw_code: Any,
) -> str:
    """Ensure every exit_node has a unique location_code across all exit_node servers."""
    base_code = re.sub(r"[^a-z0-9_-]+", "", str(raw_code or "").strip().lower())[:32]
    if not base_code:
        base_code = f"exit{server_id}"
    all_srvs = await get_all_servers(session)
    taken = {
        str(
            (s.extra_data.get("location_code") if isinstance(s.extra_data, dict) else None)
            or f"exit{s.id}"
        ).strip().lower()
        for s in all_srvs
        if s.id != server_id and get_server_role(s) == "exit_node"
    }
    if base_code not in taken:
        return base_code
    candidate = f"{base_code}{server_id}"[:32]
    if candidate not in taken:
        return candidate
    fallback = f"exit{server_id}"[:32]
    if fallback not in taken:
        return fallback
    suffix = 2
    while True:
        suffix_str = f"_{suffix}"
        candidate = f"exit{server_id}"[: 32 - len(suffix_str)] + suffix_str
        if candidate not in taken:
            return candidate
        suffix += 1


async def discover_and_add_node(
    *,
    admin_id: int,
    api_url: str,
    api_key: str,
    name: str = "",
    country_flag: str | None = None,
) -> dict[str, Any]:
    """Validate URL, probe bare v2 node outside DB transaction, persist Server, and write audit log."""
    clean_url = _normalize_api_url(api_url)
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise AdminNodeServiceError("api_key is required", status_code=400)

    async def _check_duplicate(s: AsyncSession) -> None:
        existing = await get_server_by_api_url(s, clean_url)
        if existing is not None:
            raise AdminNodeServiceError(
                f"Node with api_url already exists (id={existing.id})",
                status_code=409,
            )

    async with session_scope() as session:
        await _check_duplicate(session)

    status_data, health_data, probe_ok, probe_error = await _probe_v2_node(
        clean_url,
        clean_key,
    )
    if not probe_ok or not isinstance(status_data, dict):
        raise AdminNodeServiceError(
            f"Node probe failed: {probe_error or 'unreachable'}",
            status_code=502,
        )

    caps = derive_v2_capabilities(status_data, health_data)
    extra = merge_v2_extra_data(
        {},
        status_data,
        health_data,
    )
    hostname = urlparse(clean_url).hostname or ""
    resolved_ip = await _resolve_hostname_ipv4(hostname) if hostname else ""
    if resolved_ip:
        extra["ip"] = resolved_ip
    role = str(extra.get("role") or "").strip().lower()
    if role not in V2_NODE_ROLES:
        raise AdminNodeServiceError(
            f"Узел имеет ненастроенную или недопустимую роль ('{role or 'none'}'). "
            "Допустимые роли: ru_hub, eu_hub, exit_node. Завершите настройку узла перед добавлением в бот.",
            status_code=400,
        )
    detected_name, detected_flag = await auto_detect_node_geo(
        clean_url, status_data, role, resolved_ip=resolved_ip
    )
    if detected_name:
        extra["country_name_ru"] = detected_name[:60]

    clean_name = (name or "").strip()[:255]
    resolved_name = clean_name or detected_name or _derive_default_name(clean_url, status_data, role)

    if country_flag and country_flag.strip():
        raw_flag = country_flag.strip()[:10]
        resolved_flag = country_code_to_flag(raw_flag) or raw_flag
    else:
        resolved_flag = detected_flag
    protocol = VLESS_PROTOCOL

    async def _persist_new_node(s: AsyncSession) -> dict[str, Any]:
        await _check_duplicate(s)
        server = await create_server(
            session=s,
            name=resolved_name,
            role=role,
            api_url=clean_url,
            api_key=clean_key,
            country_flag=resolved_flag,
            protocol=protocol,
            capabilities=caps,
            lifecycle_status=ServerLifecycleStatus.ACTIVE,
            extra_data=extra,
            is_active=False,
        )
        # Новая нода добавляется выключенной (как после ручного «Выключить»):
        # админ включает её сам, когда роль, TLS и связи готовы.
        server.health_state = ServerHealthState.MANUAL_DISABLED
        server.disabled_reason = "manual"
        server.disabled_at = now_utc()
        if role == "exit_node":
            unique_loc = await _ensure_unique_exit_location_code(
                s, server.id, extra.get("location_code")
            )
            if extra.get("location_code") != unique_loc:
                extra["location_code"] = unique_loc
                server.extra_data = dict(extra)
                from sqlalchemy.orm.attributes import flag_modified
                flag_modified(server, "extra_data")
        if isinstance(health_data, dict) and health_data.get("status") == "ok":
            server.last_successful_check = now_utc()
            if health_data.get("node_epoch"):
                server.xray_instance_epoch = str(health_data.get("node_epoch"))
            if health_data.get("boot_id"):
                server.xray_instance_boot_id = str(health_data.get("boot_id"))
            if health_data.get("starttime") is not None:
                server.xray_instance_starttime = int(health_data["starttime"])
        await s.flush()
        await s.refresh(server)

        await AuditService.log_action(
            s,
            admin_id=admin_id,
            action=AdminAuditAction.ADD_SERVER,
            target_type="server",
            target_id=server.id,
            details={
                "name": server.name,
                "role": role,
                "capabilities": caps,
            },
        )
        return {
            "node": serialize_server_node(server),
            "probe_ok": True,
        }

    async with session_scope() as session:
        res = await _persist_new_node(session)
    _invalidate_status_cache()
    return res


def _invalidate_status_cache() -> None:
    try:
        from services.server_status_service import invalidate_status_cache

        invalidate_status_cache()
    except Exception:
        pass


def _queue_topology_sync(session: AsyncSession) -> None:
    """Queue v2 topology sync to run after the current transaction commits and releases row locks."""
    async def _sync_topology() -> None:
        from services.topology_sync_service import sync_v2_topology_to_nodes_nonblocking

        try:
            results = await sync_v2_topology_to_nodes_nonblocking()
            failed_ids = [sid for sid, ok in results.items() if not ok]
            if failed_ids:
                logger.warning(
                    "Queued v2 topology sync had failed nodes %s; automatic retry armed.",
                    failed_ids,
                )
        except Exception as exc:
            logger.warning(
                "Queued v2 topology sync failed (%s); automatic retry armed.",
                exc,
            )

    queue_post_commit_task(session, _sync_topology)


async def update_node_settings(
    *,
    admin_id: int,
    server_id: int,
    name: str | None = None,
    country_flag: str | None = None,
    api_url: str | None = None,
    api_key: str | None = None,
    in_standard: bool | None = None,
    in_white_internet: bool | None = None,
    vless_name: str | None = None,
    server_description: str | None = None,
    std_fp: str | None = None,
    fragment_enabled: bool | None = None,
    fragment_packets: str | None = None,
    fragment_length: str | None = None,
    fragment_interval: str | None = None,
    wi_fp: str | None = None,
    manual_blocked_eu_ids: list[int] | None = None,
    reverse_eu_ids: list[int] | None = None,
    hosting_limit_gb: int | None = None,
    hosting_reset_day: int | None = None,
    host_used_gb: float | None = None,
    hosting_traffic_mode: str | None = None,
    hosting_traffic_unit: str | None = None,
) -> dict[str, Any]:
    """Update admin-editable node metadata and credentials, probing changed endpoints outside DB tx."""
    clean_url: str | None = None
    if api_url is not None:
        clean_url = _normalize_api_url(api_url)
        if not await is_safe_url(clean_url):
            raise AdminNodeServiceError("Unsafe or forbidden node URL", status_code=400)

    clean_key: str | None = None
    if api_key is not None:
        clean_key = api_key.strip()
        if not clean_key:
            raise AdminNodeServiceError("api_key cannot be empty", status_code=400)

    async with session_scope() as session:
        server_ro = await get_server_by_id(session, server_id, for_update=False)
        if server_ro is None:
            raise AdminNodeServiceError("Node not found", status_code=404)
        if clean_url is not None:
            existing = await get_server_by_api_url(session, clean_url)
            if existing is not None and existing.id != server_id:
                raise AdminNodeServiceError(
                    "Node with this api_url already exists",
                    status_code=409,
                )
        cur_url, cur_key = server_ro.api_url, server_ro.api_key
    url_changed = clean_url is not None and clean_url != cur_url
    key_changed = clean_key is not None and clean_key != cur_key

    if url_changed and clean_url is not None and clean_key is None:
        cur_p = urlparse(cur_url)
        new_p = urlparse(clean_url)
        cur_origin = (cur_p.scheme.lower(), (cur_p.hostname or "").lower(), cur_p.port or (443 if cur_p.scheme.lower() == "https" else 80))
        new_origin = (new_p.scheme.lower(), (new_p.hostname or "").lower(), new_p.port or (443 if new_p.scheme.lower() == "https" else 80))
        if cur_origin != new_origin:
            raise AdminNodeServiceError(
                "При смене адреса/порта узла необходимо явно указать api_key",
                status_code=400,
            )

    if url_changed or key_changed:
        target_url = clean_url if clean_url is not None else cur_url
        target_key = clean_key if clean_key is not None else cur_key
        _status, _health, probe_ok, probe_err = await _probe_v2_node(target_url, target_key)
        if not probe_ok:
            raise AdminNodeServiceError(
                f"Узел недоступен по новым параметрам: {probe_err or 'unreachable'}",
                status_code=400,
            )

    resolved_ip = ""
    if clean_url is not None:
        host = urlparse(clean_url).hostname or ""
        resolved_ip = await _resolve_hostname_ipv4(host) if host else ""

    async def _apply_update(s: AsyncSession) -> dict[str, Any]:
        server = await get_server_by_id(s, server_id, for_update=True)
        if server is None:
            raise AdminNodeServiceError("Node not found", status_code=404)

        updates: dict[str, Any] = {}
        ip_changed = False
        if name is not None:
            clean_name = name.strip()[:255]
            if not clean_name:
                raise AdminNodeServiceError("name cannot be empty", status_code=400)
            updates["name"] = clean_name
        if country_flag is not None:
            raw_flag = country_flag.strip()[:10]
            if raw_flag:
                updates["country_flag"] = country_code_to_flag(raw_flag) or raw_flag
            else:
                updates["country_flag"] = None
        if clean_url is not None:
            existing = await get_server_by_api_url(s, clean_url)
            if existing is not None and existing.id != server_id:
                raise AdminNodeServiceError("Node with this api_url already exists", status_code=409)
            if clean_url != server.api_url:
                updates["api_url"] = clean_url
            if resolved_ip:
                cur_extra = server.extra_data if isinstance(server.extra_data, dict) else {}
                if cur_extra.get("ip") != resolved_ip:
                    extra_for_ip = dict(cur_extra)
                    extra_for_ip["ip"] = resolved_ip
                    updates["extra_data"] = extra_for_ip
                    ip_changed = True
        if clean_key is not None and clean_key != server.api_key:
            updates["api_key"] = clean_key

        extra_fields = (
            in_standard,
            in_white_internet,
            vless_name,
            server_description,
            std_fp,
            fragment_enabled,
            fragment_packets,
            fragment_length,
            fragment_interval,
            wi_fp,
            manual_blocked_eu_ids,
            reverse_eu_ids,
            hosting_limit_gb,
            hosting_reset_day,
            host_used_gb,
            hosting_traffic_mode,
            hosting_traffic_unit,
        )
        manual_exclusions_changed = False
        reverse_eu_changed = False
        changed_reverse_eu_ids: set[int] = set()
        if any(v is not None for v in extra_fields):
            base_extra = updates.get("extra_data")
            extra = (
                dict(base_extra)
                if isinstance(base_extra, dict)
                else (dict(server.extra_data) if isinstance(server.extra_data, dict) else {})
            )
            eu_by_id_cache: dict[int, Server] | None = None

            async def _get_eu_by_id() -> dict[int, Server]:
                nonlocal eu_by_id_cache
                if eu_by_id_cache is None:
                    all_servers = await get_all_servers(s)
                    eu_by_id_cache = {
                        srv.id: srv for srv in all_servers if get_server_role(srv) == "eu_hub"
                    }
                return eu_by_id_cache

            if manual_blocked_eu_ids is not None:
                if get_server_role(server) != "ru_hub":
                    raise AdminNodeServiceError(
                        "Ручное исключение маршрутов поддерживается только для входного шлюза (ru_hub)",
                        status_code=400,
                    )
                eu_by_id = await _get_eu_by_id()
                unknown_ids = [eid for eid in manual_blocked_eu_ids if eid not in eu_by_id]
                if unknown_ids:
                    raise AdminNodeServiceError(
                        f"Внешний шлюз #{unknown_ids[0]} не найден",
                        status_code=400,
                    )
                cleaned_manual = sorted({int(eid) for eid in manual_blocked_eu_ids})
                active_eu_ids = {eid for eid, esrv in eu_by_id.items() if is_eu_hub_enabled(esrv)}
                if active_eu_ids and active_eu_ids.issubset(set(cleaned_manual)):
                    raise AdminNodeServiceError(
                        "Нельзя вручную отключить все активные внешние шлюзы",
                        status_code=400,
                    )
                prev_manual = sorted(extract_extra_int_id_set(extra, "manual_blocked_eu_ids"))
                if cleaned_manual != prev_manual:
                    manual_exclusions_changed = True
                    extra.pop("bridge_problem", None)
                if cleaned_manual:
                    extra["manual_blocked_eu_ids"] = cleaned_manual
                    prune_ru_hub_bridge_state(extra, set(cleaned_manual))
                else:
                    extra.pop("manual_blocked_eu_ids", None)
            if reverse_eu_ids is not None:
                if get_server_role(server) != "ru_hub":
                    raise AdminNodeServiceError(
                        "Обратное направление маршрута поддерживается только для входного шлюза (ru_hub)",
                        status_code=400,
                    )
                eu_by_id = await _get_eu_by_id()
                unknown_rev_ids = [eid for eid in reverse_eu_ids if eid not in eu_by_id]
                if unknown_rev_ids:
                    raise AdminNodeServiceError(
                        f"Внешний шлюз #{unknown_rev_ids[0]} не найден",
                        status_code=400,
                    )
                cleaned_reverse = sorted({int(eid) for eid in reverse_eu_ids})
                if cleaned_reverse:
                    from services.topology_sync_service import ru_hub_supports_reverse

                    if not ru_hub_supports_reverse(server):
                        raise AdminNodeServiceError(
                            "Обратный маршрут требует включённый прямой вход :443 на этом входном шлюзе",
                            status_code=400,
                        )
                prev_reverse = sorted(extract_extra_int_id_set(extra, "reverse_eu_ids"))
                if cleaned_reverse != prev_reverse:
                    reverse_eu_changed = True
                    changed_reverse_eu_ids = set(prev_reverse) ^ set(cleaned_reverse)
                    prune_ru_hub_bridge_state(extra, changed_reverse_eu_ids)
                    extra.pop("bridge_problem", None)
                if cleaned_reverse:
                    extra["reverse_eu_ids"] = cleaned_reverse
                else:
                    extra.pop("reverse_eu_ids", None)
            if in_standard is not None:
                extra["in_standard"] = bool(in_standard)
            if in_white_internet is not None:
                extra["in_white_internet"] = bool(in_white_internet)
            if fragment_enabled is not None:
                if fragment_enabled:
                    extra["fragment_enabled"] = True
                else:
                    extra.pop("fragment_enabled", None)
            for key, raw_val, max_len in (
                ("vless_name", vless_name, 120),
                ("server_description", server_description, 30),
                ("fp", std_fp, 32),
                ("fragment_packets", fragment_packets, 16),
                ("fragment_length", fragment_length, 32),
                ("fragment_interval", fragment_interval, 32),
                ("wi_fp", wi_fp, 32),
            ):
                if raw_val is not None:
                    clean_val = raw_val.strip()[:max_len]
                    if clean_val:
                        extra[key] = clean_val
                    else:
                        extra.pop(key, None)
            prev_mode = get_server_hosting_traffic_mode(extra)
            prev_cycle = extra.get("host_traffic_cycle")
            prev_alert_cycle = extra.get("hosting_alert_cycle")
            prev_reset_day = get_server_hosting_reset_day(extra)

            if hosting_traffic_mode is not None:
                norm_mode = str(hosting_traffic_mode).strip().lower()
                if norm_mode not in HOSTING_TRAFFIC_MODES:
                    raise AdminNodeServiceError("Unsupported hosting_traffic_mode", status_code=400)
                extra["hosting_traffic_mode"] = norm_mode
            if hosting_traffic_unit is not None:
                norm_unit = str(hosting_traffic_unit).strip().lower()
                if norm_unit not in HOSTING_TRAFFIC_UNITS:
                    raise AdminNodeServiceError("Unsupported hosting_traffic_unit", status_code=400)
                extra["hosting_traffic_unit"] = norm_unit
            if hosting_reset_day is not None:
                extra["hosting_reset_day"] = max(1, min(31, int(hosting_reset_day)))
                if host_used_gb is None:
                    now_dt = now_utc()
                    new_cycle = get_hosting_billing_cycle(now_dt, extra["hosting_reset_day"])
                    old_active_cycle = get_hosting_billing_cycle(now_dt, prev_reset_day)
                    if prev_cycle and prev_cycle == old_active_cycle and prev_cycle != new_cycle:
                        extra["host_traffic_cycle"] = new_cycle
            if hosting_limit_gb is not None:
                if int(hosting_limit_gb) <= 0:
                    extra.pop("hosting_limit_gb", None)
                    extra.pop("hosting_alert_level", None)
                    extra.pop("hosting_alert_cycle", None)
                else:
                    extra["hosting_limit_gb"] = int(hosting_limit_gb)
            def _safe_int(raw_val: Any, default: int = 0) -> int:
                if raw_val is None or isinstance(raw_val, bool):
                    return default
                try:
                    return int(raw_val)
                except (TypeError, ValueError):
                    return default

            def _raw_for_mode(tx_val: int, rx_val: int, mode_val: str) -> int:
                if mode_val == "tx":
                    return tx_val
                if mode_val == "rx":
                    return rx_val
                return tx_val + rx_val

            if (
                hosting_traffic_mode is not None
                and extra.get("hosting_traffic_mode") != prev_mode
                and host_used_gb is None
            ):
                eff_reset_day = get_server_hosting_reset_day(extra)
                curr_cycle = get_hosting_billing_cycle(now_utc(), eff_reset_day)
                if extra.get("host_traffic_cycle") == curr_cycle and (
                    extra.get("host_monthly_tx_bytes") is not None
                    or extra.get("host_monthly_rx_bytes") is not None
                ):
                    tx_b = max(0, _safe_int(extra.get("host_monthly_tx_bytes"), 0))
                    rx_b = max(0, _safe_int(extra.get("host_monthly_rx_bytes"), 0))
                    expected_prev = _raw_for_mode(tx_b, rx_b, prev_mode)
                    norm_m = extra["hosting_traffic_mode"]
                    new_raw = _raw_for_mode(tx_b, rx_b, norm_m)
                    raw_offset = extra.get("host_traffic_offset_bytes")
                    if raw_offset is not None:
                        offset_b = _safe_int(raw_offset, 0)
                        extra["host_monthly_traffic_bytes"] = max(0, new_raw + offset_b)
                    else:
                        cur_monthly = extra.get("host_monthly_traffic_bytes")
                        if cur_monthly is None:
                            extra["host_monthly_traffic_bytes"] = new_raw
                        else:
                            cur_monthly_int = max(0, _safe_int(cur_monthly, expected_prev))
                            if cur_monthly_int != expected_prev:
                                # One-time migration from legacy implicit calibration offset (e.g. prod id=26).
                                offset_b = cur_monthly_int - expected_prev
                                extra["host_traffic_offset_bytes"] = offset_b
                                extra["host_monthly_traffic_bytes"] = max(0, new_raw + offset_b)
                            else:
                                extra["host_monthly_traffic_bytes"] = new_raw
            if host_used_gb is not None:
                eff_reset_day = get_server_hosting_reset_day(extra)
                curr_cycle = get_hosting_billing_cycle(now_utc(), eff_reset_day)
                unit_bytes = get_server_hosting_unit_bytes(extra)
                used_bytes = max(0, int(round(float(host_used_gb) * unit_bytes)))
                same_cycle = prev_cycle == curr_cycle
                extra["host_traffic_cycle"] = curr_cycle
                extra["host_monthly_traffic_bytes"] = used_bytes
                if used_bytes == 0 or not same_cycle:
                    extra["host_monthly_tx_bytes"] = 0
                    extra["host_monthly_rx_bytes"] = 0
                    extra["host_traffic_offset_bytes"] = used_bytes
                    extra.pop("host_last_tx_bytes", None)
                    extra.pop("host_last_rx_bytes", None)
                    extra.pop("host_last_raw_bytes", None)
                else:
                    tx_b = max(0, _safe_int(extra.get("host_monthly_tx_bytes"), 0))
                    rx_b = max(0, _safe_int(extra.get("host_monthly_rx_bytes"), 0))
                    norm_m = get_server_hosting_traffic_mode(extra)
                    raw_for_mode = _raw_for_mode(tx_b, rx_b, norm_m)
                    extra["host_monthly_tx_bytes"] = tx_b
                    extra["host_monthly_rx_bytes"] = rx_b
                    extra["host_traffic_offset_bytes"] = used_bytes - raw_for_mode
                    if not server.is_active:
                        # Drop host_last_* baselines on inactive nodes so re-enabling later doesn't jump with downtime traffic.
                        extra.pop("host_last_tx_bytes", None)
                        extra.pop("host_last_rx_bytes", None)
                        extra.pop("host_last_raw_bytes", None)
            if any(
                v is not None
                for v in (
                    hosting_limit_gb,
                    hosting_reset_day,
                    host_used_gb,
                    hosting_traffic_mode,
                    hosting_traffic_unit,
                )
            ):
                new_usage = get_server_hosting_usage(extra)
                if new_usage.limit_gb is not None:
                    if (
                        not server.is_active
                        and server.disabled_reason == "HOSTING_TRAFFIC_LIMIT"
                        and prev_alert_cycle
                        and prev_alert_cycle != new_usage.current_cycle
                    ):
                        extra["hosting_alert_cycle"] = prev_alert_cycle
                    else:
                        extra["hosting_alert_cycle"] = new_usage.current_cycle
                    prev_alert = int(extra.get("hosting_alert_level", 0) or 0)
                    if new_usage.pct < 80.0:
                        extra["hosting_alert_level"] = 0
                    elif new_usage.pct < 90.0:
                        extra["hosting_alert_level"] = min(prev_alert, 80)
                    elif not server.is_active and server.disabled_reason == "HOSTING_TRAFFIC_LIMIT":
                        extra["hosting_alert_level"] = 90
                    else:
                        extra["hosting_alert_level"] = 0
            updates["extra_data"] = extra

        if not updates:
            return serialize_server_node(server)

        old_in_std = (server.extra_data or {}).get("in_standard") is not False if isinstance(server.extra_data, dict) else True
        updated = await update_server(s, server, **updates)
        new_in_std = (updated.extra_data or {}).get("in_standard") is not False if isinstance(updated.extra_data, dict) else True
        std_membership_changed = (
            in_standard is not None
            and old_in_std != new_in_std
            and get_server_role(updated) == "exit_node"
        )
        if changed_reverse_eu_ids:
            st_ru = get_server_monitor_state(updated.id)
            for rev_eid in changed_reverse_eu_ids:
                st_ru.bridge_runtime.pop(rev_eid, None)
        if std_membership_changed:
            await _bump_active_vless_versions_and_queue_resync(s)
        elif (
            "api_url" in updates
            or ip_changed
            or manual_exclusions_changed
            or reverse_eu_changed
            or any(v is not None for v in (in_standard, in_white_internet))
        ):
            _queue_topology_sync(s)
        await AuditService.log_action(
            s,
            admin_id=admin_id,
            action=AdminAuditAction.EDIT_SERVER,
            target_type="server",
            target_id=updated.id,
            details={"updated_fields": sorted(updates.keys())},
        )
        return serialize_server_node(updated)

    async with session_scope() as session:
        res = await _apply_update(session)
    _invalidate_status_cache()
    return res


async def _bump_active_vless_versions_and_queue_resync(session: AsyncSession) -> None:
    """Bump active VLESS subscription versions so node fencing permits exit_node grant/revocation changes."""
    from services.vless_subscription_service import VlessSubscriptionService

    await session.execute(
        update(VlessSubscription)
        .where(VlessSubscription.is_active.is_(True))
        .values(version=VlessSubscription.version + 1)
    )
    ru_hubs = await VlessSubscriptionService.get_configured_vless_servers(session)
    hub_ids = [hub.id for hub in ru_hubs]

    async def _sync_topology_then_hubs(hids: list[int] = hub_ids) -> None:
        from services.topology_sync_service import sync_v2_topology_to_nodes_nonblocking

        try:
            await sync_v2_topology_to_nodes_nonblocking()
        except Exception as exc:
            logger.warning("Pre-provision v2 topology sync failed (%s); continuing.", exc)
        for hid in hids:
            VlessSubscriptionService.sync_all_active_to_server_background(hid)

    queue_post_commit_task(session, _sync_topology_then_hubs)


async def toggle_node(
    session: AsyncSession,
    *,
    admin_id: int,
    server_id: int,
    is_active: bool | None = None,
) -> dict[str, Any]:
    """Enable or disable a node cleanly, respecting MANUAL_DISABLED health state."""
    server = await get_server_by_id(session, server_id, for_update=True)
    if server is None:
        raise AdminNodeServiceError("Node not found", status_code=404)

    target_active = (not bool(server.is_active)) if is_active is None else bool(is_active)
    if target_active and server.lifecycle_status == ServerLifecycleStatus.DECOMMISSIONING:
        raise AdminNodeServiceError(
            "Сервер в статусе вывода (Drain). Сначала верните его в ACTIVE.",
            status_code=400,
        )
    if target_active:
        updates = {
            "is_active": True,
            "disabled_reason": None,
            "disabled_at": None,
            "health_state": ServerHealthState.ONLINE,
            "consecutive_fails": 0,
        }
    else:
        updates = {
            "is_active": False,
            "disabled_reason": "manual",
            "disabled_at": now_utc(),
            "health_state": ServerHealthState.MANUAL_DISABLED,
        }

    updated = await update_server(session, server, **updates)
    reset_server_monitor_state(
        updated.id,
        new_state=updated.health_state or (ServerHealthState.ONLINE if target_active else ServerHealthState.MANUAL_DISABLED),
    )
    role = get_server_role(updated)
    is_std_exit = role == "exit_node" and (
        (updated.extra_data or {}).get("in_standard") is not False
        if isinstance(updated.extra_data, dict)
        else True
    )
    if is_std_exit:
        await _bump_active_vless_versions_and_queue_resync(session)
    elif target_active and role == "ru_hub":
        from services.vless_subscription_service import VlessSubscriptionService
        from services.white_internet_service import WhiteInternetService

        sid = updated.id

        async def _sync_topology_then_ru(sid: int = sid) -> None:
            from services.topology_sync_service import sync_v2_topology_to_nodes_nonblocking

            try:
                await sync_v2_topology_to_nodes_nonblocking()
            except Exception as exc:
                logger.warning("Pre-provision v2 topology sync failed (%s); continuing.", exc)
            VlessSubscriptionService.sync_all_active_to_server_background(sid)
            WhiteInternetService.sync_all_active_to_server_background(sid)

        queue_post_commit_task(session, _sync_topology_then_ru)
    elif target_active and role == "eu_hub":
        eu_sid = updated.id
        eu_api_url = get_server_xray_api_url(updated)
        eu_api_key = updated.api_key

        async def _refresh_eu_hub_and_sync_topology(
            sid: int = eu_sid,
            api_url: str | None = eu_api_url,
            api_key: str | None = eu_api_key,
        ) -> None:
            from services.topology_sync_service import sync_v2_topology_to_nodes_nonblocking

            discovered_eu_patch: dict[str, Any] = {}
            if api_url and api_key:
                try:
                    async with XrayNodeClient(timeout=3.0) as client:
                        ok, status_data, err = await client.get_node_status(
                            api_url, api_key, timeout=3.0
                        )
                    if ok and isinstance(status_data, dict):
                        merged_status = merge_v2_extra_data({}, status_data=status_data)
                        for key in ("relay_port", "bridge_transport", "bridge_xhttp_path", "bridge_fp"):
                            if key == "relay_port" and key not in merged_status:
                                continue
                            discovered_eu_patch[key] = merged_status.get(key)
                    elif err:
                        logger.warning(
                            "Pre-enable EU hub %s status refresh failed (%s); continuing.",
                            sid,
                            err,
                        )
                except Exception as exc:
                    logger.warning(
                        "Pre-enable EU hub %s status refresh error (%s); continuing.",
                        sid,
                        exc,
                    )

            try:
                async with session_scope() as post_session:
                    if discovered_eu_patch:
                        fresh_eu = await get_server_by_id(post_session, sid, for_update=True)
                        if fresh_eu is not None:
                            fresh_extra = dict(fresh_eu.extra_data or {})
                            changed = False
                            for key, val in discovered_eu_patch.items():
                                if val is None:
                                    if (
                                        key in ("bridge_transport", "bridge_xhttp_path", "bridge_fp")
                                        and key in fresh_extra
                                    ):
                                        fresh_extra.pop(key, None)
                                        changed = True
                                elif fresh_extra.get(key) != val:
                                    fresh_extra[key] = val
                                    changed = True
                            if changed:
                                await update_server(post_session, fresh_eu, extra_data=fresh_extra)
                    await clear_eu_bridge_block_state_on_ru_hubs(post_session, sid)
            except Exception as exc:
                logger.warning(
                    "Pre-enable EU hub %s DB refresh/block cleanup failed (%s); continuing.",
                    sid,
                    exc,
                )

            try:
                await sync_v2_topology_to_nodes_nonblocking()
            except Exception as exc:
                logger.warning("Post-enable EU hub %s topology sync failed (%s).", sid, exc)

        queue_post_commit_task(session, _refresh_eu_hub_and_sync_topology)
    else:
        _queue_topology_sync(session)
    await AuditService.log_action(
        session,
        admin_id=admin_id,
        action=AdminAuditAction.TOGGLE_SERVER,
        target_type="server",
        target_id=updated.id,
        details={"is_active": target_active},
    )
    _invalidate_status_cache()
    return serialize_server_node(updated)


def _jsonb_prefix_exists(col: Any, sid_prefix: str) -> Any:
    from sqlalchemy import select as sa_select

    k_tv = func.jsonb_each(col).table_valued("key", "value")
    return exists(sa_select(literal(1)).select_from(k_tv).where(k_tv.c.key.startswith(sid_prefix)))


def _strip_server_snapshot_keys_expr(col: Any, sid_key: str, sid_prefix: str) -> Any:
    from sqlalchemy import select as sa_select

    kv_tv = func.jsonb_each(col).table_valued("key", "value")
    filtered = (
        sa_select(func.jsonb_object_agg(kv_tv.c.key, kv_tv.c.value))
        .select_from(kv_tv)
        .where(kv_tv.c.key != sid_key, ~kv_tv.c.key.startswith(sid_prefix))
        .scalar_subquery()
    )
    return func.coalesce(filtered, cast({}, JSONB))


async def delete_node(
    session: AsyncSession,
    *,
    admin_id: int,
    server_id: int,
    force: bool = False,
) -> dict[str, Any]:
    """Delete a server record from DB, guarding active nodes unless force=True."""
    server = await get_server_by_id(session, server_id, for_update=True)
    if server is None:
        raise AdminNodeServiceError("Node not found", status_code=404)

    if not force and server.is_active:
        role = get_server_role(server)
        all_srvs = await get_all_servers(session)
        other_active_same_role = [
            s
            for s in all_srvs
            if s.id != server.id and s.is_active and get_server_role(s) == role
        ]
        msg = "Сервер сейчас активен. Выключите его или подтвердите принудительное удаление."
        if not other_active_same_role:
            msg += f" Внимание: это последний активный узел роли {role}."
        raise AdminNodeServiceError(msg, status_code=409)

    deleted_name = server.name
    deleted_role = get_server_role(server)
    deleted_extra = server.extra_data if isinstance(server.extra_data, dict) else {}
    deleted_loc_code = (
        str(deleted_extra.get("location_code") or f"exit{server_id}").strip().lower()
        if deleted_role == "exit_node"
        else ""
    )
    deleted_eu_ip = (
        str(deleted_extra.get("ip") or "").strip().lower()
        if deleted_role == "eu_hub"
        else ""
    )
    deleted_eu_domain = ""
    if deleted_role == "eu_hub":
        raw_dom = str(deleted_extra.get("domain") or "").strip().lower()
        if not raw_dom and server.api_url:
            raw_dom = str(urlparse(server.api_url).hostname or "").strip().lower()
        deleted_eu_domain = raw_dom
    await delete_server(session, server)
    sid_key = str(server_id)
    sid_prefix = f"{server_id}:"
    await session.execute(
        update(WhiteInternetSubscription)
        .where(
            or_(
                WhiteInternetSubscription.node_traffic_snapshots.has_key(sid_key),
                _jsonb_prefix_exists(WhiteInternetSubscription.node_traffic_snapshots, sid_prefix),
            )
        )
        .values(
            node_traffic_snapshots=_strip_server_snapshot_keys_expr(
                WhiteInternetSubscription.node_traffic_snapshots,
                sid_key,
                sid_prefix,
            ),
        )
    )
    await session.execute(
        update(VlessSubscription)
        .where(
            or_(
                VlessSubscription.node_traffic_snapshots.has_key(sid_key),
                _jsonb_prefix_exists(VlessSubscription.node_traffic_snapshots, sid_prefix),
            )
        )
        .values(
            node_traffic_snapshots=_strip_server_snapshot_keys_expr(
                VlessSubscription.node_traffic_snapshots,
                sid_key,
                sid_prefix,
            )
        )
    )
    remaining_servers = await get_all_servers(session)
    loc_still_used = bool(deleted_loc_code) and any(
        get_server_role(s) == "exit_node"
        and str(
            (s.extra_data if isinstance(s.extra_data, dict) else {}).get("location_code")
            or f"exit{s.id}"
        ).strip().lower()
        == deleted_loc_code
        for s in remaining_servers
        if s.id != server_id
    )
    eu_ip_still_used = bool(deleted_eu_ip) and any(
        get_server_role(s) == "eu_hub"
        and str((s.extra_data if isinstance(s.extra_data, dict) else {}).get("ip") or "").strip().lower()
        == deleted_eu_ip
        for s in remaining_servers
        if s.id != server_id
    )
    eu_dom_still_used = bool(deleted_eu_domain) and any(
        get_server_role(s) == "eu_hub"
        and str(
            (s.extra_data if isinstance(s.extra_data, dict) else {}).get("domain")
            or (urlparse(s.api_url).hostname if s.api_url else "")
            or ""
        ).strip().lower()
        == deleted_eu_domain
        for s in remaining_servers
        if s.id != server_id
    )
    for srv in remaining_servers:
        if srv.id == server_id or get_server_role(srv) != "ru_hub":
            continue
        cur_extra = dict(srv.extra_data) if isinstance(srv.extra_data, dict) else {}
        extra_changed = prune_ru_hub_bridge_state(cur_extra, {server_id}, include_manual=True)
        if deleted_loc_code and not loc_still_used:
            extra_changed = prune_ru_hub_exit_links(cur_extra, deleted_loc_code) or extra_changed
        if deleted_role == "eu_hub":
            extra_changed = (
                prune_ru_hub_eu_links(
                    cur_extra,
                    server_id,
                    eu_ip="" if eu_ip_still_used else deleted_eu_ip,
                    eu_domain="" if eu_dom_still_used else deleted_eu_domain,
                )
                or extra_changed
            )
        if extra_changed:
            await update_server(session, srv, extra_data=cur_extra)

    from database.repositories.system_settings_repo import get_system_setting, set_system_setting
    from services.subscription_ui_config import (
        SUBSCRIPTION_ORDER_SETTING_KEYS,
        prune_exit_id_from_bi_presets,
    )
    from services.vless_subscription_service import VlessSubscriptionService

    order_exit_prefix = f"exit:{server_id}:"
    for setting_key in SUBSCRIPTION_ORDER_SETTING_KEYS.values():
        raw_order = await get_system_setting(session, setting_key)
        if not raw_order:
            continue
        parsed_order = VlessSubscriptionService.parse_subscription_server_order(raw_order)
        filtered_order = [k for k in parsed_order if not k.startswith(order_exit_prefix)]
        if len(filtered_order) != len(parsed_order):
            await set_system_setting(
                session,
                setting_key,
                VlessSubscriptionService.serialize_subscription_server_order(filtered_order),
                updated_by=admin_id,
            )

    if deleted_role == "exit_node":
        await prune_exit_id_from_bi_presets(session, server_id, updated_by=admin_id)
        from services.server_status_service import prune_server_from_status_ui_config

        await prune_server_from_status_ui_config(session, server_id, updated_by=admin_id)

    from services.topology_sync_service import invalidate_pushed_topology_hash
    from services.workers.node_monitor import clear_server_monitor_state
    clear_server_monitor_state(server_id)
    invalidate_pushed_topology_hash(server_id)
    _invalidate_status_cache()
    _queue_topology_sync(session)
    await AuditService.log_action(
        session,
        admin_id=admin_id,
        action=AdminAuditAction.DELETE_SERVER,
        target_type="server",
        target_id=server_id,
        details={"name": deleted_name, "force": force},
    )
    return {"deleted_id": server_id, "name": deleted_name}


async def set_node_lifecycle(
    server_id: int,
    lifecycle_status: str,
    admin_telegram_id: int,
) -> dict[str, Any]:
    """Set node lifecycle_status to ACTIVE or DECOMMISSIONING and queue topology sync."""
    normalized = (lifecycle_status or "").strip().upper()
    allowed = {ServerLifecycleStatus.ACTIVE.value, ServerLifecycleStatus.DECOMMISSIONING.value}
    if normalized not in allowed:
        raise AdminNodeServiceError(
            f"Недопустимый lifecycle_status: {lifecycle_status!r}. Допустимые: ACTIVE, DECOMMISSIONING.",
            status_code=400,
        )

    async with session_scope() as session:
        server = await get_server_by_id(session, server_id, for_update=True)
        if server is None:
            raise AdminNodeServiceError("Node not found", status_code=404)

        if (
            normalized == ServerLifecycleStatus.ACTIVE.value
            and server.lifecycle_status != ServerLifecycleStatus.DECOMMISSIONING.value
            and (
                server.health_state == ServerHealthState.MANUAL_DISABLED
                or not server.is_active
            )
        ):
            raise AdminNodeServiceError(
                "Сначала включите сервер через переключатель активности.",
                status_code=400,
            )

        # Preserve active/manual-disabled state across lifecycle transitions; never silently re-enable.
        preserve_active = bool(
            server.is_active and server.health_state != ServerHealthState.MANUAL_DISABLED
        )
        update_kwargs: dict[str, Any] = {
            "lifecycle_status": normalized,
            "is_active": preserve_active,
        }
        if normalized == ServerLifecycleStatus.DECOMMISSIONING.value:
            role = get_server_role(server)
            if role != "ru_hub":
                raise AdminNodeServiceError(
                    "Плавный вывод (Drain) поддерживается только для ru_hub.",
                    status_code=400,
                )

        prev_lifecycle = server.lifecycle_status
        updated = await update_server(session, server, **update_kwargs)
        if (
            str(prev_lifecycle or "").upper() == ServerLifecycleStatus.DECOMMISSIONING.value
            and normalized == ServerLifecycleStatus.ACTIVE.value
            and updated.is_active
            and get_server_role(updated) == "ru_hub"
        ):
            from services.vless_subscription_service import VlessSubscriptionService
            from services.white_internet_service import WhiteInternetService

            sid = updated.id

            async def _sync_topology_then_ru(sid: int = sid) -> None:
                from services.topology_sync_service import sync_v2_topology_to_nodes_nonblocking

                try:
                    await sync_v2_topology_to_nodes_nonblocking()
                except Exception as exc:
                    logger.warning("Pre-provision v2 topology sync failed (%s); continuing.", exc)
                VlessSubscriptionService.sync_all_active_to_server_background(sid)
                WhiteInternetService.sync_all_active_to_server_background(sid)

            queue_post_commit_task(session, _sync_topology_then_ru)
        else:
            _queue_topology_sync(session)
        await AuditService.log_action(
            session,
            admin_id=admin_telegram_id,
            action=AdminAuditAction.EDIT_SERVER,
            target_type="server",
            target_id=updated.id,
            details={"lifecycle_status": normalized},
        )
        res = serialize_server_node(updated)
    _invalidate_status_cache()
    return res
