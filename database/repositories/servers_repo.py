from datetime import datetime
from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

import re

from config.constants import (
    DEFAULT_BRIDGE_FP,
    DEFAULT_BRIDGE_TRANSPORT,
    VALID_BRIDGE_FPS,
    VALID_BRIDGE_TRANSPORTS,
    VLESS_PROTOCOL,
    WHITE_INTERNET_CAPABILITY,
)
from config.enums import ServerHealthState, ServerLifecycleStatus
from database.models import Server

V2_NODE_ROLES = ("ru_hub", "eu_hub", "exit_node")


def extract_reported_v2_role(payload: dict | None) -> str | None:
    """Return a normalized v2 node role from a node telemetry payload, or None."""
    if not isinstance(payload, dict):
        return None
    role = str(payload.get("role") or "").strip().lower()
    return role if role in V2_NODE_ROLES else None


def get_server_role(server) -> str | None:
    """Extract normalized v2 node role from Server.role / extra_data / capabilities."""
    if not server:
        return None
    direct_role = getattr(server, "role", None)
    if isinstance(direct_role, str):
        direct_role = direct_role.strip().lower()
        if direct_role in V2_NODE_ROLES:
            return direct_role
    extra = getattr(server, "extra_data", None)
    if isinstance(extra, dict):
        role = str(extra.get("role") or "").strip().lower()
        if role in V2_NODE_ROLES:
            return role
    caps = getattr(server, "capabilities", None) or []
    if isinstance(caps, (list, tuple, set)):
        for role in V2_NODE_ROLES:
            if role in caps:
                return role
        if "bridge_hub" in caps:
            return "eu_hub"
    return None


def is_v2_node_server(server) -> bool:
    """Return True if server has an identified v2 modular role."""
    return get_server_role(server) in V2_NODE_ROLES


def is_vless_capable_server(server) -> bool:
    """Whether a server can serve direct VLESS TLS clients.

    True if 'vless' or 'xray_vless' capability is present, or protocol is 'vless'.
    """
    if not server:
        return False
    caps = getattr(server, "capabilities", None) or []
    if not isinstance(caps, (list, tuple, set)):
        caps = []
    raw_proto = getattr(server, "protocol", None)
    proto = raw_proto.strip().lower() if isinstance(raw_proto, str) else ""
    return "vless" in caps or "xray_vless" in caps or proto == VLESS_PROTOCOL


def is_vless_sync_target_server(server) -> bool:
    """Whether a server hosts individual user VLESS client credentials.

    In v2 topology, end-user VLESS credentials are authenticated strictly on ru_hub
    (where TLS is terminated and SNI routes are matched).
    eu_hub and exit_node communicate strictly over shared inter-hub bridge UUIDs
    and never host individual user credentials.
    """
    if not server:
        return False
    return get_server_role(server) == "ru_hub" and is_vless_capable_server(server)


def get_server_xray_api_url(server) -> str | None:
    """Return explicit Xray API URL for the server."""
    extra = getattr(server, "extra_data", None) if isinstance(getattr(server, "extra_data", None), dict) else {}
    return extra.get("xray_api_url") or getattr(server, "api_url", None)


def is_eu_hub_enabled(server) -> bool:
    """Return True if server is an active eu_hub in ACTIVE (or unset) lifecycle state."""
    if not server or not bool(getattr(server, "is_active", False)):
        return False
    if get_server_role(server) != "eu_hub":
        return False
    return getattr(server, "lifecycle_status", None) in (None, ServerLifecycleStatus.ACTIVE)


def extract_extra_int_id_set(extra: dict | None, key: str) -> set[int]:
    """Return validated set of positive integer server IDs from an extra_data list field."""
    if not isinstance(extra, dict):
        return set()
    result: set[int] = set()
    for raw_id in extra.get(key) or []:
        if isinstance(raw_id, bool):
            continue
        try:
            val = int(raw_id)
        except (TypeError, ValueError):
            continue
        if val > 0:
            result.add(val)
    return result


def prune_ru_hub_bridge_state(
    extra: dict,
    eu_ids: set[int],
    *,
    include_manual: bool = False,
) -> bool:
    """Remove target EU hub IDs from bridge block lists and health state in extra_data."""
    if not isinstance(extra, dict) or not eu_ids:
        return False
    changed = False
    list_keys = (
        ("blocked_eu_ids", "manual_blocked_eu_ids", "reverse_eu_ids")
        if include_manual
        else ("blocked_eu_ids",)
    )
    for list_key in list_keys:
        raw_list = extra.get(list_key)
        if not isinstance(raw_list, list):
            continue
        kept = sorted(extract_extra_int_id_set(extra, list_key) - eu_ids)
        if kept != raw_list:
            if kept:
                extra[list_key] = kept
            else:
                extra.pop(list_key, None)
            changed = True

    bhs = extra.get("bridge_health_state")
    if isinstance(bhs, dict):
        eu_keys = {str(eid) for eid in eu_ids}
        cleaned_bhs = {k: v for k, v in bhs.items() if k not in eu_keys}
        if len(cleaned_bhs) != len(bhs):
            if cleaned_bhs:
                extra["bridge_health_state"] = cleaned_bhs
            else:
                extra.pop("bridge_health_state", None)
            changed = True
    return changed


def _ensure_default_bridge_flag(items: list) -> None:
    """Keep at least one bridge marked is_default=True after pruning a non-empty bridges list."""
    if not items:
        return
    if any(isinstance(item, dict) and item.get("is_default") is True for item in items):
        return
    if isinstance(items[0], dict):
        first = dict(items[0])
        first["is_default"] = True
        items[0] = first


def prune_ru_hub_exit_links(extra: dict, location_code: str) -> bool:
    """Remove deleted exit_node entries for location_code from cached extra_data['links']."""
    if not isinstance(extra, dict):
        return False
    lc = str(location_code or "").strip().lower()
    if not lc:
        return False
    raw_links = extra.get("links")
    if not isinstance(raw_links, dict):
        return False

    eu_prefix = f"{lc}-eu"

    def _matches_exit(item: object) -> bool:
        if not isinstance(item, dict):
            return False
        item_lc = str(item.get("location_code") or "").strip().lower()
        if item_lc:
            return item_lc == lc
        item_code = str(item.get("code") or "").strip().lower()
        item_bridge_code = str(item.get("bridge_code") or "").strip().lower()
        if item_code == lc or item_bridge_code == lc:
            return True
        if item_code.startswith(eu_prefix):
            return item_code[len(eu_prefix) :].isdigit()
        return False

    changed = False
    new_links = dict(raw_links)
    for section_key in ("standard", "bi"):
        raw_section = raw_links.get(section_key)
        if not isinstance(raw_section, dict):
            continue
        section_changed = False
        new_section = dict(raw_section)
        for list_key in ("bridges", "locations"):
            items = raw_section.get(list_key)
            if not isinstance(items, list):
                continue
            kept = [item for item in items if not _matches_exit(item)]
            if len(kept) != len(items):
                if list_key == "bridges":
                    _ensure_default_bridge_flag(kept)
                new_section[list_key] = kept
                section_changed = True
        if section_key == "bi" and isinstance(raw_section.get("preset_pools"), list):
            raw_pools = raw_section["preset_pools"]
            kept_pools: list = []
            pools_changed = False
            for pool in raw_pools:
                if not isinstance(pool, dict) or not isinstance(pool.get("exit_codes"), list):
                    kept_pools.append(pool)
                    continue
                old_codes = pool["exit_codes"]
                new_codes = [c for c in old_codes if str(c or "").strip().lower() != lc]
                if len(new_codes) != len(old_codes):
                    pools_changed = True
                    if len(new_codes) >= 2:
                        cloned_pool = dict(pool)
                        cloned_pool["exit_codes"] = new_codes
                        kept_pools.append(cloned_pool)
                else:
                    kept_pools.append(pool)
            if pools_changed:
                if kept_pools:
                    new_section["preset_pools"] = kept_pools
                else:
                    new_section.pop("preset_pools", None)
                section_changed = True
        if section_changed:
            new_links[section_key] = new_section
            changed = True

    raw_probes = raw_links.get("probe_bridges")
    if isinstance(raw_probes, list):
        kept_probes = [item for item in raw_probes if not _matches_exit(item)]
        if len(kept_probes) != len(raw_probes):
            if kept_probes:
                new_links["probe_bridges"] = kept_probes
            else:
                new_links.pop("probe_bridges", None)
            changed = True

    if changed:
        extra["links"] = new_links
    return changed


def prune_ru_hub_eu_links(
    extra: dict,
    eu_id: int,
    *,
    eu_ip: str = "",
    eu_domain: str = "",
) -> bool:
    """Remove deleted eu_hub bridge entries from cached extra_data['links']."""
    if not isinstance(extra, dict) or not isinstance(eu_id, int) or isinstance(eu_id, bool) or eu_id <= 0:
        return False
    raw_links = extra.get("links")
    if not isinstance(raw_links, dict):
        return False

    eu_suffix = f"-eu{eu_id}"
    norm_ip = str(eu_ip or "").strip().lower()
    norm_dom = str(eu_domain or "").strip().lower()

    def _matches_eu(item: object) -> bool:
        if not isinstance(item, dict):
            return False
        item_code = str(item.get("code") or "").strip().lower()
        if item_code.endswith(eu_suffix):
            return True
        if norm_ip and str(item.get("ip") or "").strip().lower() == norm_ip:
            return True
        if norm_dom and str(item.get("sni") or "").strip().lower() == norm_dom:
            return True
        return False

    changed = False
    new_links = dict(raw_links)
    for section_key in ("standard", "bi"):
        raw_section = raw_links.get(section_key)
        if not isinstance(raw_section, dict):
            continue
        items = raw_section.get("bridges")
        if not isinstance(items, list):
            continue
        kept = [item for item in items if not _matches_eu(item)]
        if len(kept) != len(items):
            _ensure_default_bridge_flag(kept)
            new_section = dict(raw_section)
            new_section["bridges"] = kept
            if section_key == "bi" and not kept:
                if isinstance(new_section.get("locations"), list) and new_section["locations"]:
                    new_section["locations"] = []
                new_section.pop("preset_pools", None)
            new_links[section_key] = new_section
            changed = True

    raw_probes = raw_links.get("probe_bridges")
    if isinstance(raw_probes, list):
        kept_probes = [item for item in raw_probes if not _matches_eu(item)]
        if len(kept_probes) != len(raw_probes):
            if kept_probes:
                new_links["probe_bridges"] = kept_probes
            else:
                new_links.pop("probe_bridges", None)
            changed = True

    if changed:
        extra["links"] = new_links
    return changed


_ALLOWED_CAPS_BY_ROLE: dict[str, set[str]] = {
    "ru_hub": {"ru_hub", "vless", "xray_vless", WHITE_INTERNET_CAPABILITY},
    "eu_hub": {"eu_hub", "bridge_hub"},
    "exit_node": {"exit_node"},
}


def has_caps_telemetry(payload: dict | None) -> bool:
    """Return True when a node telemetry payload contains non-empty capability/service/module data."""
    if not isinstance(payload, dict):
        return False
    return any(bool(payload.get(k)) for k in ("capabilities", "services", "modules"))


def derive_v2_capabilities(
    status_data: dict | None = None,
    health_data: dict | None = None,
    *,
    role: str | None = None,
) -> list[str]:
    """Derive canonical Server.capabilities list from v2 node /status and /health responses."""
    caps: list[str] = []

    status_d = status_data if isinstance(status_data, dict) else {}
    health_d = health_data if isinstance(health_data, dict) else {}
    resolved_role = (
        str(role or "").strip().lower()
        or str(status_d.get("role") or "").strip().lower()
        or str(health_d.get("role") or "").strip().lower()
    )
    allowed_for_role = _ALLOWED_CAPS_BY_ROLE.get(resolved_role)
    if allowed_for_role is None:
        return []

    def _add(cap: str) -> None:
        if not cap or cap in caps:
            return
        if cap not in allowed_for_role:
            return
        caps.append(cap)

    if resolved_role in V2_NODE_ROLES:
        _add(resolved_role)

    for raw_cap in (health_d.get("capabilities") or []):
        if isinstance(raw_cap, str) and raw_cap.strip():
            _add(raw_cap.strip().lower())

    for svc in (health_d.get("services") or []):
        if isinstance(svc, str) and svc.strip():
            s = svc.strip().lower()
            _add(s)
            if s == "vless":
                _add("xray_vless")

    modules = status_d.get("modules") or health_d.get("modules") or {}
    if isinstance(modules, dict):
        vless_mod = modules.get("vless_tls")
        if isinstance(vless_mod, dict) and vless_mod.get("enabled"):
            _add("vless")
            _add("xray_vless")
        xhttp_mod = modules.get("vless_xhttp")
        has_cdn_mod = any(
            str(mod_name).startswith("cdn_") and isinstance(mod_cfg, dict) and mod_cfg.get("enabled")
            for mod_name, mod_cfg in modules.items()
        )
        if isinstance(xhttp_mod, dict) and xhttp_mod.get("enabled") and has_cdn_mod:
            _add(WHITE_INTERNET_CAPABILITY)

    if resolved_role == "eu_hub":
        _add("bridge_hub")
    elif resolved_role == "exit_node":
        _add("exit_node")

    return caps


_SAFE_BRIDGE_XHTTP_PATH_RE = re.compile(r"^/[A-Za-z0-9._/~-]+$")


def normalize_bridge_transport(val: object) -> str | None:
    """Return validated EU hub bridge transport ('vision' | 'xhttp') or None."""
    if not isinstance(val, str):
        return None
    clean = val.strip().lower()
    return clean if clean in VALID_BRIDGE_TRANSPORTS else None


def normalize_bridge_fp(val: object) -> str | None:
    """Return validated EU hub bridge uTLS fingerprint or None."""
    if not isinstance(val, str):
        return None
    clean = val.strip().lower()
    return clean if clean in VALID_BRIDGE_FPS else None


def normalize_bridge_xhttp_path(val: object) -> str | None:
    """Return validated EU hub bridge XHTTP path or None."""
    if not isinstance(val, str):
        return None
    clean = val.strip().rstrip("/")
    if (
        len(clean) < 3
        or len(clean) > 128
        or not clean.startswith("/")
        or ".." in clean
        or "//" in clean
        or any(ch.isspace() for ch in clean)
        or clean in ("/.", "/sub", "/std", "/none")
        or "/./" in clean
        or clean.endswith("/.")
        or clean.startswith(("/sub/", "/std/"))
        or not _SAFE_BRIDGE_XHTTP_PATH_RE.fullmatch(clean)
    ):
        return None
    return clean


def resolve_relay_port(val: object) -> int:
    """Parse and validate EU hub relay_port (1..65535), falling back to 443."""
    if val is not None and not isinstance(val, bool):
        try:
            port = int(str(val).strip())
            if 1 <= port <= 65535:
                return port
        except (TypeError, ValueError):
            pass
    return 443


def resolve_bridge_transport_or_default(val: object) -> str:
    return normalize_bridge_transport(val) or DEFAULT_BRIDGE_TRANSPORT


def resolve_bridge_fp_or_default(val: object) -> str:
    return normalize_bridge_fp(val) or DEFAULT_BRIDGE_FP


def resolve_effective_eu_bridge_config(
    extra: dict | None,
) -> tuple[int, str, str | None, str]:
    """Return effective (relay_port, transport, xhttp_path, bridge_fp) with fail-safe to 'vision'."""
    d = extra if isinstance(extra, dict) else {}
    port = resolve_relay_port(d.get("relay_port"))
    fp = resolve_bridge_fp_or_default(d.get("bridge_fp"))
    tr = resolve_bridge_transport_or_default(d.get("bridge_transport"))
    if tr != "xhttp":
        return port, "vision", None, fp
    xp = normalize_bridge_xhttp_path(d.get("bridge_xhttp_path"))
    if not xp:
        return port, "vision", None, fp
    return port, "xhttp", xp, fp


def merge_v2_extra_data(
    existing_extra: dict | None,
    status_data: dict | None = None,
    health_data: dict | None = None,
) -> dict:
    """Merge v2 auto-discovery metadata into Server.extra_data cleanly without losing monitor state."""
    merged = dict(existing_extra) if isinstance(existing_extra, dict) else {}
    status_d = status_data if isinstance(status_data, dict) else {}
    health_d = health_data if isinstance(health_data, dict) else {}

    def _pick(key: str, default=None):
        val = status_d.get(key)
        if val is None:
            val = health_d.get(key)
        return default if val is None else val

    role = str(_pick("role", merged.get("role") or "unconfigured")).strip().lower()
    merged["role"] = role
    for key in (
        "country_code",
        "domain",
        "cdn_domain",
        "cdn_domains",
        "sub_path_prefix",
        "secret_base_path",
        "bridge_uuid",
        "modules",
        "module_errors",
        "xhttp_locations",
        "inbounds",
        "disk_usage",
        "last_apply",
        "ssl_cert",
    ):
        val = _pick(key)
        if val is not None:
            merged[key] = val
        elif key in ("last_apply", "ssl_cert") and (key in status_d or key in health_d):
            merged.pop(key, None)

    raw_loc_code = _pick("location_code")
    if isinstance(raw_loc_code, str) and raw_loc_code.strip():
        clean_loc = re.sub(r"[^a-z0-9_-]+", "", raw_loc_code.strip().lower())[:32]
        if clean_loc:
            merged["location_code"] = clean_loc

    raw_relay_port = _pick("relay_port")
    if raw_relay_port is not None and not isinstance(raw_relay_port, bool):
        try:
            relay_port_int = int(str(raw_relay_port).strip())
            if 1 <= relay_port_int <= 65535:
                merged["relay_port"] = relay_port_int
        except (TypeError, ValueError):
            pass

    has_node_telemetry = any(
        isinstance(d, dict) and any(k in d for k in ("role", "status", "xray_running"))
        for d in (status_d, health_d)
    )
    has_bridge_transport_key = "bridge_transport" in status_d or "bridge_transport" in health_d
    has_bridge_xhttp_path_key = "bridge_xhttp_path" in status_d or "bridge_xhttp_path" in health_d
    has_bridge_fp_key = "bridge_fp" in status_d or "bridge_fp" in health_d

    norm_transport = normalize_bridge_transport(_pick("bridge_transport"))
    if norm_transport is not None:
        merged["bridge_transport"] = norm_transport
    elif has_node_telemetry and not has_bridge_transport_key:
        merged.pop("bridge_transport", None)

    norm_xhttp_path = normalize_bridge_xhttp_path(_pick("bridge_xhttp_path"))
    if norm_xhttp_path is not None:
        merged["bridge_xhttp_path"] = norm_xhttp_path
    elif has_bridge_xhttp_path_key or has_node_telemetry:
        merged.pop("bridge_xhttp_path", None)

    norm_bridge_fp = normalize_bridge_fp(_pick("bridge_fp"))
    if norm_bridge_fp is not None:
        merged["bridge_fp"] = norm_bridge_fp
    elif has_node_telemetry and not has_bridge_fp_key:
        merged.pop("bridge_fp", None)

    cdn_domains = merged.get("cdn_domains")
    if isinstance(cdn_domains, dict):
        tf_dom = cdn_domains.get("cdn_turboflare")
        if tf_dom:
            merged["turboflare_domain"] = tf_dom
        else:
            merged.pop("turboflare_domain", None)

    node_links = _pick("links")
    if isinstance(node_links, dict):
        merged["links"] = node_links
    merged.pop("sni_routes", None)

    return merged


class ServerUpdateFields(TypedDict, total=False):
    name: str
    role: str
    country_flag: str | None
    api_url: str
    api_key: str
    protocol: str
    is_active: bool
    disabled_reason: str | None
    disabled_at: datetime | None
    last_successful_check: datetime | None
    health_state: str
    lifecycle_status: str | ServerLifecycleStatus
    problem_started_at: datetime | None
    next_check_at: datetime | None
    consecutive_fails: int
    consecutive_successes: int
    last_alert_sent_state: str | None
    capabilities: list
    extra_data: dict
    xray_instance_epoch: str | None
    xray_instance_boot_id: str | None
    xray_instance_starttime: int | None


PROTECTED_SERVER_FIELDS = {"id", "created_at"}
HEALTH_UPDATE_FIELDS = {
    "role",
    "is_active",
    "disabled_reason",
    "disabled_at",
    "last_successful_check",
    "health_state",
    "problem_started_at",
    "next_check_at",
    "consecutive_fails",
    "consecutive_successes",
    "last_alert_sent_state",
    "capabilities",
    "extra_data",
}


async def get_all_servers(session: AsyncSession) -> list[Server]:
    result = await session.execute(select(Server).order_by(Server.name))
    return result.scalars().all()


async def get_active_servers(session: AsyncSession) -> list[Server]:
    result = await session.execute(
        select(Server)
        .where(
            Server.is_active.is_(True),
            Server.lifecycle_status == ServerLifecycleStatus.ACTIVE,
        )
        .order_by(Server.name)
    )
    return result.scalars().all()


def get_server_load_score(server: Server) -> float:
    """Return real-time hardware load percentage (0.0..100.0) based on CPU and RAM telemetry.

    Weighted: 70% CPU (TLS encryption and I/O overhead) + 30% RAM.
    """
    extra = server.extra_data if isinstance(server.extra_data, dict) else {}
    sys_load = extra.get("system_load")
    if isinstance(sys_load, dict):
        try:
            cpu = float(sys_load.get("cpu_percent") or 0.0)
            ram = float(sys_load.get("ram_percent") or 0.0)
            return round(max(0.0, min(100.0, cpu * 0.7 + ram * 0.3)), 1)
        except (ValueError, TypeError):
            pass
    return 0.0


def has_server_ingress_problem(server: Server) -> bool:
    """Return True when node_monitor recorded an active origin ingress /ping outage."""
    extra = server.extra_data if isinstance(server.extra_data, dict) else {}
    return bool(extra.get("ingress_problem") or extra.get("ingress_problem_started_at"))


def has_server_cdn_problem(server: Server) -> bool:
    """Return True when node_monitor recorded an active CDN /ping outage."""
    extra = server.extra_data if isinstance(server.extra_data, dict) else {}
    return bool(extra.get("cdn_problem") or extra.get("cdn_problem_started_at"))


def has_server_bridge_problem(server: Server) -> bool:
    """Return True when node_monitor recorded zero reachable EU bridges on a ru_hub."""
    extra = getattr(server, "extra_data", None)
    return isinstance(extra, dict) and bool(extra.get("bridge_problem"))


def server_priority_sort_key(server: Server) -> tuple[bool, float, int]:
    """Sort key for servers: healthy ingress/CDN/bridges first, lower load score, server.id tie-breaker."""
    has_probe_issue = (
        has_server_ingress_problem(server)
        or has_server_cdn_problem(server)
        or has_server_bridge_problem(server)
    )
    return (has_probe_issue, get_server_load_score(server), int(server.id or 0))


_server_load_score = server_priority_sort_key


def _is_wi_hub_eligible(server: Server) -> bool:
    role = get_server_role(server)
    caps = server.capabilities or []
    return (role == "ru_hub" or role is None) and WHITE_INTERNET_CAPABILITY in caps


def is_wi_sync_target_server(server: Server | None) -> bool:
    """Whether a server hosts individual user White Internet credentials."""
    if not server:
        return False
    return _is_wi_hub_eligible(server)


async def get_wi_capable_ru_hubs(session: AsyncSession) -> list[Server]:
    """Return all active online ru_hub servers capable of White Internet, ordered least-loaded first."""
    candidates = (
        await session.scalars(
            select(Server)
            .where(
                Server.is_active.is_(True),
                Server.health_state == ServerHealthState.ONLINE,
                Server.lifecycle_status == ServerLifecycleStatus.ACTIVE,
                Server.api_url.is_not(None),
                Server.api_key.is_not(None),
            )
            .order_by(Server.id.asc())
        )
    ).all()
    eligible = [srv for srv in candidates if _is_wi_hub_eligible(srv)]
    eligible.sort(key=server_priority_sort_key)
    return eligible


async def get_configured_wi_ru_hubs(session: AsyncSession) -> list[Server]:
    """Return all active configured WI-capable ru_hub servers regardless of transient health_state."""
    candidates = (
        await session.scalars(
            select(Server)
            .where(
                Server.is_active.is_(True),
                Server.lifecycle_status == ServerLifecycleStatus.ACTIVE,
                Server.api_url.is_not(None),
                Server.api_key.is_not(None),
            )
            .order_by(Server.id.asc())
        )
    ).all()
    eligible = [srv for srv in candidates if _is_wi_hub_eligible(srv)]
    eligible.sort(key=server_priority_sort_key)
    return eligible


async def get_wi_revocation_ru_hubs(session: AsyncSession) -> list[Server]:
    """Return all WI-capable ru_hub servers (ACTIVE or DECOMMISSIONING), including disabled/degraded hubs, for UUID revocation."""
    candidates = (
        await session.scalars(
            select(Server)
            .where(
                Server.lifecycle_status.in_(
                    [ServerLifecycleStatus.ACTIVE, ServerLifecycleStatus.DECOMMISSIONING]
                ),
                Server.api_url.is_not(None),
                Server.api_key.is_not(None),
            )
            .order_by(Server.id.asc())
        )
    ).all()
    return [srv for srv in candidates if _is_wi_hub_eligible(srv)]


async def has_available_service_capacity(
    session: AsyncSession,
    service_type: str,
) -> bool:
    """Fast read-only check before order creation that at least one usable node exists."""
    if service_type == "standard":
        active_servers = await get_active_servers(session)
        return any(
            is_vless_sync_target_server(srv)
            and srv.health_state == ServerHealthState.ONLINE
            and bool(
                isinstance(getattr(srv, "extra_data", None), dict)
                and str(srv.extra_data.get("domain") or "").strip()
            )
            for srv in active_servers
        )

    if service_type == "white_internet":
        return bool(await get_wi_capable_ru_hubs(session))

    return True


async def get_server_by_id(
    session: AsyncSession,
    server_id: int,
    *,
    for_update: bool = False,
) -> Server | None:
    if not isinstance(server_id, int) or server_id < 1 or server_id > 2_147_483_647:
        return None
    stmt = select(Server).where(Server.id == server_id)
    if for_update:
        stmt = stmt.with_for_update()
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def create_server(
    session: AsyncSession,
    name: str,
    api_url: str,
    api_key: str,
    role: str = "ru_hub",
    country_flag: str = None,
    protocol: str = VLESS_PROTOCOL,
    capabilities: list[str] | None = None,
    lifecycle_status: str | ServerLifecycleStatus = ServerLifecycleStatus.ACTIVE,
    extra_data: dict | None = None,
    is_active: bool | None = None,
) -> Server:
    effective_is_active = (
        is_active
        if is_active is not None
        else (
            str(lifecycle_status)
            in (ServerLifecycleStatus.ACTIVE, ServerLifecycleStatus.DECOMMISSIONING)
        )
    )
    server = Server(
        name=name,
        role=role,
        api_url=api_url,
        api_key=api_key,
        country_flag=country_flag,
        protocol=protocol,
        capabilities=capabilities or [],
        lifecycle_status=str(lifecycle_status),
        is_active=effective_is_active,
        extra_data=extra_data if isinstance(extra_data, dict) else {},
    )
    session.add(server)
    await session.flush()
    await session.refresh(server)
    return server


async def update_server(
    session: AsyncSession,
    server: Server,
    **kwargs: ServerUpdateFields,
) -> Server:
    """Update a server's fields directly without side-effects."""
    for key, value in kwargs.items():
        if key in PROTECTED_SERVER_FIELDS:
            continue
        if hasattr(server, key):
            setattr(server, key, value)
            if key in ("extra_data", "capabilities"):
                flag_modified(server, key)

    if "lifecycle_status" in kwargs and "is_active" not in kwargs:
        server.is_active = str(server.lifecycle_status) in (
            ServerLifecycleStatus.ACTIVE,
            ServerLifecycleStatus.DECOMMISSIONING,
        )

    await session.flush()
    await session.refresh(server)
    return server


async def update_server_health_snapshot(
    session: AsyncSession,
    server_id: int,
    *,
    expected_health_state: str,
    new_health_state: str,
    expected_consecutive_fails: int | None = None,
    expected_consecutive_successes: int | None = None,
    **health_kwargs: ServerUpdateFields,
) -> tuple[Server | None, bool]:
    """
    Safely update server health state from the node monitor using CAS.

    - Admin action (is_active == False or MANUAL_DISABLED) always takes precedence.
    - If current health_state != expected_health_state, the update is rejected as stale.
    - If expected_consecutive_fails or expected_consecutive_successes is provided and DB mismatches, rejected as stale.
    - Returns (current_db_server, applied_successfully).
    """
    result = await session.execute(
        select(Server)
        .where(Server.id == server_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    current = result.scalar_one_or_none()
    if current is None:
        return None, False

    # 1. Admin disable takes absolute precedence: never overwrite an inactive/MANUAL_DISABLED server
    if not current.is_active or current.health_state == ServerHealthState.MANUAL_DISABLED:
        return current, False

    # 2. Compare-and-Swap (CAS) guard: reject stale monitor snapshot
    if current.health_state != expected_health_state:
        return current, False

    if expected_consecutive_fails is not None and current.consecutive_fails != expected_consecutive_fails:
        return current, False

    if expected_consecutive_successes is not None and current.consecutive_successes != expected_consecutive_successes:
        return current, False

    # 3. Apply health updates
    kwargs = {"health_state": new_health_state, **health_kwargs}
    for key, value in kwargs.items():
        if key in PROTECTED_SERVER_FIELDS or key not in HEALTH_UPDATE_FIELDS:
            continue
        if key == "extra_data" and isinstance(value, dict):
            existing_extra = dict(current.extra_data or {})
            for ek, ev in value.items():
                if ev is None and ek in ("last_apply", "ssl_cert"):
                    existing_extra.pop(ek, None)
                else:
                    existing_extra[ek] = ev
            setattr(current, key, existing_extra)
            flag_modified(current, "extra_data")
        elif hasattr(current, key):
            setattr(current, key, value)
            if key == "capabilities":
                flag_modified(current, "capabilities")

    await session.flush()
    await session.refresh(current)
    return current, True


async def delete_server(session: AsyncSession, server: Server) -> None:
    await session.delete(server)
    await session.flush()


async def get_server_by_api_url(session: AsyncSession, api_url: str) -> Server | None:
    result = await session.execute(select(Server).where(Server.api_url == api_url))
    return result.scalar_one_or_none()


async def update_server_xray_epoch_cas(
    session: AsyncSession,
    server_id: int,
    *,
    expected_boot_id: str | None,
    expected_starttime: int | None,
    new_epoch: str,
    new_boot_id: str | None,
    new_starttime: int | None,
) -> tuple[bool, Server | None]:
    """
    Atomically updates Server.xray_instance_epoch using compare-and-swap (CAS)
    against expected_boot_id and expected_starttime under row-level lock.
    Returns (True, server) if generation was accepted/updated, (False, None) if rejected as stale.
    """
    stmt = select(Server).where(Server.id == server_id).with_for_update()
    server = (await session.execute(stmt)).scalar_one_or_none()
    if server is None:
        return False, None

    # Primary registration: server has no recorded boot_id/epoch yet
    if server.xray_instance_boot_id is None:
        server.xray_instance_epoch = new_epoch
        server.xray_instance_boot_id = new_boot_id
        server.xray_instance_starttime = new_starttime
        await session.flush()
        return True, server

    # Verify expected state matches current database generation
    cur_boot = server.xray_instance_boot_id
    cur_st = server.xray_instance_starttime or 0

    if (cur_boot, cur_st) != (expected_boot_id, expected_starttime or 0):
        # Stale writer: database generation advanced while worker was gathering snapshot
        return False, None

    # Apply new generation:
    # 1. New boot generation (reboot)
    # 2. Same boot, newer starttime (process restart)
    # 3. Same exact generation (idempotent no-op)
    if new_boot_id != cur_boot:
        server.xray_instance_epoch = new_epoch
        server.xray_instance_boot_id = new_boot_id
        server.xray_instance_starttime = new_starttime
        await session.flush()
        return True, server

    new_st = new_starttime or 0
    if new_st > cur_st:
        server.xray_instance_epoch = new_epoch
        server.xray_instance_boot_id = new_boot_id
        server.xray_instance_starttime = new_starttime
        await session.flush()
        return True, server

    if new_st == cur_st:
        if server.xray_instance_epoch == new_epoch:
            return True, server
        # If starttime matches due to 10ms clock tick granularity during rapid restart,
        # accept the new epoch to prevent billing stall:
        server.xray_instance_epoch = new_epoch
        server.xray_instance_boot_id = new_boot_id
        server.xray_instance_starttime = new_starttime
        await session.flush()
        return True, server

    # Stale starttime within same boot
    return False, None

