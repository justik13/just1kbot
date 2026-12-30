"""Automatic v2 topology orchestrator (SSOT = just1kbot -> PUT /v1/node/links)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import logging
import re
import socket
import uuid
from typing import Any
from urllib.parse import urlsplit

from config.constants import DEFAULT_BRIDGE_FP
from config.enums import ServerHealthState, ServerLifecycleStatus
from database.models import Server
from database.repositories.servers_repo import (
    extract_extra_int_id_set,
    get_all_servers,
    get_server_role,
    get_server_xray_api_url,
    is_v2_node_server,
    is_vless_capable_server,
    normalize_bridge_transport,
    resolve_effective_eu_bridge_config,
    resolve_relay_port,
)
from database.repositories.system_settings_repo import (
    get_system_setting,
    set_system_setting,
)
from services.xray_node_client import XrayNodeClient, _sanitize_url

logger = logging.getLogger(__name__)

_CODE_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
_ROUTE_UUID_NAMESPACE = uuid.UUID("7f3b9a10-5c2d-4e8a-9f1b-2d4c6e8a0b1c")
WI_SECRET_BASE_PATH_SETTING_KEY = "wi_secret_base_path"
_SECRET_BASE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/~-]+$")


def _normalize_wi_secret_base_path(value: Any) -> str | None:
    """Validate and normalize a shared White Internet XHTTP secret_base_path."""
    if not isinstance(value, str):
        return None
    clean = value.strip()
    if len(clean) > 1 and clean.endswith("/"):
        clean = clean.rstrip("/")
    if not clean.startswith("/") or len(clean) < 3:
        return None
    if not _SECRET_BASE_PATH_RE.fullmatch(clean):
        return None
    if ".." in clean or "//" in clean or "/./" in clean:
        return None
    if clean in ("/sub", "/std") or clean.startswith(("/sub/", "/std/")):
        return None
    return clean


def _select_initial_wi_secret_base_path(servers: list[Server]) -> str:
    """Pick an existing ru_hub secret_base_path (preferring active CDN nodes) or generate one."""
    ru_candidates: list[tuple[tuple[int, int, int], str]] = []
    for srv in servers:
        if get_server_role(srv) != "ru_hub":
            continue
        extra = srv.extra_data if isinstance(srv.extra_data, dict) else {}
        norm = _normalize_wi_secret_base_path(extra.get("secret_base_path"))
        if not norm:
            continue
        priority = (
            0 if srv.is_active else 1,
            0 if bool(extra.get("cdn_turboflare") or extra.get("cdn_domain")) else 1,
            srv.id,
        )
        ru_candidates.append((priority, norm))
    if ru_candidates:
        ru_candidates.sort(key=lambda item: item[0])
        return ru_candidates[0][1]
    return f"/assets_{uuid.uuid4().hex[:16]}"
_topology_sync_lock: asyncio.Lock | None = None
_topology_sync_lock_loop: asyncio.AbstractEventLoop | None = None
_topology_sync_running: bool = False
_resync_requested: bool = False
_resync_force_all: bool = False
_sync_req_seq: int = 0
_sync_completed_seq: int = 0
_last_topology_sync_results: dict[int, bool] = {}
_topology_retry_needed: bool = False
_last_pushed_payload_hashes: dict[int, tuple[str | None, str]] = {}


def is_topology_retry_pending() -> bool:
    """Return True if the last nonblocking topology sync had failed nodes or raised."""
    return _topology_retry_needed


def clear_topology_push_cache() -> None:
    """Reset in-memory per-node last pushed topology payload hashes."""
    _last_pushed_payload_hashes.clear()


def invalidate_pushed_topology_hash(server_id: int) -> None:
    """Drop cached payload hash for a single node so the next sync re-pushes links.json."""
    _last_pushed_payload_hashes.pop(server_id, None)


def _hash_topology_payload(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _get_topology_sync_lock() -> asyncio.Lock:
    global _topology_sync_lock, _topology_sync_lock_loop
    global _topology_sync_running, _resync_requested, _resync_force_all, _sync_req_seq, _sync_completed_seq, _last_topology_sync_results, _topology_retry_needed
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if _topology_sync_lock is None or _topology_sync_lock_loop is not current_loop:
        _topology_sync_lock = asyncio.Lock()
        _topology_sync_lock_loop = current_loop
        _topology_sync_running = False
        _resync_requested = False
        _resync_force_all = False
        _sync_req_seq = 0
        _sync_completed_seq = 0
        _last_topology_sync_results = {}
        _topology_retry_needed = False
        _last_pushed_payload_hashes.clear()
    return _topology_sync_lock


def _format_bridge_code(loc_code: str, eu_id: int) -> str:
    suffix = f"-eu{eu_id}"
    max_loc_len = max(0, 32 - len(suffix))
    return f"{loc_code[:max_loc_len]}{suffix}"[:32]


def _clean_code(raw: Any, fallback: str) -> str:
    val = _CODE_CLEAN_RE.sub("", str(raw or "").strip().lower())
    return val[:32] if val else fallback


def _extract_ipv4(server: Server) -> str | None:
    extra = server.extra_data if isinstance(server.extra_data, dict) else {}
    candidates = [extra.get("ip")]
    if server.api_url:
        with contextlib.suppress(Exception):
            candidates.append(urlsplit(server.api_url).hostname)
    for raw in candidates:
        cand = str(raw or "").strip()
        if not cand:
            continue
        try:
            ip_obj = ipaddress.ip_address(cand)
            if ip_obj.version == 4:
                return cand
        except ValueError:
            pass
    return None


async def _extract_ipv4_async(server: Server) -> str | None:
    ip = _extract_ipv4(server)
    if ip:
        return ip
    if server.api_url:
        try:
            cand = str(urlsplit(server.api_url).hostname or "").strip()
            if cand:
                resolved = await asyncio.to_thread(socket.gethostbyname, cand)
                if resolved:
                    return resolved
        except Exception as exc:
            logger.debug("DNS resolution failed for server %s: %s", getattr(server, "id", "?"), exc)
    return None


def _extract_domain(server: Server) -> str | None:
    extra = server.extra_data if isinstance(server.extra_data, dict) else {}
    dom = str(extra.get("domain") or "").strip().lower().rstrip(".")
    if dom and "." in dom:
        return dom
    if server.api_url:
        try:
            host = str(urlsplit(server.api_url).hostname or "").strip().lower().rstrip(".")
            if host and "." in host:
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    return host
        except Exception:
            pass
    return None


def _extract_bridge_uuid(server: Server) -> str | None:
    extra = server.extra_data if isinstance(server.extra_data, dict) else {}
    raw = str(extra.get("bridge_uuid") or "").strip()
    if not raw:
        return None
    try:
        return str(uuid.UUID(raw)).lower()
    except ValueError:
        return None


def _resolve_eu_relay_port(eu_extra: dict[str, Any] | None) -> int:
    """Return validated EU hub relay port (1..65535), falling back to 443."""
    if isinstance(eu_extra, dict):
        return resolve_relay_port(eu_extra.get("relay_port"))
    return 443


def _resolve_eu_bridge_transport(
    eu_extra: dict[str, Any] | None,
    *,
    eu_id: int | None = None,
) -> tuple[str, str | None]:
    """Return (transport, xhttp_path), failing safe to ('vision', None) if path is missing/invalid."""
    if not isinstance(eu_extra, dict):
        return "vision", None
    raw_tr = normalize_bridge_transport(eu_extra.get("bridge_transport")) or "vision"
    _port, eff_tr, eff_xp, _fp = resolve_effective_eu_bridge_config(eu_extra)
    if raw_tr == "xhttp" and eff_tr != "xhttp":
        logger.warning(
            "EU hub %s has bridge_transport='xhttp' without valid bridge_xhttp_path; failing safe to 'vision'.",
            eu_id if eu_id is not None else "?",
        )
    return eff_tr, eff_xp


def _resolve_eu_bridge_fp(eu_extra: dict[str, Any] | None) -> str:
    """Return validated EU hub bridge uTLS fingerprint, defaulting to DEFAULT_BRIDGE_FP."""
    _port, _tr, _xp, fp = resolve_effective_eu_bridge_config(eu_extra)
    return fp


def _build_bridge_item(
    *,
    code: str,
    location_code: str,
    ip: str,
    port: int,
    sni: str,
    uuid_str: str,
    is_default: bool,
    transport: str,
    xhttp_path: str | None,
    fp: str,
    direction: str = "forward",
) -> dict[str, Any]:
    is_reverse = direction == "reverse"
    item: dict[str, Any] = {
        "code": code,
        "location_code": location_code,
        "ip": ip,
        "port": 443 if is_reverse else port,
        "sni": sni,
        "uuid": uuid_str,
        "is_default": is_default,
    }
    if is_reverse:
        item["direction"] = "reverse"
        return item
    if transport == "xhttp" and xhttp_path:
        item["transport"] = "xhttp"
        item["xhttp_path"] = xhttp_path
    if fp and fp != DEFAULT_BRIDGE_FP:
        item["fp"] = fp
    return item


def _deterministic_route_uuid(eu_hub_id: int, exit_node_id: int, eu_bridge_uuid: str) -> str:
    return str(
        uuid.uuid5(_ROUTE_UUID_NAMESPACE, f"{eu_hub_id}:{exit_node_id}:{eu_bridge_uuid}")
    ).lower()


def _deterministic_reverse_uuid(
    ru_hub_id: int, eu_hub_id: int, exit_node_id: int, eu_bridge_uuid: str
) -> str:
    return str(
        uuid.uuid5(
            _ROUTE_UUID_NAMESPACE,
            f"rev:{ru_hub_id}:{eu_hub_id}:{exit_node_id}:{eu_bridge_uuid}",
        )
    ).lower()


def ru_hub_supports_reverse(srv: Server) -> bool:
    """Return True if ru_hub hosts just1k-vless-direct (:443) required for VLESS Reverse."""
    extra = srv.extra_data if isinstance(srv.extra_data, dict) else {}
    mod_errors = extra.get("module_errors")
    if isinstance(mod_errors, dict) and "vless_tls" in mod_errors:
        return False
    modules = extra.get("modules")
    if isinstance(modules, dict) and "vless_tls" in modules:
        vless_mod = modules.get("vless_tls")
        return isinstance(vless_mod, dict) and bool(vless_mod.get("enabled"))
    return is_vless_capable_server(srv)


def _is_node_configured(srv: Server) -> bool:
    """Return True if server is an active v2 topology member regardless of transient health_state."""
    if not bool(srv.is_active):
        return False
    if not is_v2_node_server(srv):
        return False
    role = get_server_role(srv)
    allowed_lifecycle = (
        (None, ServerLifecycleStatus.ACTIVE, ServerLifecycleStatus.DECOMMISSIONING)
        if role == "ru_hub"
        else (None, ServerLifecycleStatus.ACTIVE)
    )
    return getattr(srv, "lifecycle_status", None) in allowed_lifecycle


def _is_node_eligible(srv: Server) -> bool:
    if not _is_node_configured(srv):
        return False
    return srv.health_state in (ServerHealthState.ONLINE, ServerHealthState.WAITING_CONFIRMATION)


def build_v2_topology_links(
    servers: list[Server],
    *,
    wi_secret_base_path: str | None = None,
    bi_presets_cfg: dict[str, Any] | None = None,
) -> dict[int, dict[str, Any]]:
    """Build per-node links.json payloads for all active v2 ru_hub, eu_hub, and exit_node servers."""
    resolved_wi_secret = _normalize_wi_secret_base_path(wi_secret_base_path)
    configured_ru: list[Server] = []
    configured_eu: list[Server] = []
    configured_exit: list[Server] = []

    for srv in sorted(servers, key=lambda s: int(s.id or 0)):
        if not _is_node_configured(srv):
            continue
        role = get_server_role(srv)
        if role == "ru_hub":
            configured_ru.append(srv)
        elif role == "eu_hub":
            configured_eu.append(srv)
        elif role == "exit_node":
            configured_exit.append(srv)

    active_ru = [s for s in configured_ru if _is_node_eligible(s)]
    # Keep all admin-configured eu_hubs and exit_nodes in links.json regardless of transient
    # bot-side health_state so a partial bot network partition never strips reachable exits/hubs.
    effective_eu = configured_eu
    effective_exit = configured_exit

    # UFW allowlists (allowed_ru_ips / allowed_hub_ips) and exit incoming_hubs must depend on
    # configured (admin-active) nodes rather than transient health_state, so a bot-side network
    # partition never locks a healthy ru_hub or eu_hub out of UFW.
    configured_eu_ips = [ip for ip in (_extract_ipv4(s) for s in configured_eu) if ip]
    valid_configured_eu: list[tuple[Server, str, str, str]] = []
    for eu in configured_eu:
        ip = _extract_ipv4(eu)
        dom = _extract_domain(eu)
        b_uid = _extract_bridge_uuid(eu)
        if ip and dom and b_uid:
            valid_configured_eu.append((eu, ip, dom, b_uid))

    valid_eu: list[tuple[Server, str, str, str]] = []
    for eu in effective_eu:
        ip = _extract_ipv4(eu)
        dom = _extract_domain(eu)
        b_uid = _extract_bridge_uuid(eu)
        if ip and dom and b_uid:
            valid_eu.append((eu, ip, dom, b_uid))

    valid_eu_ids = {eu.id for eu, _ip, _dom, _b_uid in valid_eu}
    valid_configured_eu_ids = {eu.id for eu, _ip, _dom, _b_uid in valid_configured_eu}

    def _effective_manual_blocked(
        rh_extra: dict[str, Any] | None,
        *,
        candidate_eu_ids: set[int] | None = None,
    ) -> set[int]:
        raw_manual = extract_extra_int_id_set(rh_extra, "manual_blocked_eu_ids")
        pool_ids = valid_eu_ids if candidate_eu_ids is None else candidate_eu_ids
        # Fail-safe: if every valid eu_hub is manually excluded, ignore manual mask rather than blackholing all traffic
        return raw_manual if (pool_ids - raw_manual) else set()

    valid_exit: list[tuple[Server, str, str, str, str]] = []
    for ex in effective_exit:
        ip = _extract_ipv4(ex)
        dom = _extract_domain(ex)
        b_uid = _extract_bridge_uuid(ex)
        ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
        loc_code = _clean_code(ex_extra.get("location_code"), f"exit{ex.id}")
        if ip and dom and b_uid:
            valid_exit.append((ex, ip, dom, b_uid, loc_code))

    payloads: dict[int, dict[str, Any]] = {}

    for ex, _ip, _dom, _b_uid, _loc_code in valid_exit:
        incoming_hubs = [
            {
                "code": f"eu{eu.id}",
                "uuid": eu_uid,
            }
            for eu, _eu_ip, _eu_dom, eu_uid in valid_configured_eu
        ]
        payloads[ex.id] = {
            "allowed_hub_ips": list(dict.fromkeys(configured_eu_ips)),
            "incoming_hubs": incoming_hubs,
        }

    def _effective_reverse_eu_ids(rh: Server) -> set[int]:
        if not ru_hub_supports_reverse(rh):
            return set()
        if not _extract_ipv4(rh) or not _extract_domain(rh):
            return set()
        rh_extra = rh.extra_data if isinstance(rh.extra_data, dict) else None
        return extract_extra_int_id_set(rh_extra, "reverse_eu_ids")

    def _partition_ru_eu_hubs(
        rh_extra: dict[str, Any] | None,
    ) -> tuple[list[tuple[Server, str, str, str]], list[tuple[Server, str, str, str]]]:
        blocked_ids = extract_extra_int_id_set(rh_extra, "blocked_eu_ids")
        manual_blocked_ids = _effective_manual_blocked(rh_extra)
        non_manual = [item for item in valid_eu if item[0].id not in manual_blocked_ids]
        available = [item for item in non_manual if item[0].id not in blocked_ids]
        if available:
            return available, [item for item in non_manual if item[0].id in blocked_ids]
        # Fail-safe: never leave ru_hub with zero bridges when all non-excluded eu_hubs are flagged
        return non_manual, []

    for eu, _eu_ip, _eu_dom, eu_uid in valid_eu:
        exit_specs = []
        routes_specs = []
        for idx, (ex, ex_ip, ex_dom, ex_uid, loc_code) in enumerate(valid_exit):
            exit_specs.append({
                "id": str(ex.id),
                "code": loc_code,
                "ip": ex_ip,
                "port": 443,
                "sni": ex_dom,
                "uuid": ex_uid,
                "is_default": idx == 0,
            })
            r_uid = _deterministic_route_uuid(eu.id, ex.id, eu_uid)
            routes_specs.append({
                "code": loc_code,
                "exit_id": str(ex.id),
                "ingress_uuid": r_uid,
                "route_user": f"route-{loc_code}@just1k",
                "exit_code": loc_code,
            })
        eu_extra = eu.extra_data if isinstance(eu.extra_data, dict) else None
        eu_bridge_fp = _resolve_eu_bridge_fp(eu_extra)
        eu_allowed_ru_ips: list[str] = []
        eu_reverse_targets: list[dict[str, Any]] = []
        for rh in configured_ru:
            rh_ip = _extract_ipv4(rh)
            if not rh_ip:
                continue
            rh_extra = rh.extra_data if isinstance(rh.extra_data, dict) else None
            effective_eu_block = (
                _effective_manual_blocked(rh_extra, candidate_eu_ids=valid_configured_eu_ids)
                & _effective_manual_blocked(rh_extra)
            )
            if eu.id in effective_eu_block:
                continue
            if eu.id in _effective_reverse_eu_ids(rh):
                rh_dom = _extract_domain(rh)
                if rh_dom:
                    rh_routed_eu, rh_excluded_eu = _partition_ru_eu_hubs(rh_extra)
                    routed_ids = {item[0].id for item in rh_routed_eu}
                    excluded_ids = {item[0].id for item in rh_excluded_eu}
                    if eu.id in excluded_ids:
                        rev_exits = valid_exit[:2]
                    elif eu.id in routed_ids:
                        rev_exits = [
                            item
                            for item in valid_exit
                            if (
                                (item[0].extra_data if isinstance(item[0].extra_data, dict) else {}).get("in_standard") is not False
                                or bool((item[0].extra_data if isinstance(item[0].extra_data, dict) else {}).get("in_white_internet", False))
                            )
                        ]
                    else:
                        rev_exits = []
                    for ex, _ex_ip, _ex_dom, _ex_uid, loc_code in rev_exits:
                        rev_uid = _deterministic_reverse_uuid(rh.id, eu.id, ex.id, eu_uid)
                        rt_item: dict[str, Any] = {
                            "code": f"ru{rh.id}-{loc_code}"[:48],
                            "ip": rh_ip,
                            "port": 443,
                            "sni": rh_dom,
                            "uuid": rev_uid,
                            "exit_id": str(ex.id),
                            "exit_code": loc_code,
                        }
                        if eu_bridge_fp and eu_bridge_fp != DEFAULT_BRIDGE_FP:
                            rt_item["fp"] = eu_bridge_fp
                        eu_reverse_targets.append(rt_item)
                    continue
            eu_allowed_ru_ips.append(rh_ip)
        eu_payload: dict[str, Any] = {
            "allowed_ru_ips": list(dict.fromkeys(eu_allowed_ru_ips)),
            "exit_nodes": exit_specs,
            "routes": routes_specs,
        }
        if eu_reverse_targets:
            eu_payload["reverse_targets"] = eu_reverse_targets
        payloads[eu.id] = eu_payload

    for rh in active_ru:
        std_bridges: list[dict[str, Any]] = []
        bi_bridges: list[dict[str, Any]] = []
        bi_locations: list[dict[str, str]] = []
        probe_bridges: list[dict[str, Any]] = []
        seen_bi_locs: set[str] = set()

        rh_extra = rh.extra_data if isinstance(rh.extra_data, dict) else {}
        reverse_eu_ids = _effective_reverse_eu_ids(rh)
        routed_eu, excluded_eu = _partition_ru_eu_hubs(rh_extra)

        multi_eu = len(routed_eu) > 1
        for eu, eu_ip, eu_dom, eu_uid in routed_eu:
            eu_extra = eu.extra_data if isinstance(eu.extra_data, dict) else None
            eu_relay_port = _resolve_eu_relay_port(eu_extra)
            eu_transport, eu_xhttp_path = _resolve_eu_bridge_transport(eu_extra, eu_id=eu.id)
            eu_bridge_fp = _resolve_eu_bridge_fp(eu_extra)
            is_reverse = eu.id in reverse_eu_ids
            bridge_dir = "reverse" if is_reverse else "forward"
            for ex, _ex_ip, _ex_dom, _ex_uid, loc_code in valid_exit:
                ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
                r_uid = (
                    _deterministic_reverse_uuid(rh.id, eu.id, ex.id, eu_uid)
                    if is_reverse
                    else _deterministic_route_uuid(eu.id, ex.id, eu_uid)
                )
                bridge_id = _format_bridge_code(loc_code, eu.id) if multi_eu else loc_code[:32]
                if ex_extra.get("in_standard") is not False:
                    std_bridges.append(
                        _build_bridge_item(
                            code=bridge_id,
                            location_code=loc_code,
                            ip=eu_ip,
                            port=eu_relay_port,
                            sni=eu_dom,
                            uuid_str=r_uid,
                            is_default=len(std_bridges) == 0,
                            transport=eu_transport,
                            xhttp_path=eu_xhttp_path,
                            fp=eu_bridge_fp,
                            direction=bridge_dir,
                        )
                    )
                if bool(ex_extra.get("in_white_internet", False)):
                    bi_bridges.append(
                        _build_bridge_item(
                            code=bridge_id,
                            location_code=loc_code,
                            ip=eu_ip,
                            port=eu_relay_port,
                            sni=eu_dom,
                            uuid_str=r_uid,
                            is_default=len(bi_bridges) == 0,
                            transport=eu_transport,
                            xhttp_path=eu_xhttp_path,
                            fp=eu_bridge_fp,
                            direction=bridge_dir,
                        )
                    )
                    if loc_code not in seen_bi_locs:
                        seen_bi_locs.add(loc_code)
                        bi_locations.append({"code": loc_code, "bridge_code": loc_code})

        if excluded_eu and valid_exit:
            probe_exits = valid_exit[:2]
            for eu, eu_ip, eu_dom, eu_uid in excluded_eu:
                eu_extra = eu.extra_data if isinstance(eu.extra_data, dict) else None
                eu_relay_port = _resolve_eu_relay_port(eu_extra)
                eu_transport, eu_xhttp_path = _resolve_eu_bridge_transport(eu_extra, eu_id=eu.id)
                eu_bridge_fp = _resolve_eu_bridge_fp(eu_extra)
                is_reverse = eu.id in reverse_eu_ids
                bridge_dir = "reverse" if is_reverse else "forward"
                for p_ex, _pip, _pdom, _puid, p_loc in probe_exits:
                    r_uid = (
                        _deterministic_reverse_uuid(rh.id, eu.id, p_ex.id, eu_uid)
                        if is_reverse
                        else _deterministic_route_uuid(eu.id, p_ex.id, eu_uid)
                    )
                    probe_bridges.append(
                        _build_bridge_item(
                            code=_format_bridge_code(p_loc, eu.id),
                            location_code=p_loc,
                            ip=eu_ip,
                            port=eu_relay_port,
                            sni=eu_dom,
                            uuid_str=r_uid,
                            is_default=False,
                            transport=eu_transport,
                            xhttp_path=eu_xhttp_path,
                            fp=eu_bridge_fp,
                            direction=bridge_dir,
                        )
                    )

        bi_exit_id_to_code: dict[int, str] = {}
        for ex, _ex_ip, _ex_dom, _ex_uid, loc_code in valid_exit:
            ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
            if bool(ex_extra.get("in_white_internet", False)):
                bi_exit_id_to_code[int(ex.id)] = loc_code

        preset_pools: list[dict[str, Any]] = []
        if isinstance(bi_presets_cfg, dict) and bi_presets_cfg.get("enabled") and bi_exit_id_to_code:
            raw_cards = bi_presets_cfg.get("cards") if isinstance(bi_presets_cfg.get("cards"), list) else []
            all_bi_exit_ids = set(bi_exit_id_to_code.keys())
            for card in raw_cards:
                if not isinstance(card, dict) or not card.get("enabled"):
                    continue
                slot = str(card.get("slot") or "").strip().lower()
                if slot not in ("primary", "backup", "backup2"):
                    continue
                raw_eids = card.get("exit_ids")
                if not isinstance(raw_eids, list) or not raw_eids:
                    continue
                matched_ids = [
                    eid for eid in dict.fromkeys(raw_eids)
                    if isinstance(eid, int) and not isinstance(eid, bool) and eid in all_bi_exit_ids
                ]
                # Only strict subsets of 2+ exits need a dedicated inbound/balancer;
                # all -> /default, single -> /default/exitXX, 0 -> fail-safe /default.
                if 2 <= len(matched_ids) < len(all_bi_exit_ids):
                    preset_pools.append({
                        "slot": slot,
                        "exit_codes": [bi_exit_id_to_code[eid] for eid in sorted(matched_ids)],
                    })

        bi_section: dict[str, Any] = {
            "bridges": bi_bridges,
            "locations": bi_locations,
        }
        if preset_pools:
            bi_section["preset_pools"] = preset_pools
        if resolved_wi_secret:
            bi_section["secret_base_path"] = resolved_wi_secret

        rh_payload: dict[str, Any] = {
            "standard": {
                "bridges": std_bridges,
            },
            "bi": bi_section,
        }
        if probe_bridges:
            rh_payload["probe_bridges"] = probe_bridges
        payloads[rh.id] = rh_payload

    return payloads


async def push_v2_topology_links(
    servers: list[Server],
    *,
    wi_secret_base_path: str | None = None,
    bi_presets_cfg: dict[str, Any] | None = None,
    only_changed: bool = False,
) -> dict[int, bool]:
    """Compute and push v2 links.json to all eligible v2 nodes without holding a DB session.

    When ``only_changed=True``, nodes whose canonical payload hash and ``xray_instance_epoch``
    match the last successfully pushed snapshot are skipped to avoid unnecessary Xray restarts.
    """
    for srv in servers:
        if _is_node_configured(srv) and not _extract_ipv4(srv):
            ip_res = await _extract_ipv4_async(srv)
            if ip_res:
                extra = dict(srv.extra_data or {})
                extra["ip"] = ip_res
                srv.extra_data = extra
    payloads = build_v2_topology_links(
        servers,
        wi_secret_base_path=wi_secret_base_path,
        bi_presets_cfg=bi_presets_cfg,
    )

    targets: list[tuple[int, str, str, dict[str, Any], str | None, str]] = []
    for srv in servers:
        if not srv.is_active or srv.health_state != ServerHealthState.ONLINE:
            continue
        if not is_v2_node_server(srv):
            continue
        role = get_server_role(srv)
        allowed_lifecycle = (
            (None, ServerLifecycleStatus.ACTIVE, ServerLifecycleStatus.DECOMMISSIONING)
            if role == "ru_hub"
            else (None, ServerLifecycleStatus.ACTIVE)
        )
        if getattr(srv, "lifecycle_status", None) not in allowed_lifecycle:
            continue
        payload = payloads.get(srv.id)
        if not payload:
            logger.warning(
                "Skipping topology push for active node %s (%s): missing required topology metadata",
                srv.id,
                srv.name,
            )
            continue
        payload_hash = _hash_topology_payload(payload)
        srv_epoch = getattr(srv, "xray_instance_epoch", None)
        if only_changed and _last_pushed_payload_hashes.get(srv.id) == (srv_epoch, payload_hash):
            continue
        api_url = get_server_xray_api_url(srv)
        if api_url and srv.api_key:
            targets.append((srv.id, api_url, srv.api_key, payload, srv_epoch, payload_hash))

    if not targets:
        return {}

    async def _push_one(
        srv_id: int,
        api_url: str,
        api_key: str,
        payload: dict[str, Any],
        srv_epoch: str | None,
        payload_hash: str,
    ) -> tuple[int, bool]:
        try:
            async with XrayNodeClient(timeout=10.0) as client:
                ok, _data, err = await client.update_node_links(api_url, api_key, payload)
                if ok:
                    _last_pushed_payload_hashes[srv_id] = (srv_epoch, payload_hash)
                else:
                    logger.warning("Topology links sync failed for node %s (%s): %s", srv_id, _sanitize_url(api_url), err)
                return srv_id, ok
        except Exception as exc:
            logger.warning("Topology links sync error for node %s (%s): %s", srv_id, _sanitize_url(api_url), exc)
            return srv_id, False

    results = await asyncio.gather(
        *(_push_one(sid, url, key, pl, ep, ph) for sid, url, key, pl, ep, ph in targets)
    )
    return dict(results)


async def sync_v2_topology_to_nodes_nonblocking(*, only_changed: bool = False) -> dict[int, bool]:
    """Read servers in a short session and push v2 links.json outside any DB transaction."""
    global _topology_sync_running, _resync_requested, _resync_force_all, _sync_req_seq, _sync_completed_seq, _last_topology_sync_results, _topology_retry_needed
    from database.connection import session_scope

    lock = _get_topology_sync_lock()
    _sync_req_seq += 1
    my_seq = _sync_req_seq
    if not only_changed:
        _resync_force_all = True
    if _topology_sync_running or lock.locked():
        _resync_requested = True

    async with lock:
        if _sync_completed_seq >= my_seq and not _resync_requested:
            return dict(_last_topology_sync_results)
        _topology_sync_running = True
        try:
            while True:
                _resync_requested = False
                eff_only_changed = only_changed and not _resync_force_all
                _resync_force_all = False
                target_seq = _sync_req_seq
                async with session_scope() as session:
                    from services.subscription_ui_config import load_bi_presets_config

                    servers = list(await get_all_servers(session))
                    wi_secret_base_path = _normalize_wi_secret_base_path(
                        await get_system_setting(session, WI_SECRET_BASE_PATH_SETTING_KEY)
                    )
                    if wi_secret_base_path is None:
                        wi_secret_base_path = _select_initial_wi_secret_base_path(servers)
                        await set_system_setting(
                            session,
                            WI_SECRET_BASE_PATH_SETTING_KEY,
                            wi_secret_base_path,
                        )
                    bi_presets_cfg = await load_bi_presets_config(session)
                results = await push_v2_topology_links(
                    servers,
                    wi_secret_base_path=wi_secret_base_path,
                    bi_presets_cfg=bi_presets_cfg,
                    only_changed=eff_only_changed,
                )
                _last_topology_sync_results = dict(results)
                _topology_retry_needed = any(not ok for ok in results.values())
                _sync_completed_seq = target_seq
                if not _resync_requested:
                    return results
        except Exception:
            _topology_retry_needed = True
            raise
        finally:
            _topology_sync_running = False
