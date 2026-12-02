"""Builds Full Xray JSON Auto-selection cards and subscription JSON arrays for INCY & Happ."""

from __future__ import annotations

import base64
import copy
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
    XRAY_PROTOCOL,
    normalize_int_or_range,
    resolve_client_fingerprint,
)
from config.enums import ServerHealthState, ServerLifecycleStatus
from database.models import Server, VlessSubscription, WhiteInternetSubscription
from database.repositories import servers_repo
from database.repositories.servers_repo import get_server_role
from services.vless_subscription_service import VlessSubscriptionService
from services.white_internet_service import WhiteInternetService
from utils.security import normalize_public_domain

_FQDN_REGEX = re.compile(
    r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$"
)

AUTO_STD_REMARKS = "⚡ Авто · Стандарт"
AUTO_BI_REMARKS = "⚡ Авто · БЕЛЫЙ ИНТЕРНЕТ"
AUTO_SERVER_DESCRIPTION = "Автовыбор канала"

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
    frag_cfg: dict[str, str] | None = None,
) -> dict[str, Any]:
    user_obj: dict[str, Any] = {"id": uuid_str, "encryption": "none"}
    if flow:
        user_obj["flow"] = flow
    stream: dict[str, Any] = {
        "network": "tcp",
        "security": "tls",
        "tlsSettings": {
            "serverName": sni,
            "fingerprint": fp or DEFAULT_VLESS_TLS_FINGERPRINT,
            "alpn": alpn if alpn else ["http/1.1"],
        },
    }
    fm = _fragment_finalmask(frag_cfg)
    if fm:
        stream["finalmask"] = fm
    return {
        "tag": tag,
        "protocol": VLESS_PROTOCOL,
        "settings": {
            "vnext": [
                {
                    "address": address,
                    "port": int(port),
                    "users": [user_obj],
                }
            ]
        },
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
) -> dict[str, Any]:
    return {
        "tag": tag,
        "protocol": VLESS_PROTOCOL,
        "settings": {
            "vnext": [
                {
                    "address": address,
                    "port": int(port),
                    "users": [{"id": uuid_str, "encryption": "none"}],
                }
            ]
        },
        "streamSettings": {
            "network": "xhttp",
            "security": "tls",
            "tlsSettings": {
                "serverName": sni,
                "fingerprint": fp or DEFAULT_VLESS_TLS_FINGERPRINT,
                "alpn": alpn or ["h2", "http/1.1"],
            },
            "xhttpSettings": {
                "path": path,
                "mode": str(extra_dict.get("mode") or "packet-up"),
                "extra": extra_dict,
            },
        },
    }


def _build_auto_full_config(
    *,
    remarks: str,
    proxy_outbounds: list[dict[str, Any]],
    primary_tag: str | None,
    ping_url: str,
    server_description: str | None = None,
) -> dict[str, Any] | None:
    """Assemble Full Xray config JSON with leastLoad + cost priority for alternative hubs."""
    if len(proxy_outbounds) < 2:
        return None

    alt_outbounds = [ob for ob in proxy_outbounds if ob.get("tag") != primary_tag]
    prim_outbounds = [ob for ob in proxy_outbounds if ob.get("tag") == primary_tag]
    ordered = [*alt_outbounds, *prim_outbounds]
    fallback_tag = ordered[0]["tag"]

    costs: list[dict[str, Any]] = []
    if primary_tag and prim_outbounds:
        # Variant A: weight 10000 (100x RTTDeviation) + no baselines with expected=1 ensures
        # leastLoad deterministically picks alt hubs first and keeps the primary hub strictly last.
        costs.append({"match": primary_tag, "value": 10000, "regexp": False})

    strategy_settings: dict[str, Any] = {
        "expected": 1,
        "maxRTT": "3s",
        "tolerance": 0.2,
    }
    if costs:
        strategy_settings["costs"] = costs

    eff_desc = AUTO_SERVER_DESCRIPTION if server_description is None else str(server_description).strip()[:30]
    return {
        "remarks": remarks,
        **({"meta": {"serverDescription": eff_desc}} if eff_desc else {}),
        "log": {"loglevel": "warning"},
        "stats": {},
        "inbounds": copy.deepcopy(list(_AUTO_INBOUNDS)),
        "outbounds": [
            *ordered,
            {"tag": "direct", "protocol": "freedom"},
            {"tag": "block", "protocol": "blackhole"},
        ],
        "routing": {
            "domainStrategy": "AsIs",
            "rules": [
                {"type": "field", "ip": list(_LOCAL_BYPASS_CIDRS), "outboundTag": "direct"},
                {"type": "field", "network": "tcp,udp", "balancerTag": "auto-balancer"},
            ],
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
    include_test_nodes: bool = False,
    ping_url: str = DEFAULT_AUTO_PING_URL,
    client_type: str = "incy",
    remarks: str | None = None,
    server_description: str | None = None,
) -> dict[str, Any] | None:
    """Build Full Xray JSON Auto card across eligible Standard ru_hubs."""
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
    primary_hub, _selected, eligible = VlessSubscriptionService.select_standard_hubs(
        ru_hubs, eff_uuid, include_test_nodes=include_test_nodes
    )
    if len(eligible) < 2:
        return None

    sorted_hubs = sorted(eligible, key=servers_repo.server_priority_sort_key)
    if primary_hub and primary_hub in sorted_hubs:
        ordered_candidates = [h for h in sorted_hubs if h != primary_hub][: AUTO_MAX_OUTBOUNDS - 1]
        ordered_candidates.append(primary_hub)
    else:
        ordered_candidates = sorted_hubs[:AUTO_MAX_OUTBOUNDS]

    exit_source = exit_nodes if exit_nodes is not None else discovered_exits
    active_exits = [
        ex
        for ex in exit_source
        if (
            ex.is_active
            and ex.health_state == ServerHealthState.ONLINE
            and getattr(ex, "lifecycle_status", None) in (None, ServerLifecycleStatus.ACTIVE)
            and get_server_role(ex) == "exit_node"
            and (ex.extra_data or {}).get("in_standard") is not False
        )
    ]
    primary_exit = active_exits[0] if active_exits else None
    primary_loc_code = ""
    primary_explicit_sni = ""
    target_uuid = eff_uuid
    if primary_exit is not None:
        ex_extra = primary_exit.extra_data if isinstance(primary_exit.extra_data, dict) else {}
        primary_loc_code = str(ex_extra.get("location_code") or f"exit{primary_exit.id}").strip().lower()
        primary_explicit_sni = str(ex_extra.get("std_sni") or "").strip().lower()
        try:
            target_uuid = str(uuid.uuid5(uuid.UUID(eff_uuid), primary_loc_code))
        except Exception:
            target_uuid = eff_uuid

    outbounds: list[dict[str, Any]] = []
    primary_tag: str | None = None
    for hub in ordered_candidates:
        hub_extra = hub.extra_data if isinstance(hub.extra_data, dict) else {}
        domain = str(hub_extra.get("domain") or hub_extra.get("vless_domain") or "").strip().lower()
        if not domain or not _FQDN_REGEX.match(domain):
            continue
        port, fp = VlessSubscriptionService._resolve_port_and_fp(hub_extra, client_type=client_type)
        frag_cfg = VlessSubscriptionService._resolve_fragment_settings(hub_extra)
        sni_routes = VlessSubscriptionService._extract_sni_routes(hub_extra)
        route_by_code = {r["bridge_code"]: r["sni"] for r in sni_routes}
        target_sni = primary_explicit_sni or route_by_code.get(primary_loc_code, "") or domain
        tag = f"proxy-std-{hub.id}"
        if primary_hub is not None and hub.id == primary_hub.id:
            primary_tag = tag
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
        primary_tag=primary_tag,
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
) -> dict[str, Any] | None:
    """Build Full Xray JSON Auto card across ready BI ru_hubs x active CDNs."""
    if not ready_hubs:
        return None

    eff_uuid = client_uuid or subscription.uuid
    preferred_loc = ""
    if exit_nodes:
        for ex in exit_nodes:
            if (
                ex.is_active
                and ex.health_state == ServerHealthState.ONLINE
                and getattr(ex, "lifecycle_status", None) in (None, ServerLifecycleStatus.ACTIVE)
                and get_server_role(ex) == "exit_node"
                and bool((ex.extra_data or {}).get("in_white_internet", False))
            ):
                preferred_loc = str((ex.extra_data or {}).get("location_code") or f"exit{ex.id}").strip().lower()
                if preferred_loc:
                    break

    prod_ready = [h for h in ready_hubs if not bool((h.extra_data or {}).get("test_only"))]
    primary_hub = prod_ready[0] if prod_ready else ready_hubs[0]
    primary_hub_id = primary_hub.id
    # Place non-primary (including test_only) hubs first so Variant A puts the primary prod hub last.
    hub_order = [*[h for h in ready_hubs if h.id != primary_hub_id], primary_hub]

    outbounds: list[dict[str, Any]] = []
    primary_tag: str | None = None
    seen_targets: set[tuple[str, int, str]] = set()

    for hub in hub_order:
        extra = hub.extra_data if isinstance(hub.extra_data, dict) else {}
        cdn_domains = extra.get("cdn_domains") if isinstance(extra.get("cdn_domains"), dict) else {}
        default_cdn = normalize_public_domain(cdn_domains.get("cdn_yandex") or extra.get("cdn_domain"))
        turboflare_cdn = normalize_public_domain(cdn_domains.get("cdn_turboflare") or extra.get("turboflare_domain"))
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
                if preferred_loc and loc_code == preferred_loc:
                    chosen_per_cdn[cdn_type] = (cdn_dom, loc_path)
                elif not loc_code and cdn_type not in fallback_per_cdn:
                    fallback_per_cdn[cdn_type] = (cdn_dom, loc_path)
                elif cdn_type not in fallback_per_cdn:
                    fallback_per_cdn[cdn_type] = (cdn_dom, loc_path)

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
            tag = f"proxy-bi-{hub.id}-{cdn_type}"
            if hub.id == primary_hub_id and primary_tag is None:
                primary_tag = tag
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
            if len(outbounds) >= AUTO_MAX_OUTBOUNDS:
                break
        if len(outbounds) >= AUTO_MAX_OUTBOUNDS:
            break

    eff_remarks = (remarks or "").strip()[:120] or AUTO_BI_REMARKS
    return _build_auto_full_config(
        remarks=eff_remarks,
        proxy_outbounds=outbounds,
        primary_tag=primary_tag,
        ping_url=ping_url,
        server_description=server_description,
    )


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
        frag_qs = urllib.parse.parse_qs(frag_qs_raw)
        raw_desc = (frag_qs.get("serverDescription") or [""])[0]
        if raw_desc:
            try:
                server_desc = base64.b64decode(raw_desc).decode("utf-8").strip() or None
            except Exception:
                server_desc = None

    def _q(key: str, default: str = "") -> str:
        vals = qs.get(key)
        return vals[0] if vals else default

    net_type = _q("type", "tcp").strip().lower()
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
        )
        return remarks, server_desc, outbound

    frag_cfg: dict[str, str] | None = None
    happ_frag = _q("fragment", "").strip()
    if happ_frag:
        parts = [p.strip() for p in happ_frag.split(",")]
        if len(parts) >= 3:
            pkt = parts[2].lower() if parts[2].lower() in VALID_FRAGMENT_PACKETS else DEFAULT_FRAGMENT_PACKETS
            try:
                f_len = normalize_int_or_range(parts[0], min_val=1, max_val=1500) or DEFAULT_FRAGMENT_LENGTH
            except ValueError:
                f_len = DEFAULT_FRAGMENT_LENGTH
            try:
                f_int = normalize_int_or_range(parts[1], min_val=1, max_val=500) or DEFAULT_FRAGMENT_INTERVAL
            except ValueError:
                f_int = DEFAULT_FRAGMENT_INTERVAL
            frag_cfg = {"length": f_len, "interval": f_int, "packets": pkt}
    elif _q("fragmentPackets") or _q("fragmentLength") or _q("fragmentInterval"):
        pkt_raw = _q("fragmentPackets", DEFAULT_FRAGMENT_PACKETS).strip().lower()
        pkt = pkt_raw if pkt_raw in VALID_FRAGMENT_PACKETS else DEFAULT_FRAGMENT_PACKETS
        try:
            f_len = (
                normalize_int_or_range(_q("fragmentLength"), min_val=1, max_val=1500)
                or DEFAULT_FRAGMENT_LENGTH
            )
        except ValueError:
            f_len = DEFAULT_FRAGMENT_LENGTH
        try:
            f_int = (
                normalize_int_or_range(_q("fragmentInterval"), min_val=1, max_val=500)
                or DEFAULT_FRAGMENT_INTERVAL
            )
        except ValueError:
            f_int = DEFAULT_FRAGMENT_INTERVAL
        frag_cfg = {"length": f_len, "interval": f_int, "packets": pkt}

    flow = _q("flow", "xtls-rprx-vision").strip()
    outbound = _build_tcp_tls_outbound(
        tag,
        uuid_str=uuid_str,
        address=address,
        port=port,
        sni=sni,
        fp=fp,
        alpn=alpn_list,
        flow=flow,
        frag_cfg=frag_cfg,
    )
    return remarks, server_desc, outbound


def _build_manual_json_entry(link: str, index: int, *, is_happ: bool) -> dict[str, Any]:
    remarks, server_desc, outbound = _parse_vless_uri_to_entry(
        link, index, client_type=("happ" if is_happ else "incy")
    )
    meta = {"serverDescription": server_desc} if server_desc else None
    if is_happ:
        return {
            "remarks": remarks,
            **({"meta": meta} if meta else {}),
            "log": {"loglevel": "warning"},
            "inbounds": copy.deepcopy(list(_AUTO_INBOUNDS)),
            "outbounds": [
                outbound,
                {"tag": "direct", "protocol": "freedom"},
                {"tag": "block", "protocol": "blackhole"},
            ],
            "routing": {
                "domainStrategy": "AsIs",
                "rules": [
                    {"type": "field", "ip": list(_LOCAL_BYPASS_CIDRS), "outboundTag": "direct"},
                    {"type": "field", "network": "tcp,udp", "outboundTag": outbound["tag"]},
                ],
            },
        }
    return {
        "remarks": remarks,
        **({"meta": meta} if meta else {}),
        "outbounds": [outbound],
    }


def build_subscription_json_array(
    *,
    auto_cards: list[dict[str, Any]] = (),
    manual_links: list[str] = (),
    is_happ: bool,
    ordered_items: list[dict[str, Any] | str] | None = None,
) -> str:
    """Serialize Auto Full Config card(s) + manual links in exact display order."""
    entries: list[dict[str, Any]] = []
    source_items: list[dict[str, Any] | str] = (
        list(ordered_items) if ordered_items is not None else [*auto_cards, *manual_links]
    )
    manual_idx = 0
    for item in source_items:
        if isinstance(item, dict):
            entries.append(item)
            continue
        if isinstance(item, str) and (
            item.startswith(f"{VLESS_PROTOCOL}://") or item.startswith(f"{XRAY_PROTOCOL}://")
        ):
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
