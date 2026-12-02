"""Service for standard VLESS subscriptions, link generation, and node synchronization."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
from typing import Any
import urllib.parse
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from bot import texts
from config.constants import (
    DEFAULT_FRAGMENT_INTERVAL,
    DEFAULT_FRAGMENT_LENGTH,
    DEFAULT_FRAGMENT_PACKETS,
    DEFAULT_WHITE_INTERNET_PATH,
    VALID_FRAGMENT_PACKETS,
    VLESS_TLS_FINGERPRINT,
    normalize_int_or_range,
    resolve_client_fingerprint,
)
from config.enums import ServerHealthState, ServerLifecycleStatus
from database.models import Server, User, VlessSubscription, WhiteInternetSubscription
from database.repositories import vless_subscription_repo
from database.repositories.servers_repo import (
    get_server_load_score,
    get_server_role,
    has_server_ingress_problem,
)
from services.xray_node_client import XrayNodeClient
from utils.datetime_helpers import now_utc
from utils.security import normalize_public_domain

logger = logging.getLogger(__name__)

_BACKGROUND_TASKS: set[asyncio.Task] = set()


async def cancel_vless_background_tasks() -> None:
    """Cancel and drain in-flight VLESS background synchronization tasks."""
    tasks = list(_BACKGROUND_TASKS)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

_FQDN_REGEX = re.compile(
    r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$"
)


class VlessSubscriptionService:
    """Business logic for standard VLESS subscriptions."""

    _ACTIVE_SERVER_SYNCS: set[int] = set()
    SUBSCRIPTION_ORDER_SETTING_KEY = "subscription_server_order"
    _SUBSCRIPTION_ROUTE_KEY_RE = re.compile(
        r"^(?:auto:(?:standard|bi)|exit:([1-9]\d*):(standard|cdn_yandex|cdn_turboflare))$"
    )

    @classmethod
    def parse_subscription_server_order(cls, raw: str | list | None) -> list[str]:
        """Parse and sanitize persisted subscription route order list."""
        items: object = raw
        if isinstance(raw, str):
            clean_str = raw.strip()
            if not clean_str:
                return []
            try:
                items = json.loads(clean_str)
            except Exception:
                return []
        if not isinstance(items, list):
            return []
        result: list[str] = []
        seen: set[str] = set()
        for item in items:
            key = str(item or "").strip()
            if cls._SUBSCRIPTION_ROUTE_KEY_RE.match(key) and key not in seen:
                seen.add(key)
                result.append(key)
        return result

    @classmethod
    def serialize_subscription_server_order(cls, keys: list[str]) -> str:
        """Normalize and encode route order keys as compact JSON."""
        return json.dumps(cls.parse_subscription_server_order(keys), separators=(",", ":"))

    @staticmethod
    def sort_subscription_entries(
        entries: list[tuple[str | None, Any]],
        custom_order: list[str] | None,
        *,
        fallback_first_keys: set[str] | None = None,
    ) -> list[Any]:
        """Sort keyed feed items preserving custom order and placing unranked Auto cards above their contour."""
        if not custom_order:
            return [payload for _, payload in entries]
        rank_map = {key: idx for idx, key in enumerate(custom_order)}
        first_keys = fallback_first_keys or set()

        ranked: list[tuple[str | None, Any]] = []
        unranked_auto: list[tuple[str | None, Any]] = []
        unranked_rest: list[tuple[str | None, Any]] = []
        unkeyed: list[tuple[str | None, Any]] = []

        for item in entries:
            route_key, _ = item
            if route_key is None:
                unkeyed.append(item)
            elif route_key in rank_map:
                ranked.append(item)
            elif route_key in first_keys:
                unranked_auto.append(item)
            else:
                unranked_rest.append(item)

        ranked.sort(key=lambda item: rank_map[item[0]])  # type: ignore[index]
        ordered: list[tuple[str | None, Any]] = [*ranked, *unranked_rest]

        for auto_key, auto_payload in unranked_auto:
            if auto_key == "auto:standard":
                ins = next(
                    (i for i, (k, _) in enumerate(ordered) if k and k.endswith(":standard")),
                    0,
                )
            elif auto_key == "auto:bi":
                ins = next(
                    (
                        i
                        for i, (k, _) in enumerate(ordered)
                        if k and (k.endswith(":cdn_yandex") or k.endswith(":cdn_turboflare"))
                    ),
                    None,
                )
                if ins is None:
                    std_positions = [
                        i
                        for i, (k, _) in enumerate(ordered)
                        if k == "auto:standard" or (k and k.endswith(":standard"))
                    ]
                    ins = (std_positions[-1] + 1) if std_positions else 0
            else:
                ins = 0
            ordered.insert(ins, (auto_key, auto_payload))

        return [payload for _, payload in [*ordered, *unkeyed]]

    @classmethod
    def sort_subscription_link_entries(
        cls,
        entries: list[tuple[str | None, str]],
        custom_order: list[str] | None,
    ) -> list[str]:
        """Sort keyed feed link entries according to custom_order while preserving fallback positions."""
        return cls.sort_subscription_entries(entries, custom_order)

    @staticmethod
    def _build_vless_fragment(
        flag: str | None,
        raw_name: str,
        badge_raw: str | None = None,
        *,
        suffix: str = "",
    ) -> str:
        clean_flag = (flag or "🌐").strip()
        clean_name = str(raw_name or "")
        clean_name = re.sub(r"(?i)\s*\bexit\b", "", clean_name)
        for ch in ("?", "&", "\r", "\n"):
            clean_name = clean_name.replace(ch, " ")
        clean_name = clean_name.strip()
        if clean_flag and not clean_name.startswith(clean_flag):
            label = f"{clean_flag} {clean_name}".strip()
        else:
            label = clean_name
        if suffix and not label.endswith(suffix):
            label = f"{label} {suffix}".strip()

        quoted_label = urllib.parse.quote(label)
        # INCY renders vector flag when emoji is the first character after #
        # and displays serverDescription badge via ?serverDescription=base64(UTF-8)
        if badge_raw and str(badge_raw).strip() and str(badge_raw).strip().lower() != "none":
            clean_badge = str(badge_raw).strip()[:30]
            b64_badge = base64.b64encode(clean_badge.encode("utf-8")).decode("utf-8")
            return f"{quoted_label}?serverDescription={b64_badge}"
        return quoted_label

    @staticmethod
    def _resolve_port_and_fp(extra: dict, *, client_type: str = "incy") -> tuple[int, str]:
        raw_port = extra.get("vless_port", 443)
        try:
            port = int(raw_port) if raw_port is not None else 443
            if not (1 <= port <= 65535):
                port = 443
        except (ValueError, TypeError):
            port = 443

        raw_fp = extra.get("fp") or extra.get("fingerprint") or ""
        fp = resolve_client_fingerprint(str(raw_fp), client_type=client_type, default=VLESS_TLS_FINGERPRINT)
        return port, fp

    @staticmethod
    def _resolve_fragment_settings(extra: dict) -> dict[str, str] | None:
        if not bool(extra.get("fragment_enabled", False)):
            return None
        packets_raw = str(extra.get("fragment_packets") or "").strip().lower()
        packets = packets_raw if packets_raw in VALID_FRAGMENT_PACKETS else DEFAULT_FRAGMENT_PACKETS
        try:
            length = (
                normalize_int_or_range(extra.get("fragment_length"), min_val=1, max_val=1500)
                or DEFAULT_FRAGMENT_LENGTH
            )
        except ValueError:
            length = DEFAULT_FRAGMENT_LENGTH
        try:
            interval = (
                normalize_int_or_range(extra.get("fragment_interval"), min_val=1, max_val=500)
                or DEFAULT_FRAGMENT_INTERVAL
            )
        except ValueError:
            interval = DEFAULT_FRAGMENT_INTERVAL
        return {"packets": packets, "length": length, "interval": interval}

    @staticmethod
    def _append_fragment_query(
        query: str,
        frag: dict[str, str] | None,
        *,
        client_type: str = "incy",
    ) -> str:
        if not frag:
            return query
        if str(client_type or "").strip().lower() == "happ":
            spec = urllib.parse.quote(f"{frag['length']},{frag['interval']},{frag['packets']}", safe="")
            return f"{query}&fragment={spec}"
        return (
            f"{query}"
            f"&fragmentPackets={urllib.parse.quote(frag['packets'], safe='')}"
            f"&fragmentLength={urllib.parse.quote(frag['length'], safe='')}"
            f"&fragmentInterval={urllib.parse.quote(frag['interval'], safe='')}"
        )

    @staticmethod
    def select_standard_hubs(
        ru_hubs: list[Server],
        eff_uuid: str,
        *,
        include_test_nodes: bool = False,
    ) -> tuple[Server | None, list[Server], list[Server]]:
        """Return (primary_prod_hub, manual_selected_hubs, all_eligible_hubs)."""
        eligible = [
            s
            for s in ru_hubs
            if include_test_nodes or not bool((s.extra_data or {}).get("test_only"))
        ]
        if not eligible:
            return None, [], []
        prod_hubs = [s for s in eligible if not bool((s.extra_data or {}).get("test_only"))]
        test_hubs = [s for s in eligible if bool((s.extra_data or {}).get("test_only"))]
        pool = prod_hubs or test_hubs
        healthy_pool = (
            [s for s in pool if not has_server_ingress_problem(s) and get_server_load_score(s) < 85.0]
            or [s for s in pool if not has_server_ingress_problem(s)]
            or [s for s in pool if get_server_load_score(s) < 85.0]
            or pool
        )
        hub_idx = int(hashlib.md5(eff_uuid.encode()).hexdigest(), 16) % len(healthy_pool)
        primary_hub = healthy_pool[hub_idx]
        selected: list[Server] = [primary_hub]
        if include_test_nodes:
            for th in test_hubs:
                if th not in selected:
                    selected.append(th)
        return primary_hub, selected, eligible

    @staticmethod
    def _extract_sni_routes(extra: dict) -> list[dict[str, str]]:
        raw = extra.get("sni_routes")
        if not isinstance(raw, list):
            links_d = extra.get("links")
            if isinstance(links_d, dict):
                std_d = links_d.get("standard")
                if isinstance(std_d, dict):
                    raw = std_d.get("sni_routes")
        if not isinstance(raw, list):
            return []
        routes: list[dict[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            sni = str(item.get("sni") or "").strip().lower()
            bridge_code = str(item.get("bridge_code") or "").strip().lower()
            if sni and bridge_code and _FQDN_REGEX.match(sni):
                routes.append({"sni": sni, "bridge_code": bridge_code})
        return routes

    @staticmethod
    def generate_vless_links(
        subscription: VlessSubscription,
        servers: list[Server],
        exit_nodes: list[Server] | None = None,
        client_uuid: str | None = None,
        *,
        include_test_nodes: bool = False,
        client_type: str = "incy",
    ) -> list[str]:
        """Generate VLESS TLS xtls-rprx-vision links.

        Never emits direct links to eu_hub or exit_node.
        For v2 ru_hubs, routes Standard traffic via ru_hub sni_routes (or exit_node.std_sni)
        on port 443 while displaying exit_node name and flag.
        """
        return [
            link
            for _, link in VlessSubscriptionService.generate_vless_link_entries(
                subscription,
                servers,
                exit_nodes=exit_nodes,
                client_uuid=client_uuid,
                include_test_nodes=include_test_nodes,
                client_type=client_type,
            )
        ]

    @staticmethod
    def generate_vless_link_entries(
        subscription: VlessSubscription,
        servers: list[Server],
        exit_nodes: list[Server] | None = None,
        client_uuid: str | None = None,
        *,
        include_test_nodes: bool = False,
        client_type: str = "incy",
    ) -> list[tuple[str | None, str]]:
        """Generate keyed `(route_key, link)` tuples for Standard VLESS TLS routes."""
        entries: list[tuple[str | None, str]] = []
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
                srv_extra = srv.extra_data if isinstance(srv.extra_data, dict) else {}
                srv_domain = str(srv_extra.get("domain") or srv_extra.get("vless_domain") or "").strip().lower()
                if srv_domain and _FQDN_REGEX.match(srv_domain):
                    ru_hubs.append(srv)
            elif role == "exit_node":
                discovered_exits.append(srv)

        active_exits: list[Server] = []
        exit_source = exit_nodes if exit_nodes is not None else discovered_exits
        for ex in exit_source:
            if (
                not ex.is_active
                or ex.health_state != ServerHealthState.ONLINE
                or getattr(ex, "lifecycle_status", None) not in (None, ServerLifecycleStatus.ACTIVE)
                or get_server_role(ex) != "exit_node"
            ):
                continue
            active_exits.append(ex)

        seen_links: set[str] = set()
        eff_uuid = client_uuid or subscription.uuid

        _primary_hub, selected_hubs, _eligible_hubs = VlessSubscriptionService.select_standard_hubs(
            ru_hubs, eff_uuid, include_test_nodes=include_test_nodes
        )

        for hub in selected_hubs:
            hub_extra = hub.extra_data if isinstance(hub.extra_data, dict) else {}
            is_test_hub = bool(hub_extra.get("test_only"))
            test_suffix = f"[TEST {hub.name[:16]}]" if is_test_hub else ""
            port, fp = VlessSubscriptionService._resolve_port_and_fp(hub_extra, client_type=client_type)
            frag_cfg = VlessSubscriptionService._resolve_fragment_settings(hub_extra)
            domain = str(hub_extra.get("domain") or hub_extra.get("vless_domain") or "").strip().lower()
            if not domain or not _FQDN_REGEX.match(domain):
                continue
            sni_routes = VlessSubscriptionService._extract_sni_routes(hub_extra)
            route_by_code = {r["bridge_code"]: r["sni"] for r in sni_routes}

            if active_exits:
                seen_loc_codes: set[str] = set()
                for ex in active_exits:
                    ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
                    if ex_extra.get("in_standard") is False:
                        continue
                    loc_code = str(ex_extra.get("location_code") or f"exit{ex.id}").strip().lower()
                    if loc_code in seen_loc_codes and getattr(ex, "id", None) is not None:
                        loc_code = f"{loc_code}-{ex.id}"
                    seen_loc_codes.add(loc_code)
                    fragment = VlessSubscriptionService._build_vless_fragment(
                        ex.country_flag,
                        ex_extra.get("vless_name") or ex.name,
                        ex_extra.get("server_description"),
                        suffix=test_suffix,
                    )
                    explicit_sni = str(ex_extra.get("std_sni") or "").strip().lower()
                    target_sni = explicit_sni or route_by_code.get(loc_code, "") or domain
                    try:
                        loc_uuid = str(uuid.uuid5(uuid.UUID(eff_uuid), loc_code))
                    except Exception:
                        loc_uuid = eff_uuid
                    query = VlessSubscriptionService._append_fragment_query(
                        f"encryption=none&security=tls&sni={target_sni}&alpn=http/1.1&fp={fp}"
                        f"&type=tcp&flow=xtls-rprx-vision",
                        frag_cfg,
                        client_type=client_type,
                    )
                    link = f"vless://{loc_uuid}@{domain}:{port}?{query}#{fragment}"
                    if link not in seen_links:
                        seen_links.add(link)
                        ex_id = getattr(ex, "id", None)
                        route_key = f"exit:{int(ex_id)}:standard" if ex_id is not None else None
                        entries.append((route_key, link))
            else:
                fragment = VlessSubscriptionService._build_vless_fragment(
                    hub.country_flag,
                    hub_extra.get("vless_name") or hub.name,
                    hub_extra.get("server_description"),
                    suffix=test_suffix,
                )
                query = VlessSubscriptionService._append_fragment_query(
                    f"encryption=none&security=tls&sni={domain}&alpn=http/1.1&fp={fp}"
                    f"&type=tcp&flow=xtls-rprx-vision",
                    frag_cfg,
                    client_type=client_type,
                )
                link = f"vless://{eff_uuid}@{domain}:{port}?{query}#{fragment}"
                if link not in seen_links:
                    seen_links.add(link)
                    entries.append((None, link))

        return entries

    @staticmethod
    def generate_bi_xhttp_links(
        subscription: WhiteInternetSubscription,
        server: Server,
        exit_nodes: list[Server] | None = None,
        *,
        client_uuid: str | None = None,
        cdn_label_mode: str = "name",
        cdn_yandex_label: str = "Yandex",
        cdn_turboflare_label: str = "Turboflare",
        client_type: str = "incy",
    ) -> list[str]:
        """Generate 3-layer XHTTP links for White Internet using xhttp_locations."""
        return [
            link
            for _, link in VlessSubscriptionService.generate_bi_xhttp_link_entries(
                subscription,
                server,
                exit_nodes=exit_nodes,
                client_uuid=client_uuid,
                cdn_label_mode=cdn_label_mode,
                cdn_yandex_label=cdn_yandex_label,
                cdn_turboflare_label=cdn_turboflare_label,
                client_type=client_type,
            )
        ]

    @staticmethod
    def generate_bi_xhttp_link_entries(
        subscription: WhiteInternetSubscription,
        server: Server,
        exit_nodes: list[Server] | None = None,
        *,
        client_uuid: str | None = None,
        cdn_label_mode: str = "name",
        cdn_yandex_label: str = "Yandex",
        cdn_turboflare_label: str = "Turboflare",
        client_type: str = "incy",
    ) -> list[tuple[str | None, str]]:
        """Generate keyed `(route_key, link)` tuples for 3-layer BI XHTTP routes."""
        from services.white_internet_service import WhiteInternetService

        extra = server.extra_data if isinstance(server.extra_data, dict) else {}
        is_test_hub = bool(extra.get("test_only"))
        test_tag_suffix = f" [TEST {server.name[:16]}]" if is_test_hub else ""
        cdn_domains = extra.get("cdn_domains") if isinstance(extra.get("cdn_domains"), dict) else {}
        default_cdn = normalize_public_domain(
            cdn_domains.get("cdn_yandex")
            or extra.get("cdn_domain")
            or os.getenv("WHITE_INTERNET_CDN_DOMAIN")
        )
        turboflare_cdn = normalize_public_domain(
            cdn_domains.get("cdn_turboflare")
            or extra.get("turboflare_domain")
        )
        if not default_cdn and not turboflare_cdn:
            return []

        base_path = (
            extra.get("secret_base_path")
            or os.getenv("WHITE_INTERNET_PATH")
            or DEFAULT_WHITE_INTERNET_PATH
        )

        has_exit_filter = False
        wi_exit_meta: dict[str, dict[str, str]] = {}
        loc_code_to_exit_id: dict[str, int] = {}
        if exit_nodes:
            active_exits = [
                ex for ex in exit_nodes
                if (
                    ex.is_active
                    and ex.health_state == ServerHealthState.ONLINE
                    and getattr(ex, "lifecycle_status", None) in (None, ServerLifecycleStatus.ACTIVE)
                    and get_server_role(ex) == "exit_node"
                )
            ]
            if active_exits:
                has_exit_filter = True
                for ex in active_exits:
                    ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
                    if not bool(ex_extra.get("in_white_internet", False)):
                        continue
                    loc_code = str(ex_extra.get("location_code") or f"exit{ex.id}").strip().lower()
                    if not loc_code:
                        continue
                    if loc_code in wi_exit_meta and getattr(ex, "id", None) is not None:
                        loc_code = f"{loc_code}-{ex.id}"
                    if getattr(ex, "id", None) is not None:
                        loc_code_to_exit_id[loc_code] = int(ex.id)
                    flag = (ex.country_flag or "🌐").strip()
                    raw_name = str(ex_extra.get("vless_name") or ex.name or loc_code).strip()
                    raw_name = re.sub(r"(?i)\s*\bexit\b", "", raw_name)
                    for ch in ("?", "&", "\r", "\n"):
                        raw_name = raw_name.replace(ch, " ")
                    raw_name = raw_name.strip()
                    wi_exit_meta[loc_code] = {
                        "flag": flag,
                        "base_name": raw_name,
                        "wi_yandex_name": str(ex_extra.get("wi_yandex_name") or "").strip(),
                        "wi_yandex_badge": str(ex_extra.get("wi_yandex_badge") or "").strip()[:30],
                        "wi_turboflare_name": str(ex_extra.get("wi_turboflare_name") or "").strip(),
                        "wi_turboflare_badge": str(ex_extra.get("wi_turboflare_badge") or "").strip()[:30],
                    }

        xhttp_locations = extra.get("xhttp_locations")
        if isinstance(xhttp_locations, list) and xhttp_locations:
            entries: list[tuple[str | None, str]] = []
            by_cdn: dict[tuple[str, str], list[dict]] = {}
            direct_hub_entries: list[tuple[str, str, str]] = []
            seen_direct_hubs: set[tuple[str, str, str]] = set()
            for loc in xhttp_locations:
                if not isinstance(loc, dict) or not loc.get("path"):
                    continue
                loc_code = str(loc.get("location_code") or "").strip().lower()
                if has_exit_filter and loc_code and loc_code not in wi_exit_meta:
                    continue
                cdn_hint = str(loc.get("cdn") or "").strip().lower()
                cdn_type = "cdn_turboflare" if cdn_hint == "cdn_turboflare" else "cdn_yandex"
                loc_cdn = turboflare_cdn if cdn_type == "cdn_turboflare" else default_cdn
                if not loc_cdn:
                    continue
                loc_path = str(loc["path"])
                if loc_code:
                    by_cdn.setdefault((cdn_type, loc_cdn), []).append({
                        "code": loc_code,
                        "path": loc_path,
                    })
                elif not has_exit_filter:
                    hub_key = (cdn_type, loc_cdn, loc_path)
                    if hub_key not in seen_direct_hubs:
                        seen_direct_hubs.add(hub_key)
                        direct_hub_entries.append(hub_key)

            for (cdn_type, loc_cdn), cdn_locs in by_cdn.items():
                cdn_label = (
                    (cdn_turboflare_label or "Turboflare").strip()
                    if cdn_type == "cdn_turboflare"
                    else (cdn_yandex_label or "Yandex").strip()
                )
                eff_names: dict[str, str] = {}
                eff_badges: dict[str, str] = {}
                if wi_exit_meta:
                    for loc_code, meta in wi_exit_meta.items():
                        flag = meta["flag"]
                        custom_name = (
                            meta["wi_turboflare_name"]
                            if cdn_type == "cdn_turboflare"
                            else meta["wi_yandex_name"]
                        )
                        for ch in ("?", "&", "\r", "\n"):
                            custom_name = custom_name.replace(ch, " ")
                        custom_name = custom_name.strip()
                        if custom_name:
                            eff_names[loc_code] = (
                                f"{flag} {custom_name}".strip()
                                if (flag and not custom_name.startswith(flag))
                                else custom_name
                            )
                        else:
                            base_name = meta["base_name"]
                            base_label = (
                                f"{flag} {base_name}".strip()
                                if (flag and not base_name.startswith(flag))
                                else base_name
                            )
                            if cdn_label and cdn_label_mode == "name":
                                eff_names[loc_code] = f"{base_label} {cdn_label}".strip()
                            else:
                                eff_names[loc_code] = base_label

                        custom_badge = (
                            meta["wi_turboflare_badge"]
                            if cdn_type == "cdn_turboflare"
                            else meta["wi_yandex_badge"]
                        )
                        if custom_badge:
                            eff_badges[loc_code] = custom_badge[:30]
                        elif cdn_label and cdn_label_mode == "badge":
                            eff_badges[loc_code] = cdn_label[:30]
                elif cdn_label and cdn_label_mode == "badge":
                    for r in cdn_locs:
                        eff_badges[r["code"]] = cdn_label[:30]

                if test_tag_suffix:
                    for r in cdn_locs:
                        rc = r["code"]
                        if rc in eff_names:
                            eff_names[rc] = f"{eff_names[rc]}{test_tag_suffix}"
                        else:
                            r["name"] = f"{r.get('name') or texts.WL_VLESS_TAG}{test_tag_suffix}"

                batch_links = WhiteInternetService.generate_xhttp_links(
                    subscription,
                    cdn_domain=loc_cdn,
                    path=base_path,
                    relays=cdn_locs,
                    include_direct_hub=False,
                    relay_names=eff_names or None,
                    relay_badges=eff_badges or None,
                    cdn_type=cdn_type,
                    client_uuid=client_uuid,
                    node_extra=extra,
                    client_type=client_type,
                )
                for idx, lk in enumerate(batch_links):
                    loc_info = cdn_locs[idx] if idx < len(cdn_locs) else None
                    ex_id = loc_code_to_exit_id.get(loc_info["code"]) if isinstance(loc_info, dict) else None
                    route_key = f"exit:{ex_id}:{cdn_type}" if ex_id is not None else None
                    entries.append((route_key, lk))

            for cdn_type, loc_cdn, hub_path in direct_hub_entries:
                direct_tag = f"{texts.WL_VLESS_TAG}{test_tag_suffix}" if test_tag_suffix else None
                for lk in WhiteInternetService.generate_xhttp_links(
                    subscription,
                    cdn_domain=loc_cdn,
                    path=base_path,
                    include_direct_hub=True,
                    direct_hub_tag=direct_tag,
                    cdn_type=cdn_type,
                    direct_hub_path=hub_path,
                    client_uuid=client_uuid,
                    node_extra=extra,
                    client_type=client_type,
                ):
                    entries.append((None, lk))

            if not entries and not has_exit_filter:
                for fallback_cdn, fallback_type in (
                    (default_cdn, "cdn_yandex"),
                    (turboflare_cdn, "cdn_turboflare"),
                ):
                    if fallback_cdn:
                        direct_tag = f"{texts.WL_VLESS_TAG}{test_tag_suffix}" if test_tag_suffix else None
                        for lk in WhiteInternetService.generate_xhttp_links(
                            subscription,
                            cdn_domain=fallback_cdn,
                            path=base_path,
                            include_direct_hub=True,
                            direct_hub_tag=direct_tag,
                            cdn_type=fallback_type,
                            client_uuid=client_uuid,
                            node_extra=extra,
                            client_type=client_type,
                        ):
                            entries.append((None, lk))
            return entries

        if has_exit_filter and not wi_exit_meta:
            return []

        entries = []
        for fallback_cdn, fallback_type in (
            (default_cdn, "cdn_yandex"),
            (turboflare_cdn, "cdn_turboflare"),
        ):
            if fallback_cdn:
                direct_tag = f"{texts.WL_VLESS_TAG}{test_tag_suffix}" if test_tag_suffix else None
                for lk in WhiteInternetService.generate_xhttp_links(
                    subscription,
                    cdn_domain=fallback_cdn,
                    path=base_path,
                    include_direct_hub=True,
                    direct_hub_tag=direct_tag,
                    cdn_type=fallback_type,
                    client_uuid=client_uuid,
                    node_extra=extra,
                    client_type=client_type,
                ):
                    entries.append((None, lk))
        return entries

    @classmethod
    def ensure_synced_background(
        cls, user_id: int, is_active: bool | None = None, *, session: AsyncSession | None = None
    ) -> asyncio.Task | None:
        """Synchronize user on nodes with post-commit dispatch if session is active."""
        async def _run() -> None:
            from database.connection import session_scope
            try:
                await cls.sync_user_to_nodes(None, user_id, is_active=is_active)

                # Retry deprovisioning for any pending revoked UUIDs (short read -> HTTP -> short pop)
                async with session_scope() as read_session:
                    sub = await vless_subscription_repo.get_subscription_by_user_id(read_session, user_id)
                    if not (sub and sub.pending_revoked_uuids):
                        return
                    sub_id = sub.id
                    sub_ver = getattr(sub, "version", 1) or 1
                    rev_uuids = list(sub.pending_revoked_uuids)
                    servers = await cls.get_revocation_target_servers(read_session)
                    targets = cls._extract_node_targets(servers)
                    exit_nodes = await cls.get_all_exit_nodes_for_revocation(read_session)

                if targets:
                    for rev_uuid in rev_uuids:
                        expanded = cls._expand_revocation_uuids(rev_uuid, exit_nodes)
                        results: dict[int, bool] = {}
                        for u in expanded:
                            deprov_res = await cls._execute_deprovision_on_nodes(
                                targets, u, version=sub_ver
                            )
                            for s_id, ok in deprov_res.items():
                                results[s_id] = results.get(s_id, True) and ok
                        if (
                            servers
                            and len(targets) == len(servers)
                            and all(results.values())
                            and len(results) == len(targets)
                        ):
                            async with session_scope() as pop_session:
                                await vless_subscription_repo.pop_pending_revoked_uuid(
                                    pop_session, sub_id, rev_uuid
                                )
            except Exception as e:
                logger.warning("Background sync of VLESS user %s failed: %s", user_id, e)

        if session is not None and hasattr(session, "info") and isinstance(session.info, dict):
            from database.connection import queue_post_commit_task
            queue_post_commit_task(session, _run)
            return None

        task = asyncio.create_task(_run())
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        return task

    @staticmethod
    def _expand_revocation_uuids(base_uuid: str, exit_nodes: list[Server]) -> list[str]:
        uuids_to_deprov = [base_uuid]
        try:
            base_u = uuid.UUID(base_uuid)
            for ex in exit_nodes:
                ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
                lc = str(ex_extra.get("location_code") or f"exit{ex.id}").strip().lower()
                if lc:
                    loc_uuid = str(uuid.uuid5(base_u, lc))
                    if loc_uuid not in uuids_to_deprov:
                        uuids_to_deprov.append(loc_uuid)
        except Exception:
            pass
        return uuids_to_deprov

    @classmethod
    def deprovision_background(
        cls,
        old_uuid: str,
        *,
        version: int | None = None,
        sub_id: int | None = None,
        session: AsyncSession | None = None,
        services: tuple[str, ...] = ("vless",),
    ) -> asyncio.Task | None:
        """Deprovision user UUID from nodes with post-commit dispatch if session is active."""
        async def _run() -> None:
            from database.connection import session_scope
            try:
                targets = []
                uuids_to_deprov = [old_uuid]
                async with session_scope() as scoped_session:
                    servers = await cls.get_revocation_target_servers(scoped_session)
                    targets = cls._extract_node_targets(servers)
                    exit_nodes = await cls.get_all_exit_nodes_for_revocation(scoped_session)
                    uuids_to_deprov = cls._expand_revocation_uuids(old_uuid, exit_nodes)

                if targets:
                    results = {}
                    for u in uuids_to_deprov:
                        res = await cls._execute_deprovision_on_nodes(
                            targets,
                            u,
                            version=version,
                            services=services,
                        )
                        for s_id, ok in res.items():
                            results[s_id] = results.get(s_id, True) and ok
                    if (
                        sub_id
                        and servers
                        and len(targets) == len(servers)
                        and all(results.values())
                        and len(results) == len(targets)
                    ):
                        async with session_scope() as scoped_session:
                            await vless_subscription_repo.pop_pending_revoked_uuid(scoped_session, sub_id, old_uuid)
                            sub = await scoped_session.get(VlessSubscription, sub_id)
                            if sub and not sub.is_active and version is not None:
                                sub.last_synced_at = now_utc()
                                sub.last_synced_version = max(getattr(sub, "last_synced_version", 0) or 0, version)
                                await scoped_session.flush()
            except Exception as e:
                masked_uuid = f"{old_uuid[:8]}***" if old_uuid else "unknown"
                logger.warning("Background deprovision of VLESS UUID %s failed: %s", masked_uuid, e)

        if session is not None and hasattr(session, "info") and isinstance(session.info, dict):
            from database.connection import queue_post_commit_task
            queue_post_commit_task(session, _run)
            return None

        task = asyncio.create_task(_run())
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        return task

    @staticmethod
    async def get_eligible_vless_servers(
        session: AsyncSession,
    ) -> list[Server]:
        """Fetch all online servers capable of serving VLESS TLS."""
        from database.repositories.servers_repo import is_vless_capable_server

        stmt = (
            select(Server)
            .where(
                Server.is_active.is_(True),
                Server.health_state == ServerHealthState.ONLINE,
                Server.lifecycle_status == ServerLifecycleStatus.ACTIVE,
            )
            .order_by(Server.id.asc())
        )
        servers = (await session.execute(stmt)).scalars().all()
        return [srv for srv in servers if is_vless_capable_server(srv)]

    @staticmethod
    async def get_eligible_exit_nodes(
        session: AsyncSession,
    ) -> list[Server]:
        """Fetch all online active exit_node servers."""
        stmt = (
            select(Server)
            .where(
                Server.is_active.is_(True),
                Server.health_state == ServerHealthState.ONLINE,
                Server.lifecycle_status == ServerLifecycleStatus.ACTIVE,
            )
            .order_by(Server.id.asc())
        )
        servers = (await session.execute(stmt)).scalars().all()
        return [srv for srv in servers if get_server_role(srv) == "exit_node"]

    @staticmethod
    async def get_all_exit_nodes_for_revocation(
        session: AsyncSession,
    ) -> list[Server]:
        """Fetch all exit_node servers regardless of transient health/active state for complete location UUID revocation."""
        stmt = select(Server).order_by(Server.id.asc())
        servers = (await session.execute(stmt)).scalars().all()
        return [srv for srv in servers if get_server_role(srv) == "exit_node"]

    @staticmethod
    async def get_configured_vless_servers(
        session: AsyncSession,
    ) -> list[Server]:
        """Fetch all configured active servers capable of serving VLESS TLS regardless of transient health state.

        In v2 topology, returns ru_hub nodes where end-user VLESS credentials reside.
        """
        from database.repositories.servers_repo import is_vless_sync_target_server

        stmt = (
            select(Server)
            .where(
                Server.is_active.is_(True),
                Server.lifecycle_status == ServerLifecycleStatus.ACTIVE,
            )
            .order_by(Server.id.asc())
        )
        servers = (await session.execute(stmt)).scalars().all()
        return [srv for srv in servers if is_vless_sync_target_server(srv)]

    @staticmethod
    async def get_revocation_target_servers(
        session: AsyncSession,
    ) -> list[Server]:
        """Fetch all servers that might still host VLESS credentials for revocation.
        Includes servers where is_active=False, provided they are still active machines
        (lifecycle_status == ServerLifecycleStatus.ACTIVE).
        """
        from database.repositories.servers_repo import is_vless_sync_target_server

        stmt = (
            select(Server)
            .where(
                Server.lifecycle_status == ServerLifecycleStatus.ACTIVE,
            )
            .order_by(Server.id.asc())
        )
        servers = (await session.execute(stmt)).scalars().all()
        return [srv for srv in servers if is_vless_sync_target_server(srv)]

    @staticmethod
    def _extract_node_targets(servers: list[Server]) -> list[tuple[int, str, str]]:
        from database.repositories.servers_repo import get_server_xray_api_url

        targets: list[tuple[int, str, str]] = []
        for srv in servers:
            api_url = get_server_xray_api_url(srv)
            api_key = srv.api_key
            if not api_url:
                logger.warning(
                    "Skipping server %s (%s) for VLESS sync: missing explicit Xray API endpoint",
                    srv.id,
                    srv.name,
                )
                continue
            if not api_key:
                logger.warning(
                    "Skipping server %s (%s) for VLESS sync: missing API key",
                    srv.id,
                    srv.name,
                )
                continue
            targets.append((srv.id, api_url, api_key))
        return targets

    @staticmethod
    async def _execute_sync_to_nodes_with_status(
        targets: list[tuple[int, str, str]],
        client_uuid: str,
        desired_active: bool,
        version: int | None = None,
        user_id: int | None = None,
        sub_id: int | None = None,
        email: str | None = None,
    ) -> tuple[dict[int, bool], bool]:
        if not targets:
            return {}, False

        async def _sync_one(
            srv_id: int, api_url: str, api_key: str
        ) -> tuple[int, bool, bool]:
            needs_bump = False
            try:
                async with XrayNodeClient(timeout=5.0) as client:
                    resp = await client.sync_client(
                        api_url=api_url,
                        api_key=api_key,
                        client_uuid=client_uuid,
                        is_active=desired_active,
                        version=version,
                        idempotency_key=f"vless:{sub_id or user_id or 'anon'}:{client_uuid}:{version}:{desired_active}:{email or ''}",
                        service="vless",
                        email=email,
                    )
                    verified = [
                        ib.lower() for ib in resp.verified_inbounds if isinstance(ib, str)
                    ] if resp.verified_inbounds else []
                    has_vless = any("vless" in ib for ib in verified)
                    if resp.result == "applied":
                        ok = has_vless and bool(resp.all_inbounds_verified)
                        return srv_id, ok, False
                    elif resp.result == "already_newer":
                        expected_state = "active" if desired_active else "disabled"
                        actual_state = (resp.raw_data or {}).get("state")
                        match = (actual_state == expected_state)
                        if not match:
                            needs_bump = True
                        ok = (
                            has_vless
                            and match
                            and bool(resp.all_inbounds_verified)
                        )
                        return srv_id, ok, needs_bump
                    else:
                        return srv_id, False, False
            except Exception as exc:
                logger.warning(
                    "Failed to sync VLESS user %s (sub %s) to server %s: %s",
                    user_id,
                    sub_id,
                    srv_id,
                    exc,
                )
                return srv_id, False, False

        tasks = [
            _sync_one(t[0], t[1], t[2])
            for t in targets
        ]
        res_list = await asyncio.gather(*tasks)

        results: dict[int, bool] = {}
        needs_version_bump = False
        for srv_id, ok, bump in res_list:
            results[srv_id] = ok
            if bump:
                needs_version_bump = True

        return results, needs_version_bump

    @staticmethod
    async def _execute_deprovision_on_nodes(
        targets: list[tuple[int, str, str]],
        client_uuid: str,
        version: int | None = None,
        services: tuple[str, ...] = ("vless",),
    ) -> dict[int, bool]:
        if not targets:
            return {}

        async def _deprov_one(
            srv_id: int, api_url: str, api_key: str
        ) -> tuple[int, bool]:
            try:
                async with XrayNodeClient(timeout=5.0) as client:
                    all_ok = True
                    for svc in services:
                        resp = await client.sync_client(
                            api_url=api_url,
                            api_key=api_key,
                            client_uuid=client_uuid,
                            is_active=False,
                            version=version,
                            idempotency_key=f"{svc}:deprov:{client_uuid}:{version}",
                            service=svc,
                        )
                        verified = [
                            ib.lower() for ib in resp.verified_inbounds if isinstance(ib, str)
                        ] if resp.verified_inbounds else []
                        inbound_ok = any("vless" in ib for ib in verified) if svc == "vless" else True
                        if resp.result == "applied":
                            svc_ok = inbound_ok and bool(resp.all_inbounds_verified)
                        elif resp.result == "already_newer":
                            actual_state = (resp.raw_data or {}).get("state")
                            svc_ok = (
                                inbound_ok
                                and (actual_state == "disabled")
                                and bool(resp.all_inbounds_verified)
                            )
                        else:
                            svc_ok = False
                        if not svc_ok:
                            all_ok = False
                    return srv_id, all_ok
            except Exception as exc:
                masked_uuid = f"{client_uuid[:8]}***" if client_uuid else "unknown"
                logger.warning(
                    "Failed to deprovision VLESS UUID %s from server %s: %s",
                    masked_uuid,
                    srv_id,
                    exc,
                )
                return srv_id, False

        tasks = [
            _deprov_one(t[0], t[1], t[2])
            for t in targets
        ]
        res_list = await asyncio.gather(*tasks)
        return dict(res_list)

    @staticmethod
    async def sync_user_to_nodes(
        session: AsyncSession | None,
        user_id: int,
        is_active: bool | None = None,
    ) -> dict[int, bool]:
        """Provision or disable user UUID on all configured exit nodes via Xray API.

        When ``session`` is ``None``, database reads and final version stamping run in
        short-lived transactions so no DB connection or row lock is held during HTTP I/O.
        """
        from database.connection import session_scope
        from database.models import UserDevice
        from services.subscription import SubscriptionService

        async def _load_sync_plan(
            read_session: AsyncSession,
        ) -> tuple[
            int,
            str,
            bool,
            bool,
            int,
            list[tuple[int, str, str]],
            int,
            list[tuple[str, str]],
            list[str],
        ] | None:
            sub = await vless_subscription_repo.get_subscription_by_user_id(read_session, user_id)
            if sub is None:
                return None

            user = await read_session.get(User, user_id)
            desired_active = bool(
                sub.is_active
                and user is not None
                and not getattr(user, "financial_hold", False)
                and not getattr(user, "is_deleted", False)
                and SubscriptionService.check_vpn_access(user, vless_sub=sub)
            )
            if is_active is False:
                desired_active = False

            if desired_active:
                servers = await VlessSubscriptionService.get_configured_vless_servers(read_session)
            else:
                servers = await VlessSubscriptionService.get_revocation_target_servers(read_session)
            targets = VlessSubscriptionService._extract_node_targets(servers)
            if not targets:
                return None

            sub_version = getattr(sub, "version", 1) or 1
            std_limit = (
                await SubscriptionService.get_effective_device_limit(read_session, user)
                if user is not None
                else max(1, int(getattr(sub, "device_limit", 2) or 2))
            )
            std_limit = max(1, int(std_limit or 2))
            dev_rows = (
                await read_session.execute(
                    select(UserDevice.device_uuid, UserDevice.std_priority)
                    .where(
                        UserDevice.user_id == user_id,
                        UserDevice.device_uuid.is_not(None),
                    )
                    .order_by(
                        UserDevice.std_priority.desc(),
                        UserDevice.first_seen_at.asc(),
                        UserDevice.id.asc(),
                    )
                )
            ).all()
            eligible_devices = [
                str(u).strip()
                for u, prio in dev_rows
                if isinstance(u, str) and str(u).strip() and (prio or 0) >= 0
            ]
            disabled_devices = [
                str(u).strip()
                for u, prio in dev_rows
                if isinstance(u, str) and str(u).strip() and (prio or 0) < 0
            ]
            all_devices = eligible_devices + disabled_devices
            dev_uuids = eligible_devices[:std_limit] if desired_active else all_devices
            all_sync_uuids = set(dev_uuids)
            excess_uuids = (
                [u for u in (eligible_devices[std_limit:] + disabled_devices) if u not in all_sync_uuids]
                if desired_active
                else []
            )

            if desired_active:
                exit_nodes = await VlessSubscriptionService.get_eligible_exit_nodes(read_session)
            else:
                exit_nodes = await VlessSubscriptionService.get_all_exit_nodes_for_revocation(read_session)
            loc_codes: list[str] = []
            for ex in exit_nodes:
                ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
                if desired_active and ex_extra.get("in_standard") is False:
                    continue
                lc = str(ex_extra.get("location_code") or f"exit{ex.id}").strip().lower()
                if lc and lc not in loc_codes:
                    loc_codes.append(lc)

            sync_items: list[tuple[str, str]] = []
            for cl_uuid in all_sync_uuids:
                sync_items.append((cl_uuid, f"{cl_uuid}:std"))
                try:
                    base_u = uuid.UUID(cl_uuid)
                    for lc in loc_codes:
                        sync_items.append((str(uuid.uuid5(base_u, lc)), f"{cl_uuid}:{lc}:std"))
                except Exception:
                    pass

            excess_expanded_uuids: list[str] = []
            if excess_uuids:
                rev_exit_nodes = (
                    exit_nodes
                    if not desired_active
                    else await VlessSubscriptionService.get_all_exit_nodes_for_revocation(read_session)
                )
                for ex_u in excess_uuids:
                    excess_expanded_uuids.extend(
                        VlessSubscriptionService._expand_revocation_uuids(ex_u, rev_exit_nodes)
                    )

            return (
                sub.id,
                str(sub.uuid or ""),
                bool(sub.is_active),
                desired_active,
                sub_version,
                targets,
                len(servers),
                sync_items,
                excess_expanded_uuids,
            )

        if session is None:
            async with session_scope() as read_session:
                plan = await _load_sync_plan(read_session)
        else:
            plan = await _load_sync_plan(session)

        if plan is None:
            return {}

        (
            sub_id,
            expected_uuid,
            expected_is_active,
            desired_active,
            sub_version,
            targets,
            expected_server_count,
            sync_items,
            excess_expanded_uuids,
        ) = plan

        async def _run_sync_pass(pass_version: int) -> tuple[dict[int, bool], bool, bool]:
            pass_results: dict[int, bool] = {t[0]: True for t in targets}
            pass_ok = True
            pass_bump = False
            fallback_items_by_srv: dict[int, list[tuple[str, str]]] = {}

            if sync_items:
                batch_payload = [
                    {
                        "uuid": target_uuid,
                        "email": target_email,
                        "is_active": desired_active,
                        "version": pass_version,
                        "service": "vless",
                    }
                    for target_uuid, target_email in sync_items
                ]
                expected_uuids = {str(target_uuid).lower() for target_uuid, _ in sync_items}

                async def _batch_one(
                    srv_id: int, api_url: str, api_key: str
                ) -> tuple[int, str, list[tuple[str, str]]]:
                    try:
                        async with XrayNodeClient(timeout=8.0, max_retries=1) as node_client:
                            supported, succeeded, failed = await node_client.batch_sync_clients(
                                api_url, api_key, batch_payload, timeout=8.0
                            )
                        if not supported:
                            return srv_id, "fallback", list(sync_items)
                        if not failed and expected_uuids.issubset(succeeded):
                            return srv_id, "ok", []
                        # If the batch HTTP request itself failed at transport/5xx/node-unavailable level,
                        # do not multiply timeouts or 503s by running per-UUID fallback against the node.
                        if not succeeded and failed and all(
                            err.startswith((
                                "Network failure:",
                                "Unexpected failure:",
                                "HTTP 5",
                                "Node epoch is unavailable",
                                "No managed Xray inbounds",
                                "Client store corrupted",
                            ))
                            for err in failed.values()
                        ):
                            return srv_id, "unreachable", []
                        missing_items = [
                            item for item in sync_items if str(item[0]).lower() not in succeeded
                        ]
                        return srv_id, "fallback", missing_items or list(sync_items)
                    except Exception as exc:
                        logger.debug("Batch sync fast-path failed on server %s: %s", srv_id, exc)
                        return srv_id, "unreachable", []

                batch_res = await asyncio.gather(*[_batch_one(t[0], t[1], t[2]) for t in targets])
                for srv_id, status_str, missing_items in batch_res:
                    if status_str == "unreachable":
                        pass_results[srv_id] = False
                        pass_ok = False
                    elif status_str == "fallback":
                        fallback_items_by_srv[srv_id] = missing_items

            for t in targets:
                srv_id = t[0]
                srv_items = fallback_items_by_srv.get(srv_id)
                if not srv_items:
                    continue
                for target_uuid, target_email in srv_items:
                    res_item, bump_item = await VlessSubscriptionService._execute_sync_to_nodes_with_status(
                        [t],
                        target_uuid,
                        desired_active,
                        version=pass_version,
                        user_id=user_id,
                        sub_id=sub_id,
                        email=target_email,
                    )
                    for r_srv_id, ok in res_item.items():
                        if not ok:
                            pass_results[r_srv_id] = False
                    if not all(res_item.values()) or not res_item:
                        pass_ok = False
                    if bump_item:
                        pass_bump = True

            return pass_results, pass_ok, pass_bump

        results, all_items_ok, needs_version_bump = await _run_sync_pass(sub_version)

        # If node reported version conflict, bump version before retrying across targets.
        state_superseded = False
        if needs_version_bump:
            async def _bump_version(tx_session: AsyncSession) -> tuple[int, bool]:
                locked_sub = await vless_subscription_repo.bump_subscription_version(tx_session, sub_id)
                if locked_sub is None:
                    return sub_version, True
                if (
                    str(getattr(locked_sub, "uuid", "") or "") != expected_uuid
                    or bool(getattr(locked_sub, "is_active", False)) != expected_is_active
                ):
                    return sub_version, True
                return int(locked_sub.version or (sub_version + 1)), False

            if session is None:
                async with session_scope() as bump_session:
                    sub_version, state_superseded = await _bump_version(bump_session)
            else:
                sub_version, state_superseded = await _bump_version(session)

            if not state_superseded:
                results, all_items_ok, _ = await _run_sync_pass(sub_version)
            else:
                all_items_ok = False

        if not state_superseded and excess_expanded_uuids:
            for u in excess_expanded_uuids:
                deprov_res = await VlessSubscriptionService._execute_deprovision_on_nodes(
                    targets, u, version=sub_version, services=("vless",)
                )
                for srv_id, ok in deprov_res.items():
                    if not ok:
                        results[srv_id] = False
                if not all(deprov_res.values()) or len(deprov_res) < len(targets):
                    all_items_ok = False

        if (
            not state_superseded
            and all_items_ok
            and targets
            and len(targets) == expected_server_count
            and all(results.values())
            and len(results) == len(targets)
        ):
            async def _stamp_synced(write_session: AsyncSession) -> None:
                locked_sub = await vless_subscription_repo.lock_subscription_with_user(write_session, sub_id)
                if locked_sub is None:
                    return
                if (
                    int(getattr(locked_sub, "version", 1) or 1) != sub_version
                    or str(getattr(locked_sub, "uuid", "") or "") != expected_uuid
                    or bool(getattr(locked_sub, "is_active", False)) != expected_is_active
                ):
                    logger.debug(
                        "Skipped stale VLESS last_synced_version update for sub %s (expected v=%s, actual v=%s)",
                        sub_id,
                        sub_version,
                        getattr(locked_sub, "version", None),
                    )
                    return
                locked_sub.last_synced_at = now_utc()
                locked_sub.last_synced_version = max(
                    getattr(locked_sub, "last_synced_version", 0) or 0,
                    sub_version,
                )
                await write_session.flush()

            if session is None:
                async with session_scope() as write_session:
                    await _stamp_synced(write_session)
            else:
                await _stamp_synced(session)

        return results

    @classmethod
    async def sync_all_active_to_server(cls, server_id: int) -> int:
        """Provisions all active VLESS subscriptions onto a newly added/updated node.
        
        Only targets ru_hub servers that host individual user VLESS client credentials.
        """
        from database.connection import session_scope
        from database.repositories.servers_repo import is_vless_sync_target_server
        from services.subscription import SubscriptionService

        srv_id = int(server_id)
        if srv_id in cls._ACTIVE_SERVER_SYNCS:
            logger.info("Server %s is already being synchronized; skipping duplicate invocation", srv_id)
            return 0
        cls._ACTIVE_SERVER_SYNCS.add(srv_id)

        synced_count = 0
        try:
            async with session_scope() as session:
                server = await session.get(Server, srv_id)
                if not server or not server.is_active or not is_vless_sync_target_server(server):
                    return 0
                target = cls._extract_node_targets([server])
                if not target:
                    return 0

            # Pre-flight health check to avoid sequential timeout storms on unreachable nodes
            srv_tuple = target[0]
            try:
                from services.xray_node_client import XrayNodeClient

                async with XrayNodeClient(timeout=3.0, max_retries=1) as client:
                    is_healthy, node_epoch, health_data = await client.check_health(srv_tuple[1], srv_tuple[2])
                    if not is_healthy:
                        logger.warning(
                            "Server %s is unhealthy during bootstrap pre-flight (epoch=%s, health=%s); deferring sweep",
                            srv_id,
                            node_epoch,
                            (health_data or {}).get("status") if isinstance(health_data, dict) else None,
                        )
                        return 0
            except Exception as e:
                logger.warning(
                    "Server %s is unreachable during bootstrap pre-flight (%s); deferring sweep",
                    srv_id,
                    e,
                )
                return 0

            user_devices_map: dict[int, list[str]] = {}
            async with session_scope() as session:
                stmt = (
                    select(VlessSubscription, User)
                    .join(User, User.id == VlessSubscription.user_id)
                    .where(
                        VlessSubscription.is_active.is_(True),
                        User.is_deleted.is_(False),
                        User.financial_hold.is_(False),
                    )
                )
                res = await session.execute(stmt)
                rows = res.all()

                from database.models import UserDevice

                batch_user_ids = [user.id for _sub, user in rows]
                if batch_user_ids:
                    dev_rows = (
                        await session.execute(
                            select(UserDevice.user_id, UserDevice.device_uuid)
                            .where(
                                UserDevice.user_id.in_(batch_user_ids),
                                UserDevice.device_uuid.is_not(None),
                                UserDevice.std_priority >= 0,
                            )
                            .order_by(
                                UserDevice.std_priority.desc(),
                                UserDevice.first_seen_at.asc(),
                                UserDevice.id.asc(),
                            )
                        )
                    ).all()
                    for u_id, d_uuid in dev_rows:
                        user_devices_map.setdefault(u_id, []).append(str(d_uuid))

                exit_nodes = await cls.get_eligible_exit_nodes(session)
            loc_codes: list[str] = []
            for ex in exit_nodes:
                ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
                if ex_extra.get("in_standard") is False:
                    continue
                lc = str(ex_extra.get("location_code") or f"exit{ex.id}").strip().lower()
                if lc and lc not in loc_codes:
                    loc_codes.append(lc)

            total_eligible = 0
            has_failures = False
            sub_tasks: list[tuple[str, str, int, int, int]] = []
            sub_devices: dict[int, set[str]] = {}

            for sub, user in rows:
                if not SubscriptionService.check_vpn_access(user, vless_sub=sub):
                    continue
                total_eligible += 1
                sub_ver = getattr(sub, "version", 1) or 1
                std_limit = max(
                    1,
                    int(
                        getattr(sub, "device_limit", None)
                        or getattr(user, "max_devices", None)
                        or 2
                    ),
                )
                devices = user_devices_map.get(user.id, [])
                all_sub_uuids = set(devices[:std_limit])
                expected_for_sub: set[str] = set()
                for cl_uuid in all_sub_uuids:
                    sub_tasks.append((cl_uuid, f"{cl_uuid}:std", sub_ver, user.id, sub.id))
                    expected_for_sub.add(cl_uuid)
                    try:
                        base_u = uuid.UUID(cl_uuid)
                        for lc in loc_codes:
                            loc_u = str(uuid.uuid5(base_u, lc))
                            sub_tasks.append((loc_u, f"{cl_uuid}:{lc}:std", sub_ver, user.id, sub.id))
                            expected_for_sub.add(loc_u)
                    except Exception:
                        pass
                sub_devices[sub.id] = expected_for_sub

            succeeded_by_sub: dict[int, set[str]] = {}
            if sub_tasks:
                from services.xray_node_client import get_xray_node_client

                async with get_xray_node_client(timeout=60.0) as node_client:
                    batch_payload = [
                        {
                            "uuid": target_uuid,
                            "email": target_email,
                            "is_active": True,
                            "version": s_ver,
                            "service": "vless",
                        }
                        for target_uuid, target_email, s_ver, _u_id, _s_id in sub_tasks
                    ]
                    batch_supported, batch_succeeded, batch_failed = await node_client.batch_sync_clients(
                        target[0][1], target[0][2], batch_payload
                    )

                node_wide_failure = (
                    batch_supported
                    and not batch_succeeded
                    and bool(batch_failed)
                    and all(
                        str(err).startswith((
                            "Network failure:",
                            "Unexpected failure:",
                            "HTTP 5",
                            "Node epoch is unavailable",
                            "No managed Xray inbounds",
                            "Client store corrupted",
                        ))
                        for err in batch_failed.values()
                    )
                )
                if batch_supported and batch_succeeded:
                    for target_uuid, _target_email, _s_ver, _u_id, s_id in sub_tasks:
                        norm_uuid = str(target_uuid).lower()
                        if norm_uuid in batch_succeeded and norm_uuid not in batch_failed:
                            succeeded_by_sub.setdefault(s_id, set()).add(target_uuid)
                        else:
                            has_failures = True
                elif node_wide_failure:
                    has_failures = True
                    sample_err = next(iter(batch_failed.values()))
                    logger.warning(
                        "Batch sync aborted for server %s due to node-level failure (%s); skipping per-UUID fallback",
                        srv_id,
                        sample_err,
                    )
                else:
                    sem = asyncio.Semaphore(20)

                    async def _sync_single(
                        target_uuid: str, target_email: str, s_ver: int, u_id: int, s_id: int
                    ) -> tuple[int, str, bool]:
                        async with sem:
                            try:
                                res_map, _ = await cls._execute_sync_to_nodes_with_status(
                                    target, target_uuid, True, version=s_ver, user_id=u_id, sub_id=s_id, email=target_email
                                )
                                return s_id, target_uuid, (res_map.get(srv_id) is True)
                            except Exception as e:
                                logger.warning(
                                    "Failed to provision target_uuid=%s for user_id=%s on server %s: %s",
                                    target_uuid,
                                    u_id,
                                    srv_id,
                                    e,
                                )
                                return s_id, target_uuid, False

                    results = await asyncio.gather(*[_sync_single(*t) for t in sub_tasks], return_exceptions=True)
                    for res in results:
                        if isinstance(res, Exception):
                            has_failures = True
                            continue
                        s_id, target_uuid, ok = res
                        if ok:
                            succeeded_by_sub.setdefault(s_id, set()).add(target_uuid)
                        else:
                            has_failures = True

            for sub_id, exp_uuids in sub_devices.items():
                if succeeded_by_sub.get(sub_id, set()) == exp_uuids:
                    synced_count += 1

            # Record synchronized epoch in server extra_data ONLY if all eligible subscriptions succeeded without failures
            if not has_failures and synced_count == total_eligible:
                async with session_scope() as session:
                    server = await session.get(Server, srv_id, with_for_update=True)
                    if server and server.xray_instance_epoch:
                        extra = dict(server.extra_data or {})
                        extra["vless_synced_epoch"] = server.xray_instance_epoch
                        server.extra_data = extra
                        flag_modified(server, "extra_data")
                        await session.flush()
            else:
                logger.warning(
                    "Bootstrap partial for server %s: synced %d of %d eligible (failures=%s). Will retry on next sweep.",
                    srv_id,
                    synced_count,
                    total_eligible,
                    has_failures,
                )
        except Exception as e:
            logger.error("Error in sync_all_active_to_server for server %s: %s", srv_id, e)
        finally:
            cls._ACTIVE_SERVER_SYNCS.discard(srv_id)

        if synced_count > 0 or not has_failures:
            logger.info(
                "Provisioned %d/%d active VLESS subscriptions on server %s",
                synced_count,
                total_eligible,
                srv_id,
            )
        return synced_count

    @classmethod
    def sync_all_active_to_server_background(cls, server_id: int) -> asyncio.Task:
        """Spawn background server provisioning with GC task protection."""
        task = asyncio.create_task(cls.sync_all_active_to_server(server_id))
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        return task
