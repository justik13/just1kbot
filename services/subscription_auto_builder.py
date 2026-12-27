"""Builds Full Xray JSON Auto-selection cards and subscription JSON arrays for INCY & Happ."""

from __future__ import annotations

import base64
from collections.abc import Iterable
import copy
import ipaddress
import json
import re
import urllib.parse
import uuid
from typing import Any

from config.constants import (
    AUTO_MAX_OUTBOUNDS,
    DEFAULT_AUTO_PING_URL,
    DEFAULT_FRAGMENT_INTERVAL,
    DEFAULT_FRAGMENT_LENGTH,
    DEFAULT_FRAGMENT_PACKETS,
    DEFAULT_VLESS_TLS_FINGERPRINT,
    DEFAULT_WHITE_INTERNET_PATH,
    VALID_FRAGMENT_PACKETS,
    VLESS_PROTOCOL,
    VLESS_TLS_FINGERPRINT,
    normalize_int_or_range,
    resolve_client_fingerprint,
)
from config.enums import ServerHealthState, ServerLifecycleStatus
from database.models import Server, VlessSubscription, WhiteInternetSubscription
from database.repositories import servers_repo
from database.repositories.servers_repo import get_server_role
from services.subscription_ui_config import VALID_BI_CDNS
from services.vless_subscription_service import VlessSubscriptionService
from services.white_internet_service import WhiteInternetService
from utils.security import normalize_public_domain

_FQDN_REGEX = re.compile(
    r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$"
)

AUTO_STD_REMARKS = "⚡ Авто · Стандарт"
AUTO_BI_REMARKS = "⚡ Авто · БЕЛЫЙ ИНТЕРНЕТ"
AUTO_SERVER_DESCRIPTION = "Автовыбор сервера"
AUTO_MAX_EXITS = 3
# Multi-tier leastLoad weights (Xray multiplies RTTDeviation by sqrt(value)):
# Country #1: alt=1x (0), primary=100x (10_000)
# Country #2: alt=500x (250_000), primary=1000x (1_000_000)
# Country #3: alt=2000x (4_000_000), primary=4000x (16_000_000)
_EXIT_ALT_COSTS: tuple[int, ...] = (0, 250_000, 4_000_000)
_EXIT_PRIMARY_COSTS: tuple[int, ...] = (10_000, 1_000_000, 16_000_000)

_AUTO_INBOUNDS: tuple[dict[str, Any], ...] = (
    {
        "tag": "socks-in",
        "listen": "127.0.0.1",
        "port": 10808,
        "protocol": "socks",
        "settings": {"udp": True},
    },
    {
        "tag": "http-in",
        "listen": "127.0.0.1",
        "port": 10809,
        "protocol": "http",
    },
)

_AUTO_DNS_BOOTSTRAP_URL = "https+local://77.88.8.8/dns-query"
_AUTO_DNS_PROXY_SERVERS: tuple[str, ...] = (
    "https://1.1.1.1/dns-query",
    "https://8.8.8.8/dns-query",
)
_USE_IPV4_SOCKOPT: dict[str, str] = {"domainStrategy": "UseIPv4"}
_TAIL_OUTBOUNDS: tuple[dict[str, Any], ...] = (
    {
        "tag": "direct",
        "protocol": "freedom",
        "streamSettings": {"sockopt": dict(_USE_IPV4_SOCKOPT)},
    },
    {"tag": "block", "protocol": "blackhole"},
)

_LOCAL_BYPASS_CIDRS: tuple[str, ...] = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "fc00::/7",
    "fe80::/10",
)


def _fragment_finalmask(frag_cfg: dict[str, str] | None) -> dict[str, Any] | None:
    if not frag_cfg:
        return None
    raw_pkt = str(frag_cfg.get("packets") or "").strip().lower()
    # Xray FragmentMask.Build() accepts "tlshello", "" (all packets), or numeric range; "all" errors out.
    packets = "" if raw_pkt == "all" else raw_pkt
    return {
        "tcp": [
            {
                "type": "fragment",
                "settings": {
                    "packets": packets,
                    "length": frag_cfg["length"],
                    "delay": frag_cfg["interval"],
                },
            }
        ]
    }


def _extract_domain_hostname(raw_address: Any) -> str | None:
    """Return normalized hostname if `raw_address` is a domain (not IP literal or localhost)."""
    addr = str(raw_address or "").strip().lower().strip("[]")
    if not addr or addr == "localhost":
        return None
    try:
        ipaddress.ip_address(addr)
        return None
    except ValueError:
        return addr


def _build_tcp_tls_outbound(
    tag: str,
    *,
    uuid_str: str,
    address: str,
    port: int,
    sni: str,
    fp: str,
    alpn: list[str] | None = None,
    flow: str = "xtls-rprx-vision",
    security: str = "tls",
    frag_cfg: dict[str, str] | None = None,
) -> dict[str, Any]:
    settings_obj: dict[str, Any] = {
        "address": address,
        "port": int(port),
        "id": uuid_str,
        "encryption": "none",
    }
    if flow:
        settings_obj["flow"] = flow
    stream: dict[str, Any] = {
        "network": "tcp",
        "security": security,
    }
    if security != "none":
        stream["tlsSettings"] = {
            "serverName": sni,
            "fingerprint": fp or DEFAULT_VLESS_TLS_FINGERPRINT,
            "alpn": alpn if alpn else ["http/1.1"],
        }
    if _extract_domain_hostname(address):
        stream["sockopt"] = dict(_USE_IPV4_SOCKOPT)
    fm = _fragment_finalmask(frag_cfg)
    if fm:
        stream["finalmask"] = fm
    return {
        "tag": tag,
        "protocol": VLESS_PROTOCOL,
        "settings": settings_obj,
        "streamSettings": stream,
    }


def _build_xhttp_tls_outbound(
    tag: str,
    *,
    uuid_str: str,
    address: str,
    port: int,
    sni: str,
    path: str,
    fp: str,
    alpn: list[str],
    extra_dict: dict[str, Any],
    host: str | None = None,
) -> dict[str, Any]:
    xhttp_settings: dict[str, Any] = {
        "path": path,
        "mode": str(extra_dict.get("mode") or "packet-up"),
        "extra": extra_dict,
    }
    if host:
        xhttp_settings["host"] = host
    stream: dict[str, Any] = {
        "network": "xhttp",
        "security": "tls",
        "tlsSettings": {
            "serverName": sni,
            "fingerprint": fp or DEFAULT_VLESS_TLS_FINGERPRINT,
            "alpn": alpn or ["h2", "http/1.1"],
        },
        "xhttpSettings": xhttp_settings,
    }
    if _extract_domain_hostname(address):
        stream["sockopt"] = dict(_USE_IPV4_SOCKOPT)
    return {
        "tag": tag,
        "protocol": VLESS_PROTOCOL,
        "settings": {
            "address": address,
            "port": int(port),
            "id": uuid_str,
            "encryption": "none",
        },
        "streamSettings": stream,
    }


def _select_ordered_exits(
    exit_nodes: list[Server] | None,
    custom_order: list[str] | None,
    *,
    contour: str,
) -> list[Server]:
    """Select up to AUTO_MAX_EXITS active exit nodes ordered by custom_order then priority."""
    if not exit_nodes:
        return []
    eligible: list[Server] = []
    for ex in exit_nodes:
        if (
            not ex.is_active
            or ex.health_state != ServerHealthState.ONLINE
            or getattr(ex, "lifecycle_status", None) not in (None, ServerLifecycleStatus.ACTIVE)
            or get_server_role(ex) != "exit_node"
        ):
            continue
        ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
        if contour == "bi":
            if not bool(ex_extra.get("in_white_internet", False)):
                continue
        elif ex_extra.get("in_standard") is False:
            continue
        eligible.append(ex)

    if not eligible:
        return []

    eligible.sort(key=servers_repo.server_priority_sort_key)
    if custom_order:
        rank_by_exit_id: dict[int, int] = {}
        for idx, route_key in enumerate(custom_order):
            parts = str(route_key or "").split(":")
            if len(parts) != 3 or parts[0] != "exit" or not parts[1].isdigit():
                continue
            route_contour = parts[2]
            matches = (
                (contour == "standard" and route_contour == "standard")
                or (contour == "bi" and route_contour in ("cdn_yandex", "cdn_turboflare"))
            )
            if matches:
                rank_by_exit_id.setdefault(int(parts[1]), idx)

        if rank_by_exit_id:
            natural_pos = {id(ex): pos for pos, ex in enumerate(eligible)}
            eligible.sort(
                key=lambda ex: (
                    (0, rank_by_exit_id[int(ex.id)])
                    if getattr(ex, "id", None) is not None and int(ex.id) in rank_by_exit_id
                    else (1, natural_pos[id(ex)])
                )
            )

    return eligible[:AUTO_MAX_EXITS]


def _extract_proxy_domain_matchers(outbounds: list[dict[str, Any]]) -> list[str]:
    """Collect deduplicated Xray `full:` domain matchers for domain proxy addresses."""
    seen: set[str] = set()
    domains: list[str] = []
    for ob in outbounds:
        settings = ob.get("settings") or {}
        if not isinstance(settings, dict):
            continue
        raw_addrs: list[Any] = []
        if settings.get("address"):
            raw_addrs.append(settings.get("address"))
        vnext = settings.get("vnext")
        if isinstance(vnext, list):
            for node in vnext:
                if isinstance(node, dict) and node.get("address"):
                    raw_addrs.append(node.get("address"))
        for raw_addr in raw_addrs:
            addr = _extract_domain_hostname(raw_addr)
            if addr and addr not in seen:
                seen.add(addr)
                domains.append(f"full:{addr}")
    return domains


def _build_dns_and_routing_rules(
    proxy_outbounds: list[dict[str, Any]],
    *,
    proxy_target: dict[str, str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build Xray DNS config and ordered routing rules for Auto and manual JSON entries."""
    bootstrap_domains = _extract_proxy_domain_matchers(proxy_outbounds)
    dns_servers: list[Any] = []
    rules: list[dict[str, Any]] = [
        {"type": "field", "ip": list(_LOCAL_BYPASS_CIDRS), "outboundTag": "direct"},
    ]
    if bootstrap_domains:
        dns_servers.append(
            {
                "address": _AUTO_DNS_BOOTSTRAP_URL,
                "domains": bootstrap_domains,
                "skipFallback": True,
                "finalQuery": True,
            }
        )

    dns_servers.extend(_AUTO_DNS_PROXY_SERVERS)
    rules.append({"type": "field", "inboundTag": ["dns-proxy"], **proxy_target})
    rules.append({"type": "field", "network": "tcp,udp", **proxy_target})

    dns_cfg: dict[str, Any] = {
        "tag": "dns-proxy",
        "queryStrategy": "UseIPv4",
        "servers": dns_servers,
    }
    return dns_cfg, rules


def _build_auto_full_config(
    *,
    remarks: str,
    proxy_outbounds: list[dict[str, Any]],
    tag_costs: dict[str, int] | None = None,
    ping_url: str,
    server_description: str | None = None,
) -> dict[str, Any] | None:
    """Assemble Full Xray config JSON with leastLoad + tiered cost priority."""
    if len(proxy_outbounds) < 2:
        return None

    eff_costs = {tag: int(val) for tag, val in (tag_costs or {}).items() if int(val) > 0}

    ordered = sorted(proxy_outbounds, key=lambda ob: eff_costs.get(str(ob.get("tag") or ""), 0))
    fallback_tag = ordered[0]["tag"]

    costs: list[dict[str, Any]] = [
        {"match": str(ob["tag"]), "value": eff_costs[str(ob["tag"])], "regexp": False}
        for ob in ordered
        if str(ob.get("tag") or "") in eff_costs
    ]

    strategy_settings: dict[str, Any] = {
        "expected": 1,
        "maxRTT": "3s",
        "tolerance": 0.2,
    }
    if costs:
        strategy_settings["costs"] = costs

    dns_cfg, routing_rules = _build_dns_and_routing_rules(
        ordered, proxy_target={"balancerTag": "auto-balancer"}
    )
    eff_desc = AUTO_SERVER_DESCRIPTION if server_description is None else str(server_description).strip()[:30]
    return {
        "remarks": remarks,
        **({"meta": {"serverDescription": eff_desc}} if eff_desc else {}),
        "log": {"loglevel": "warning"},
        "stats": {},
        "dns": dns_cfg,
        "inbounds": copy.deepcopy(list(_AUTO_INBOUNDS)),
        "outbounds": [
            *ordered,
            *copy.deepcopy(list(_TAIL_OUTBOUNDS)),
        ],
        "routing": {
            "domainStrategy": "AsIs",
            "rules": routing_rules,
            "balancers": [
                {
                    "tag": "auto-balancer",
                    "selector": ["proxy-"],
                    "strategy": {
                        "type": "leastLoad",
                        "settings": strategy_settings,
                    },
                    "fallbackTag": fallback_tag,
                }
            ],
        },
        "burstObservatory": {
            "subjectSelector": ["proxy-"],
            "pingConfig": {
                "destination": (ping_url or "").strip() or DEFAULT_AUTO_PING_URL,
                "connectivity": "",
                "interval": "45s",
                "sampling": 1,
                "timeout": "5s",
            },
        },
    }


def build_standard_auto_card(
    subscription: VlessSubscription,
    servers: list[Server],
    exit_nodes: list[Server] | None = None,
    *,
    client_uuid: str | None = None,
    ping_url: str = DEFAULT_AUTO_PING_URL,
    client_type: str = "incy",
    remarks: str | None = None,
    server_description: str | None = None,
    custom_order: list[str] | None = None,
) -> dict[str, Any] | None:
    """Build Full Xray JSON Auto card across eligible Standard ru_hubs and up to 3 exits."""
    ru_hubs: list[Server] = []
    discovered_exits: list[Server] = []
    for srv in servers:
        if (
            not srv.is_active
            or srv.health_state != ServerHealthState.ONLINE
            or getattr(srv, "lifecycle_status", None) not in (None, ServerLifecycleStatus.ACTIVE)
        ):
            continue
        role = get_server_role(srv)
        if role == "ru_hub":
            extra = srv.extra_data if isinstance(srv.extra_data, dict) else {}
            domain = str(extra.get("domain") or extra.get("vless_domain") or "").strip().lower()
            if domain and _FQDN_REGEX.match(domain):
                ru_hubs.append(srv)
        elif role == "exit_node":
            discovered_exits.append(srv)

    eff_uuid = client_uuid or subscription.uuid
    primary_hub, _selected, eligible = VlessSubscriptionService.select_standard_hubs(ru_hubs, eff_uuid)
    if len(eligible) < 2:
        return None

    sorted_hubs = sorted(eligible, key=servers_repo.server_priority_sort_key)
    if primary_hub and primary_hub in sorted_hubs:
        alt_hubs = [h for h in sorted_hubs if h != primary_hub]
        ordered_hubs = [*alt_hubs, primary_hub]
    else:
        ordered_hubs = sorted_hubs

    exit_source = exit_nodes if exit_nodes is not None else discovered_exits
    top_exits = _select_ordered_exits(exit_source, custom_order, contour="standard")

    outbounds: list[dict[str, Any]] = []
    tag_costs: dict[str, int] = {}

    if not top_exits:
        for hub in ordered_hubs[:AUTO_MAX_OUTBOUNDS]:
            hub_extra = hub.extra_data if isinstance(hub.extra_data, dict) else {}
            domain = str(hub_extra.get("domain") or hub_extra.get("vless_domain") or "").strip().lower()
            if not domain or not _FQDN_REGEX.match(domain):
                continue
            port, fp = VlessSubscriptionService.resolve_port_and_fp(hub_extra, client_type=client_type)
            frag_cfg = VlessSubscriptionService.resolve_fragment_settings(hub_extra)
            tag = f"proxy-std-{hub.id}"
            if primary_hub is not None and hub.id == primary_hub.id:
                tag_costs[tag] = _EXIT_PRIMARY_COSTS[0]
            outbounds.append(
                _build_tcp_tls_outbound(
                    tag,
                    uuid_str=eff_uuid,
                    address=domain,
                    port=port,
                    sni=domain,
                    fp=fp,
                    frag_cfg=frag_cfg,
                )
            )
    else:
        max_hubs_per_exit = max(1, AUTO_MAX_OUTBOUNDS // len(top_exits))
        if len(ordered_hubs) > max_hubs_per_exit:
            if primary_hub and primary_hub in ordered_hubs:
                alts = [h for h in ordered_hubs if h != primary_hub]
                hubs_for_exit = [*alts[: max(0, max_hubs_per_exit - 1)], primary_hub]
            else:
                hubs_for_exit = ordered_hubs[:max_hubs_per_exit]
        else:
            hubs_for_exit = ordered_hubs

        seen_tag_locs: set[str] = set()
        for exit_idx, ex in enumerate(top_exits):
            ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
            loc_code = str(ex_extra.get("location_code") or f"exit{ex.id}").strip().lower()
            tag_loc = loc_code
            if tag_loc in seen_tag_locs and getattr(ex, "id", None) is not None:
                tag_loc = f"{loc_code}-{ex.id}"
            seen_tag_locs.add(tag_loc)
            explicit_sni = str(ex_extra.get("std_sni") or "").strip().lower()
            try:
                target_uuid = str(uuid.uuid5(uuid.UUID(eff_uuid), loc_code))
            except Exception:
                target_uuid = eff_uuid

            alt_cost = _EXIT_ALT_COSTS[min(exit_idx, len(_EXIT_ALT_COSTS) - 1)]
            prim_cost = _EXIT_PRIMARY_COSTS[min(exit_idx, len(_EXIT_PRIMARY_COSTS) - 1)]

            for hub in hubs_for_exit:
                if len(outbounds) >= AUTO_MAX_OUTBOUNDS:
                    break
                hub_extra = hub.extra_data if isinstance(hub.extra_data, dict) else {}
                domain = str(hub_extra.get("domain") or hub_extra.get("vless_domain") or "").strip().lower()
                if not domain or not _FQDN_REGEX.match(domain):
                    continue
                port, fp = VlessSubscriptionService.resolve_port_and_fp(hub_extra, client_type=client_type)
                frag_cfg = VlessSubscriptionService.resolve_fragment_settings(hub_extra)
                sni_routes = VlessSubscriptionService.extract_sni_routes(hub_extra)
                route_by_code = {r["bridge_code"]: r["sni"] for r in sni_routes}
                target_sni = explicit_sni or route_by_code.get(loc_code, "") or domain
                tag = f"proxy-std-{hub.id}-{tag_loc}" if tag_loc else f"proxy-std-{hub.id}"
                is_primary = primary_hub is not None and hub.id == primary_hub.id
                cost_val = prim_cost if is_primary else alt_cost
                if cost_val > 0:
                    tag_costs[tag] = cost_val
                outbounds.append(
                    _build_tcp_tls_outbound(
                        tag,
                        uuid_str=target_uuid,
                        address=domain,
                        port=port,
                        sni=target_sni,
                        fp=fp,
                        frag_cfg=frag_cfg,
                    )
                )

    eff_remarks = (remarks or "").strip()[:120] or AUTO_STD_REMARKS
    return _build_auto_full_config(
        remarks=eff_remarks,
        proxy_outbounds=outbounds,
        tag_costs=tag_costs,
        ping_url=ping_url,
        server_description=server_description,
    )


def build_bi_auto_card(
    subscription: WhiteInternetSubscription,
    ready_hubs: list[Server],
    exit_nodes: list[Server] | None = None,
    *,
    client_uuid: str | None = None,
    ping_url: str = DEFAULT_AUTO_PING_URL,
    client_type: str = "incy",
    remarks: str | None = None,
    server_description: str | None = None,
    custom_order: list[str] | None = None,
    hidden_cdns: Iterable[str] | None = None,
) -> dict[str, Any] | None:
    """Build Full Xray JSON Auto card across ready BI ru_hubs x active CDNs x up to 3 exits."""
    if not ready_hubs:
        return None
    hidden_set = set(hidden_cdns or ())
    if set(VALID_BI_CDNS).issubset(hidden_set):
        return None

    eff_uuid = client_uuid or subscription.uuid
    top_exits = _select_ordered_exits(exit_nodes, custom_order, contour="bi")
    exit_targets: list[tuple[str, str]] = []
    seen_bi_tag_locs: set[str] = set()
    for ex in top_exits:
        ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
        raw_loc = str(ex_extra.get("location_code") or f"exit{ex.id}").strip().lower()
        tag_loc = raw_loc
        if tag_loc in seen_bi_tag_locs and getattr(ex, "id", None) is not None:
            tag_loc = f"{raw_loc}-{ex.id}"
        seen_bi_tag_locs.add(tag_loc)
        exit_targets.append((raw_loc, tag_loc))

    has_exit_filter = bool(exit_targets)
    if not has_exit_filter:
        exit_targets = [("", "")]

    sorted_hubs = sorted(ready_hubs, key=servers_repo.server_priority_sort_key)
    primary_hub = sorted_hubs[0]
    primary_hub_id = primary_hub.id
    # Place non-primary hubs first so Variant A puts the primary prod hub last.
    hub_order = [*sorted_hubs[1:], primary_hub]

    outbounds: list[dict[str, Any]] = []
    tag_costs: dict[str, int] = {}
    seen_targets: set[tuple[str, int, str]] = set()

    for exit_idx, (ex_loc, tag_loc) in enumerate(exit_targets):
        if len(outbounds) >= AUTO_MAX_OUTBOUNDS:
            break
        reserved_later = 2 * (len(exit_targets) - 1 - exit_idx)
        exit_budget = max(2, AUTO_MAX_OUTBOUNDS - len(outbounds) - reserved_later)
        exit_added = 0
        alt_cost = _EXIT_ALT_COSTS[min(exit_idx, len(_EXIT_ALT_COSTS) - 1)]
        prim_cost = _EXIT_PRIMARY_COSTS[min(exit_idx, len(_EXIT_PRIMARY_COSTS) - 1)]

        for hub in hub_order:
            if exit_added >= exit_budget or len(outbounds) >= AUTO_MAX_OUTBOUNDS:
                break
            extra = hub.extra_data if isinstance(hub.extra_data, dict) else {}
            cdn_domains = extra.get("cdn_domains") if isinstance(extra.get("cdn_domains"), dict) else {}
            default_cdn = (
                ""
                if "cdn_yandex" in hidden_set
                else normalize_public_domain(cdn_domains.get("cdn_yandex") or extra.get("cdn_domain"))
            )
            turboflare_cdn = (
                ""
                if "cdn_turboflare" in hidden_set
                else normalize_public_domain(
                    cdn_domains.get("cdn_turboflare") or extra.get("turboflare_domain")
                )
            )
            base_path = str(extra.get("secret_base_path") or DEFAULT_WHITE_INTERNET_PATH).rstrip("/") or "/assets/v1"
            if not base_path.startswith("/"):
                base_path = f"/{base_path}"

            chosen_per_cdn: dict[str, tuple[str, str]] = {}
            fallback_per_cdn: dict[str, tuple[str, str]] = {}
            xhttp_locations = extra.get("xhttp_locations")
            if isinstance(xhttp_locations, list):
                for loc in xhttp_locations:
                    if not isinstance(loc, dict) or not loc.get("path"):
                        continue
                    cdn_hint = str(loc.get("cdn") or "").strip().lower()
                    cdn_type = "cdn_turboflare" if cdn_hint == "cdn_turboflare" else "cdn_yandex"
                    cdn_dom = turboflare_cdn if cdn_type == "cdn_turboflare" else default_cdn
                    if not cdn_dom:
                        continue
                    loc_code = str(loc.get("location_code") or "").strip().lower()
                    loc_path = str(loc["path"])
                    if ex_loc and loc_code == ex_loc:
                        chosen_per_cdn[cdn_type] = (cdn_dom, loc_path)
                    elif not loc_code and cdn_type not in fallback_per_cdn:
                        fallback_per_cdn[cdn_type] = (cdn_dom, loc_path)

            if not has_exit_filter:
                for cdn_type, cdn_dom, fb_subpath in (
                    ("cdn_yandex", default_cdn, "default"),
                    ("cdn_turboflare", turboflare_cdn, "turboflare"),
                ):
                    if cdn_type in chosen_per_cdn:
                        continue
                    if cdn_type in fallback_per_cdn:
                        chosen_per_cdn[cdn_type] = fallback_per_cdn[cdn_type]
                    elif cdn_dom:
                        chosen_per_cdn[cdn_type] = (cdn_dom, f"{base_path}/{fb_subpath}")

            for cdn_type in ("cdn_yandex", "cdn_turboflare"):
                if exit_added >= exit_budget or len(outbounds) >= AUTO_MAX_OUTBOUNDS:
                    break
                if cdn_type not in chosen_per_cdn:
                    continue
                cdn_dom, loc_path = chosen_per_cdn[cdn_type]
                dedup_key = (cdn_dom, 443, loc_path)
                if dedup_key in seen_targets:
                    continue
                seen_targets.add(dedup_key)
                extra_dict, fp, alpn_list = WhiteInternetService.resolve_xhttp_client_params(
                    cdn_type=cdn_type, node_extra=extra, client_type=client_type
                )
                tag = f"proxy-bi-{hub.id}-{cdn_type}-{tag_loc}" if tag_loc else f"proxy-bi-{hub.id}-{cdn_type}"
                cost_val = prim_cost if hub.id == primary_hub_id else alt_cost
                if cost_val > 0:
                    tag_costs[tag] = cost_val
                outbounds.append(
                    _build_xhttp_tls_outbound(
                        tag,
                        uuid_str=eff_uuid,
                        address=cdn_dom,
                        port=443,
                        sni=cdn_dom,
                        path=loc_path,
                        fp=fp,
                        alpn=alpn_list,
                        extra_dict=extra_dict,
                    )
                )
                exit_added += 1

    eff_remarks = (remarks or "").strip()[:120] or AUTO_BI_REMARKS
    return _build_auto_full_config(
        remarks=eff_remarks,
        proxy_outbounds=outbounds,
        tag_costs=tag_costs,
        ping_url=ping_url,
        server_description=server_description,
    )


def _parse_fragment_config(pkt_raw: str, len_raw: str, int_raw: str) -> dict[str, str]:
    """Normalize fragment parameters from Happ or explicit URI query args."""
    clean_pkt = pkt_raw.strip().lower()
    pkt = clean_pkt if clean_pkt in VALID_FRAGMENT_PACKETS else DEFAULT_FRAGMENT_PACKETS
    try:
        f_len = normalize_int_or_range(len_raw, min_val=1, max_val=1500) or DEFAULT_FRAGMENT_LENGTH
    except ValueError:
        f_len = DEFAULT_FRAGMENT_LENGTH
    try:
        f_int = normalize_int_or_range(int_raw, min_val=1, max_val=500) or DEFAULT_FRAGMENT_INTERVAL
    except ValueError:
        f_int = DEFAULT_FRAGMENT_INTERVAL
    return {"length": f_len, "interval": f_int, "packets": pkt}


def _parse_vless_uri_to_entry(
    raw_link: str, index: int, *, client_type: str = "incy"
) -> tuple[str, str | None, dict[str, Any]]:
    """Parse one generated vless:// link into (remarks, server_description, Xray outbound)."""
    parsed = urllib.parse.urlsplit(raw_link)
    uuid_str = urllib.parse.unquote(parsed.username or "")
    address = parsed.hostname or "127.0.0.1"
    port = parsed.port or 443
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    frag_raw = parsed.fragment or ""
    remarks_part, _, frag_qs_raw = frag_raw.partition("?")
    remarks = urllib.parse.unquote(remarks_part).strip() or f"Server {index}"
    server_desc: str | None = None
    if frag_qs_raw:
        for param in frag_qs_raw.split("&"):
            p_key, _, p_val = param.partition("=")
            if p_key == "serverDescription" and p_val:
                raw_desc = urllib.parse.unquote(p_val)
                try:
                    server_desc = base64.b64decode(raw_desc).decode("utf-8").strip() or None
                except Exception:
                    server_desc = None
                break

    def _q(key: str, default: str = "") -> str:
        vals = qs.get(key)
        return vals[0] if vals else default

    net_type = _q("type", "tcp").strip().lower()
    security = _q("security", "tls").strip().lower() or "tls"
    fp = resolve_client_fingerprint(
        _q("fp", VLESS_TLS_FINGERPRINT),
        client_type=client_type,
        default=VLESS_TLS_FINGERPRINT,
    )
    sni = _q("sni", address).strip() or address
    alpn_raw = _q("alpn", "http/1.1")
    alpn_list = [p.strip() for p in alpn_raw.split(",") if p.strip()] or ["http/1.1"]
    tag = f"manual-{index}"

    if net_type == "xhttp":
        path = urllib.parse.unquote(_q("path", DEFAULT_WHITE_INTERNET_PATH))
        extra_raw = urllib.parse.unquote(_q("extra", "{}"))
        try:
            extra_dict = json.loads(extra_raw)
            if not isinstance(extra_dict, dict):
                extra_dict = {}
        except Exception:
            extra_dict = {}
        host = urllib.parse.unquote(_q("host", "")).strip() or None
        outbound = _build_xhttp_tls_outbound(
            tag,
            uuid_str=uuid_str,
            address=address,
            port=port,
            sni=sni,
            path=path,
            fp=fp,
            alpn=alpn_list,
            extra_dict=extra_dict,
            host=host,
        )
        return remarks, server_desc, outbound

    frag_cfg: dict[str, str] | None = None
    happ_frag = _q("fragment", "").strip()
    if happ_frag:
        parts = [p.strip() for p in happ_frag.split(",")]
        if len(parts) >= 3:
            frag_cfg = _parse_fragment_config(parts[2], parts[0], parts[1])
    elif _q("fragmentPackets") or _q("fragmentLength") or _q("fragmentInterval"):
        frag_cfg = _parse_fragment_config(
            _q("fragmentPackets", DEFAULT_FRAGMENT_PACKETS),
            _q("fragmentLength"),
            _q("fragmentInterval"),
        )

    default_flow = "" if security == "none" else "xtls-rprx-vision"
    flow = _q("flow", default_flow).strip()
    outbound = _build_tcp_tls_outbound(
        tag,
        uuid_str=uuid_str,
        address=address,
        port=port,
        sni=sni,
        fp=fp,
        alpn=alpn_list,
        flow=flow,
        security=security,
        frag_cfg=frag_cfg,
    )
    return remarks, server_desc, outbound


def _build_manual_json_entry(link: str, index: int, *, is_happ: bool) -> dict[str, Any]:
    remarks, server_desc, outbound = _parse_vless_uri_to_entry(
        link, index, client_type=("happ" if is_happ else "incy")
    )
    dns_cfg, routing_rules = _build_dns_and_routing_rules(
        [outbound], proxy_target={"outboundTag": outbound["tag"]}
    )
    meta = {"serverDescription": server_desc} if server_desc else None
    return {
        "remarks": remarks,
        **({"meta": meta} if meta else {}),
        "log": {"loglevel": "warning"},
        "dns": dns_cfg,
        "inbounds": copy.deepcopy(list(_AUTO_INBOUNDS)),
        "outbounds": [
            outbound,
            *copy.deepcopy(list(_TAIL_OUTBOUNDS)),
        ],
        "routing": {
            "domainStrategy": "AsIs",
            "rules": routing_rules,
        },
    }


def build_subscription_json_array(
    *,
    ordered_items: list[dict[str, Any] | str],
    is_happ: bool,
) -> str:
    """Serialize ordered Auto Full Config card(s) and manual links into a JSON array."""
    entries: list[dict[str, Any]] = []
    manual_idx = 0
    for item in ordered_items:
        if isinstance(item, dict):
            entries.append(item)
            continue
        if isinstance(item, str) and item.startswith(f"{VLESS_PROTOCOL}://"):
            manual_idx += 1
            entries.append(_build_manual_json_entry(item, manual_idx, is_happ=is_happ))

    return json.dumps(entries, ensure_ascii=False, separators=(",", ":"))


__all__ = [
    "AUTO_BI_REMARKS",
    "AUTO_SERVER_DESCRIPTION",
    "AUTO_STD_REMARKS",
    "build_bi_auto_card",
    "build_standard_auto_card",
    "build_subscription_json_array",
]
