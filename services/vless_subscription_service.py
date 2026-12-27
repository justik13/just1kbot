"""Service for standard VLESS subscriptions, link generation, and node synchronization."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
from collections.abc import Iterable, Sequence
from typing import Any, NamedTuple
import urllib.parse
import uuid

from cachetools import TTLCache
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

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
    has_server_bridge_problem,
    has_server_ingress_problem,
)
from services.xray_node_client import (
    SyncResult,
    XrayNodeClient,
    has_batch_timeout_failure,
    is_node_wide_batch_failure,
)
from utils.datetime_helpers import now_utc
from utils.security import normalize_public_domain

logger = logging.getLogger(__name__)

_BACKGROUND_TASKS: set[asyncio.Task] = set()
_FEED_RESYNC_COOLDOWN: TTLCache[int, bool] = TTLCache(maxsize=2048, ttl=90.0)
MAX_BOOTSTRAP_FENCED_HEAL = 20
BOOTSTRAP_FENCED_HEAL_CONCURRENCY = 5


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


class NodeSyncTarget(NamedTuple):
    server_id: int
    api_url: str
    api_key: str
    expected_epoch: str | None = None


class VlessSubscriptionService:
    """Business logic for standard VLESS subscriptions."""

    _ACTIVE_SERVER_SYNCS: set[int] = set()
    SUBSCRIPTION_ORDER_SETTING_KEY = "subscription_server_order"
    _SUBSCRIPTION_ROUTE_KEY_RE = re.compile(
        r"^(?:auto:(?:standard|bi)|bi:preset:(?:primary|backup|backup2)|exit:([1-9]\d*):(standard|cdn_yandex|cdn_turboflare))$"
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
                        if k
                        and (
                            k.startswith("bi:preset:")
                            or k.endswith((":cdn_yandex", ":cdn_turboflare"))
                        )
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

    @staticmethod
    def _build_vless_fragment(
        flag: str | None,
        raw_name: str,
        badge_raw: str | None = None,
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

        quoted_label = urllib.parse.quote(label)
        # INCY renders vector flag when emoji is the first character after #
        # and displays serverDescription badge via ?serverDescription=base64(UTF-8)
        if badge_raw and str(badge_raw).strip() and str(badge_raw).strip().lower() != "none":
            clean_badge = str(badge_raw).strip()[:30]
            b64_badge = base64.b64encode(clean_badge.encode("utf-8")).decode("utf-8")
            return f"{quoted_label}?serverDescription={b64_badge}"
        return quoted_label

    @staticmethod
    def resolve_port_and_fp(extra: dict, *, client_type: str = "incy") -> tuple[int, str]:
        raw_port = extra.get("vless_port", 443)
        try:
            port = int(raw_port) if raw_port is not None else 443
            if not (1 <= port <= 65535):
                port = 443
        except (ValueError, TypeError):
            port = 443

        raw_fp = extra.get("fp") or ""
        fp = resolve_client_fingerprint(str(raw_fp), client_type=client_type, default=VLESS_TLS_FINGERPRINT)
        return port, fp

    @staticmethod
    def resolve_fragment_settings(extra: dict) -> dict[str, str] | None:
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
    ) -> tuple[Server | None, list[Server], list[Server]]:
        """Return (primary_prod_hub, manual_selected_hubs, all_eligible_hubs)."""
        eligible = list(ru_hubs)
        if not eligible:
            return None, [], []

        def _is_hub_healthy(srv: Server) -> bool:
            return not has_server_ingress_problem(srv) and not has_server_bridge_problem(srv)

        healthy_pool = (
            [s for s in eligible if _is_hub_healthy(s) and get_server_load_score(s) < 85.0]
            or [s for s in eligible if _is_hub_healthy(s)]
            or [s for s in eligible if get_server_load_score(s) < 85.0]
            or eligible
        )
        hub_idx = int(hashlib.md5(eff_uuid.encode()).hexdigest(), 16) % len(healthy_pool)
        primary_hub = healthy_pool[hub_idx]
        return primary_hub, [primary_hub], eligible

    @staticmethod
    def extract_sni_routes(extra: dict) -> list[dict[str, str]]:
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
    def generate_vless_link_entries(
        subscription: VlessSubscription,
        servers: list[Server],
        exit_nodes: list[Server] | None = None,
        client_uuid: str | None = None,
        *,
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
            ru_hubs, eff_uuid
        )

        for hub in selected_hubs:
            hub_extra = hub.extra_data if isinstance(hub.extra_data, dict) else {}
            port, fp = VlessSubscriptionService.resolve_port_and_fp(hub_extra, client_type=client_type)
            frag_cfg = VlessSubscriptionService.resolve_fragment_settings(hub_extra)
            domain = str(hub_extra.get("domain") or hub_extra.get("vless_domain") or "").strip().lower()
            if not domain or not _FQDN_REGEX.match(domain):
                continue
            sni_routes = VlessSubscriptionService.extract_sni_routes(hub_extra)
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
    def generate_bi_xhttp_link_entries(
        subscription: WhiteInternetSubscription,
        server: Server,
        exit_nodes: list[Server] | None = None,
        *,
        client_uuid: str | None = None,
        client_type: str = "incy",
        hidden_cdns: Iterable[str] | None = None,
        bi_presets_cfg: dict[str, Any] | None = None,
    ) -> list[tuple[str | None, str]]:
        """Generate keyed `(route_key, link)` tuples for 3-layer BI XHTTP routes."""
        from services.white_internet_service import WhiteInternetService

        hidden_set = set(hidden_cdns or ())
        extra = server.extra_data if isinstance(server.extra_data, dict) else {}
        cdn_domains = extra.get("cdn_domains") if isinstance(extra.get("cdn_domains"), dict) else {}
        default_cdn = (
            ""
            if "cdn_yandex" in hidden_set
            else normalize_public_domain(
                cdn_domains.get("cdn_yandex")
                or extra.get("cdn_domain")
                or os.getenv("WHITE_INTERNET_CDN_DOMAIN")
            )
        )
        turboflare_cdn = (
            ""
            if "cdn_turboflare" in hidden_set
            else normalize_public_domain(
                cdn_domains.get("cdn_turboflare")
                or extra.get("turboflare_domain")
            )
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
        has_explicit_yandex_cdn = bool(
            normalize_public_domain(cdn_domains.get("cdn_yandex") or extra.get("cdn_domain"))
        )
        yandex_default_path: str | None = None
        has_yandex_xhttp_loc = False
        if isinstance(xhttp_locations, list) and xhttp_locations:
            for loc in xhttp_locations:
                if not isinstance(loc, dict) or not loc.get("path"):
                    continue
                cdn_hint = str(loc.get("cdn") or "").strip().lower()
                cdn_type = "cdn_turboflare" if cdn_hint == "cdn_turboflare" else "cdn_yandex"
                if cdn_type == "cdn_yandex":
                    has_yandex_xhttp_loc = True
                    ib_tag = str(loc.get("inbound_tag") or "").strip().lower()
                    loc_code_raw = str(loc.get("location_code") or "").strip().lower()
                    if ib_tag == "just1k-wl-default" or (
                        not loc_code_raw and yandex_default_path is None
                    ):
                        yandex_default_path = str(loc["path"]).strip() or None

        hub_supports_yandex = (
            has_explicit_yandex_cdn
            or has_yandex_xhttp_loc
            or not (isinstance(xhttp_locations, list) and xhttp_locations)
        )
        wants_yandex_presets = bool(
            isinstance(bi_presets_cfg, dict)
            and bi_presets_cfg.get("enabled")
            and default_cdn
            and "cdn_yandex" not in hidden_set
            and hub_supports_yandex
        )

        if has_exit_filter and not wi_exit_meta:
            return []

        preset_entries: list[tuple[str | None, str]] = []
        if wants_yandex_presets:
            from services.subscription_ui_config import compose_bi_preset_display_title

            raw_cards = bi_presets_cfg.get("cards") if isinstance(bi_presets_cfg, dict) else []
            for card in raw_cards or []:
                if not isinstance(card, dict) or not card.get("enabled"):
                    continue
                route_key = str(card.get("key") or "").strip() or None
                display_title = compose_bi_preset_display_title(
                    card.get("icon"),
                    card.get("title"),
                )
                if not display_title:
                    continue
                lk = WhiteInternetService.generate_bi_preset_link(
                    subscription,
                    cdn_domain=default_cdn,
                    path=base_path,
                    default_path=yandex_default_path,
                    title=display_title,
                    badge=card.get("badge"),
                    address_override=str(card.get("address") or "").strip(),
                    profile=str(card.get("profile") or "prod").strip().lower(),
                    client_uuid=client_uuid,
                    node_extra=extra,
                    client_type=client_type,
                )
                preset_entries.append((route_key, lk))

        use_yandex_presets = bool(preset_entries)

        if isinstance(xhttp_locations, list) and xhttp_locations:
            entries: list[tuple[str | None, str]] = list(preset_entries)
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
                if use_yandex_presets and cdn_type == "cdn_yandex":
                    continue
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
                cdn_label = "Turboflare" if cdn_type == "cdn_turboflare" else "Yandex"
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
                            eff_names[loc_code] = f"{base_label} {cdn_label}".strip()

                        custom_badge = (
                            meta["wi_turboflare_badge"]
                            if cdn_type == "cdn_turboflare"
                            else meta["wi_yandex_badge"]
                        )
                        if custom_badge:
                            eff_badges[loc_code] = custom_badge[:30]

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
                for lk in WhiteInternetService.generate_xhttp_links(
                    subscription,
                    cdn_domain=loc_cdn,
                    path=base_path,
                    include_direct_hub=True,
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
                    if use_yandex_presets and fallback_type == "cdn_yandex":
                        continue
                    if fallback_cdn:
                        for lk in WhiteInternetService.generate_xhttp_links(
                            subscription,
                            cdn_domain=fallback_cdn,
                            path=base_path,
                            include_direct_hub=True,
                            cdn_type=fallback_type,
                            client_uuid=client_uuid,
                            node_extra=extra,
                            client_type=client_type,
                        ):
                            entries.append((None, lk))
            return entries

        entries = list(preset_entries)
        for fallback_cdn, fallback_type in (
            (default_cdn, "cdn_yandex"),
            (turboflare_cdn, "cdn_turboflare"),
        ):
            if use_yandex_presets and fallback_type == "cdn_yandex":
                continue
            if fallback_cdn:
                for lk in WhiteInternetService.generate_xhttp_links(
                    subscription,
                    cdn_domain=fallback_cdn,
                    path=base_path,
                    include_direct_hub=True,
                    cdn_type=fallback_type,
                    client_uuid=client_uuid,
                    node_extra=extra,
                    client_type=client_type,
                ):
                    entries.append((None, lk))
        return entries

    @classmethod
    def ensure_synced_background(
        cls,
        user_id: int,
        is_active: bool | None = None,
        *,
        session: AsyncSession | None = None,
        cooldown: bool = False,
    ) -> asyncio.Task | None:
        """Synchronize user on nodes with post-commit dispatch if session is active."""
        if cooldown and user_id in _FEED_RESYNC_COOLDOWN:
            return None

        async def _run() -> None:
            from database.connection import session_scope
            if cooldown:
                if user_id in _FEED_RESYNC_COOLDOWN:
                    return
                _FEED_RESYNC_COOLDOWN[user_id] = True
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
    async def _query_active_servers(
        session: AsyncSession,
        *,
        online_only: bool = False,
    ) -> list[Server]:
        """Fetch active servers ordered by id, optionally restricting to ONLINE health state."""
        clauses = [
            Server.is_active.is_(True),
            Server.lifecycle_status == ServerLifecycleStatus.ACTIVE,
        ]
        if online_only:
            clauses.append(Server.health_state == ServerHealthState.ONLINE)
        stmt = select(Server).where(*clauses).order_by(Server.id.asc())
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def get_eligible_vless_servers(
        session: AsyncSession,
    ) -> list[Server]:
        """Fetch all online servers capable of serving VLESS TLS."""
        from database.repositories.servers_repo import is_vless_capable_server

        servers = await VlessSubscriptionService._query_active_servers(session, online_only=True)
        return [srv for srv in servers if is_vless_capable_server(srv)]

    @staticmethod
    async def get_eligible_exit_nodes(
        session: AsyncSession,
    ) -> list[Server]:
        """Fetch all online active exit_node servers."""
        servers = await VlessSubscriptionService._query_active_servers(session, online_only=True)
        return [srv for srv in servers if get_server_role(srv) == "exit_node"]

    @staticmethod
    async def get_configured_exit_nodes(
        session: AsyncSession,
    ) -> list[Server]:
        """Fetch all configured active exit_node servers regardless of transient health state."""
        servers = await VlessSubscriptionService._query_active_servers(session, online_only=False)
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

        servers = await VlessSubscriptionService._query_active_servers(session, online_only=False)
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
    def _extract_node_targets(servers: list[Server]) -> list[NodeSyncTarget]:
        from database.repositories.servers_repo import get_server_xray_api_url

        targets: list[NodeSyncTarget] = []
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
            targets.append(
                NodeSyncTarget(srv.id, api_url, api_key, getattr(srv, "xray_instance_epoch", None))
            )
        return targets

    @staticmethod
    async def _execute_sync_to_nodes_with_status(
        targets: Sequence[NodeSyncTarget | tuple[int, str, str] | tuple[int, str, str, str | None]],
        client_uuid: str,
        desired_active: bool,
        version: int | None = None,
        user_id: int | None = None,
        sub_id: int | None = None,
        email: str | None = None,
    ) -> tuple[dict[int, bool], int | None]:
        if not targets:
            return {}, None

        from services.xray_node_client import refresh_hub_epoch_if_fenced

        async def _sync_one(
            srv_id: int, api_url: str, api_key: str, expected_node_epoch: str | None
        ) -> tuple[int, bool, int | None]:
            min_bump_version: int | None = None
            try:
                async with XrayNodeClient(timeout=5.0) as client:
                    resp = await client.sync_client(
                        api_url=api_url,
                        api_key=api_key,
                        client_uuid=client_uuid,
                        is_active=desired_active,
                        version=version,
                        expected_node_epoch=expected_node_epoch,
                        idempotency_key=f"vless:{sub_id or user_id or 'anon'}:{client_uuid}:{version}:{desired_active}:{email or ''}",
                        service="vless",
                        email=email,
                    )
                    verified = [
                        ib.lower() for ib in resp.verified_inbounds if isinstance(ib, str)
                    ] if resp.verified_inbounds else []
                    has_vless = any("vless" in ib for ib in verified)
                    if resp.result == SyncResult.APPLIED:
                        ok = has_vless and bool(resp.all_inbounds_verified)
                        return srv_id, ok, None
                    if resp.result == SyncResult.ALREADY_NEWER:
                        expected_state = "active" if desired_active else "disabled"
                        actual_state = (resp.raw_data or {}).get("state")
                        match = (actual_state == expected_state)
                        if not match:
                            raw_node_ver = (resp.raw_data or {}).get("version")
                            base_ver = version if isinstance(version, int) and version > 0 else 1
                            node_ver = (
                                raw_node_ver
                                if isinstance(raw_node_ver, int) and not isinstance(raw_node_ver, bool)
                                else 0
                            )
                            min_bump_version = max(node_ver + 1, base_ver + 1)
                        ok = (
                            has_vless
                            and match
                            and bool(resp.all_inbounds_verified)
                        )
                        return srv_id, ok, min_bump_version
                    if resp.result == SyncResult.FENCED and expected_node_epoch:
                        await refresh_hub_epoch_if_fenced(
                            client, srv_id, api_url, api_key, expected_node_epoch
                        )
                    return srv_id, False, None
            except Exception as exc:
                logger.warning(
                    "Failed to sync VLESS user %s (sub %s) to server %s: %s",
                    user_id,
                    sub_id,
                    srv_id,
                    exc,
                )
                return srv_id, False, None

        tasks = [
            _sync_one(t[0], t[1], t[2], t[3] if len(t) > 3 else None)
            for t in targets
        ]
        res_list = await asyncio.gather(*tasks)

        results: dict[int, bool] = {}
        max_bump_version: int | None = None
        for srv_id, ok, bump_ver in res_list:
            results[srv_id] = ok
            if bump_ver is not None:
                max_bump_version = bump_ver if max_bump_version is None else max(max_bump_version, bump_ver)

        return results, max_bump_version

    @staticmethod
    async def _execute_deprovision_on_nodes(
        targets: Sequence[NodeSyncTarget | tuple[int, str, str] | tuple[int, str, str, str | None]],
        client_uuid: str,
        version: int | None = None,
        services: tuple[str, ...] = ("vless",),
    ) -> dict[int, bool]:
        if not targets:
            return {}

        from services.xray_node_client import refresh_hub_epoch_if_fenced

        async def _deprov_one(
            srv_id: int, api_url: str, api_key: str, expected_node_epoch: str | None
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
                            expected_node_epoch=expected_node_epoch,
                            idempotency_key=f"{svc}:deprov:{client_uuid}:{version}",
                            service=svc,
                        )
                        verified = [
                            ib.lower() for ib in resp.verified_inbounds if isinstance(ib, str)
                        ] if resp.verified_inbounds else []
                        inbound_ok = any("vless" in ib for ib in verified) if svc == "vless" else True
                        if resp.result == SyncResult.APPLIED:
                            svc_ok = inbound_ok and bool(resp.all_inbounds_verified)
                        elif resp.result == SyncResult.ALREADY_NEWER:
                            actual_state = (resp.raw_data or {}).get("state")
                            svc_ok = (
                                inbound_ok
                                and (actual_state == "disabled")
                                and bool(resp.all_inbounds_verified)
                            )
                        elif resp.result == SyncResult.FENCED:
                            if expected_node_epoch:
                                await refresh_hub_epoch_if_fenced(
                                    client, srv_id, api_url, api_key, expected_node_epoch
                                )
                            all_ok = False
                            break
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
            _deprov_one(t[0], t[1], t[2], t[3] if len(t) > 3 else None)
            for t in targets
        ]
        res_list = await asyncio.gather(*tasks)
        return dict(res_list)

    @staticmethod
    def _resolve_std_device_limit(sub: Any, user: Any = None) -> int:
        """Return canonical Standard device limit for a subscription."""
        raw = getattr(sub, "device_limit", None) or getattr(user, "max_devices", None) or 2
        return max(1, int(raw))

    @staticmethod
    def _expand_std_client_items(
        device_uuids: Iterable[str],
        loc_codes: Sequence[str],
    ) -> list[tuple[str, str]]:
        """Expand base device UUIDs into canonical Standard (uuid, email) pairs across loc_codes."""
        items: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw_uuid in device_uuids:
            cl_uuid = str(raw_uuid or "").strip()
            if not cl_uuid:
                continue
            cl_norm = cl_uuid.lower()
            if cl_norm in seen:
                continue
            seen.add(cl_norm)
            items.append((cl_uuid, f"{cl_uuid}:std"))
            try:
                base_u = uuid.UUID(cl_uuid)
            except Exception:
                continue
            for lc in loc_codes:
                loc_u = str(uuid.uuid5(base_u, lc))
                loc_norm = loc_u.lower()
                if loc_norm not in seen:
                    seen.add(loc_norm)
                    items.append((loc_u, f"{cl_uuid}:{lc}:std"))
        return items

    @staticmethod
    def _is_active_standard_exit(server: Server) -> bool:
        """Return True if exit_node is active in Standard topology regardless of transient health state."""
        ex_extra = server.extra_data if isinstance(server.extra_data, dict) else {}
        return (
            bool(getattr(server, "is_active", True))
            and getattr(server, "lifecycle_status", None) in (None, ServerLifecycleStatus.ACTIVE)
            and ex_extra.get("in_standard") is not False
        )

    @staticmethod
    def _split_std_exit_location_codes(
        exit_nodes: list[Server],
        all_rev_exit_nodes: list[Server] | None = None,
    ) -> tuple[list[str], list[str]]:
        """Return (active_std_location_codes, disabled_std_location_codes) for Standard sync/revocation."""
        active_loc_codes: list[str] = []
        for ex in exit_nodes:
            ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
            if ex_extra.get("in_standard") is False:
                continue
            lc = str(ex_extra.get("location_code") or f"exit{ex.id}").strip().lower()
            if lc and lc not in active_loc_codes:
                active_loc_codes.append(lc)

        active_set = set(active_loc_codes)
        revoked_loc_codes: list[str] = []
        for ex in (all_rev_exit_nodes or ()):
            if VlessSubscriptionService._is_active_standard_exit(ex):
                continue
            ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
            lc = str(ex_extra.get("location_code") or f"exit{ex.id}").strip().lower()
            if lc and lc not in active_set and lc not in revoked_loc_codes:
                revoked_loc_codes.append(lc)

        return active_loc_codes, revoked_loc_codes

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
            list[NodeSyncTarget],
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
            std_limit = VlessSubscriptionService._resolve_std_device_limit(sub, user)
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

            all_rev_exit_nodes = await VlessSubscriptionService.get_all_exit_nodes_for_revocation(read_session)
            if desired_active:
                exit_nodes = await VlessSubscriptionService.get_configured_exit_nodes(read_session)
                loc_codes, disabled_std_locs = VlessSubscriptionService._split_std_exit_location_codes(
                    exit_nodes, all_rev_exit_nodes
                )
            else:
                exit_nodes = all_rev_exit_nodes
                loc_codes = []
                for ex in exit_nodes:
                    ex_extra = ex.extra_data if isinstance(ex.extra_data, dict) else {}
                    lc = str(ex_extra.get("location_code") or f"exit{ex.id}").strip().lower()
                    if lc and lc not in loc_codes:
                        loc_codes.append(lc)
                disabled_std_locs = []

            sync_items = VlessSubscriptionService._expand_std_client_items(dev_uuids, loc_codes)
            excess_expanded_uuids: list[str] = []
            seen_revoked_uuids: set[str] = set()
            if disabled_std_locs:
                for cl_uuid in all_sync_uuids:
                    try:
                        base_u = uuid.UUID(cl_uuid)
                        for dlc in disabled_std_locs:
                            rev_u = str(uuid.uuid5(base_u, dlc))
                            if rev_u not in seen_revoked_uuids:
                                seen_revoked_uuids.add(rev_u)
                                excess_expanded_uuids.append(rev_u)
                    except Exception:
                        pass

            if excess_uuids:
                for ex_u in excess_uuids:
                    for rev_u in VlessSubscriptionService._expand_revocation_uuids(ex_u, all_rev_exit_nodes):
                        if rev_u not in seen_revoked_uuids:
                            seen_revoked_uuids.add(rev_u)
                            excess_expanded_uuids.append(rev_u)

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

        async def _run_sync_pass(pass_version: int) -> tuple[dict[int, bool], bool, int | None]:
            pass_results: dict[int, bool] = {t[0]: True for t in targets}
            pass_ok = True
            pass_bump_min_ver: int | None = None
            fallback_items_by_srv: dict[int, list[tuple[str, str]]] = {}

            if sync_items:
                from services.xray_node_client import (
                    EPOCH_FENCING_ERROR_PREFIXES,
                    refresh_hub_epoch_if_fenced,
                )

                expected_uuids = {str(target_uuid).lower() for target_uuid, _ in sync_items}

                async def _batch_one(
                    srv_id: int, api_url: str, api_key: str, expected_node_epoch: str | None
                ) -> tuple[int, str, list[tuple[str, str]]]:
                    srv_payload = [
                        {
                            "uuid": target_uuid,
                            "email": target_email,
                            "is_active": desired_active,
                            "version": pass_version,
                            "service": "vless",
                            **({"expected_node_epoch": expected_node_epoch} if expected_node_epoch else {}),
                        }
                        for target_uuid, target_email in sync_items
                    ]
                    try:
                        async with XrayNodeClient(timeout=8.0, max_retries=1) as node_client:
                            supported, succeeded, failed = await node_client.batch_sync_clients(
                                api_url, api_key, srv_payload, timeout=8.0
                            )
                            if not supported:
                                return srv_id, "fallback", list(sync_items)
                            if not failed and expected_uuids.issubset(succeeded):
                                return srv_id, "ok", []
                            # If any item hit epoch fencing (even on partial success), refresh epoch and
                            # skip per-UUID fallback to avoid multiplying 412 storms.
                            if any(
                                str(err).startswith(EPOCH_FENCING_ERROR_PREFIXES)
                                for err in failed.values()
                            ):
                                if expected_node_epoch:
                                    await refresh_hub_epoch_if_fenced(
                                        node_client, srv_id, api_url, api_key, expected_node_epoch
                                    )
                                return srv_id, "unreachable", []
                            # If the batch HTTP request itself failed at transport/5xx level or hit
                            # node-side batch_timeout (even with partial succeeded items),
                            # do not multiply timeouts or 503s by running per-UUID fallback against the node.
                            if has_batch_timeout_failure(failed) or (
                                not succeeded and is_node_wide_batch_failure(failed)
                            ):
                                return srv_id, "unreachable", []
                        missing_items = [
                            item for item in sync_items if str(item[0]).lower() not in succeeded
                        ]
                        return srv_id, "fallback", missing_items or list(sync_items)
                    except Exception as exc:
                        logger.debug("Batch sync fast-path failed on server %s: %s", srv_id, exc)
                        return srv_id, "unreachable", []

                batch_res = await asyncio.gather(
                    *[_batch_one(t[0], t[1], t[2], t[3] if len(t) > 3 else None) for t in targets]
                )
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
                    res_item, bump_min_ver = await VlessSubscriptionService._execute_sync_to_nodes_with_status(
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
                    if bump_min_ver is not None:
                        pass_bump_min_ver = (
                            bump_min_ver
                            if pass_bump_min_ver is None
                            else max(pass_bump_min_ver, bump_min_ver)
                        )

            return pass_results, pass_ok, pass_bump_min_ver

        results, all_items_ok, needs_bump_min_ver = await _run_sync_pass(sub_version)

        async def _refresh_targets_epochs(curr_targets: list[NodeSyncTarget]) -> list[NodeSyncTarget]:
            if not curr_targets:
                return curr_targets

            async def _fetch(ep_sess: AsyncSession) -> dict[int, str | None]:
                ep_rows = (
                    await ep_sess.execute(
                        select(Server.id, Server.xray_instance_epoch).where(
                            Server.id.in_([t.server_id for t in curr_targets])
                        )
                    )
                ).all()
                return {int(row[0]): row[1] for row in ep_rows}

            if session is None:
                async with session_scope() as ep_session:
                    fresh_epochs = await _fetch(ep_session)
            else:
                fresh_epochs = await _fetch(session)
            return [
                NodeSyncTarget(
                    t.server_id,
                    t.api_url,
                    t.api_key,
                    fresh_epochs.get(t.server_id, t.expected_epoch),
                )
                for t in curr_targets
            ]

        # If node reported version conflict, bump version past the node's stored version before retrying.
        state_superseded = False
        if needs_bump_min_ver is not None:
            orig_sub_version = sub_version

            async def _bump_version(tx_session: AsyncSession) -> tuple[int, bool]:
                locked_sub = await vless_subscription_repo.lock_subscription_with_user(
                    tx_session, sub_id
                )
                if locked_sub is None:
                    return orig_sub_version, True
                cur_ver = int(getattr(locked_sub, "version", 1) or 1)
                if (
                    cur_ver != orig_sub_version
                    or str(getattr(locked_sub, "uuid", "") or "") != expected_uuid
                    or bool(getattr(locked_sub, "is_active", False)) != expected_is_active
                ):
                    if needs_bump_min_ver > cur_ver:
                        locked_sub.version = int(needs_bump_min_ver)
                        await tx_session.flush()
                    return orig_sub_version, True
                if desired_active:
                    user_obj = await tx_session.get(User, user_id)
                    still_allowed = bool(
                        user_obj is not None
                        and not getattr(user_obj, "financial_hold", False)
                        and not getattr(user_obj, "is_deleted", False)
                        and SubscriptionService.check_vpn_access(user_obj, vless_sub=locked_sub)
                    )
                    if not still_allowed:
                        locked_sub.version = max(cur_ver + 1, int(needs_bump_min_ver))
                        await tx_session.flush()
                        return orig_sub_version, True
                next_ver = max(cur_ver + 1, int(needs_bump_min_ver))
                locked_sub.version = next_ver
                await tx_session.flush()
                return next_ver, False

            if session is None:
                async with session_scope() as bump_session:
                    sub_version, state_superseded = await _bump_version(bump_session)
            else:
                sub_version, state_superseded = await _bump_version(session)

            if not state_superseded:
                targets = await _refresh_targets_epochs(targets)
                results, all_items_ok, _ = await _run_sync_pass(sub_version)
            else:
                all_items_ok = False

        if not state_superseded and excess_expanded_uuids:
            targets = await _refresh_targets_epochs(targets)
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
                    if node_epoch:
                        target = [(srv_tuple[0], srv_tuple[1], srv_tuple[2], node_epoch)]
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

                exit_nodes = await cls.get_configured_exit_nodes(session)
                all_rev_exit_nodes = await cls.get_all_exit_nodes_for_revocation(session)
            loc_codes, disabled_std_locs = cls._split_std_exit_location_codes(
                exit_nodes, all_rev_exit_nodes
            )

            total_eligible = 0
            has_failures = False
            sub_tasks: list[tuple[str, str, int, int, int]] = []
            revoke_tasks: list[tuple[str, int]] = []
            sub_devices: dict[int, set[str]] = {}

            for sub, user in rows:
                if not SubscriptionService.check_vpn_access(user, vless_sub=sub):
                    continue
                total_eligible += 1
                sub_ver = getattr(sub, "version", 1) or 1
                std_limit = cls._resolve_std_device_limit(sub, user)
                selected_devices = user_devices_map.get(user.id, [])[:std_limit]
                items = cls._expand_std_client_items(selected_devices, loc_codes)
                expected_for_sub: set[str] = set()
                for target_uuid, target_email in items:
                    sub_tasks.append((target_uuid, target_email, sub_ver, user.id, sub.id))
                    expected_for_sub.add(target_uuid)
                if disabled_std_locs:
                    for cl_uuid in set(selected_devices):
                        try:
                            base_u = uuid.UUID(cl_uuid)
                            for dlc in disabled_std_locs:
                                revoke_tasks.append((str(uuid.uuid5(base_u, dlc)), sub_ver))
                        except Exception:
                            pass
                sub_devices[sub.id] = expected_for_sub

            succeeded_by_sub: dict[int, set[str]] = {}
            fenced_subs: dict[int, int] = {}
            if sub_tasks:
                from services.xray_node_client import (
                    EPOCH_FENCING_ERROR_PREFIXES,
                    get_xray_node_client,
                    refresh_hub_epoch_if_fenced,
                )

                async with get_xray_node_client(timeout=60.0, max_retries=0) as node_client:
                    batch_payload = [
                        {
                            "uuid": target_uuid,
                            "email": target_email,
                            "is_active": True,
                            "version": s_ver,
                            "service": "vless",
                            **({"expected_node_epoch": node_epoch} if node_epoch else {}),
                        }
                        for target_uuid, target_email, s_ver, _u_id, _s_id in sub_tasks
                    ]
                    batch_supported, batch_succeeded, batch_failed, node_wide_aborted = await cls._batch_sync_chunked(
                        node_client, target[0][1], target[0][2], batch_payload, chunk_size=200
                    )
                    if node_epoch and any(
                        str(err).startswith(EPOCH_FENCING_ERROR_PREFIXES)
                        for err in batch_failed.values()
                    ):
                        await refresh_hub_epoch_if_fenced(
                            node_client, srv_id, target[0][1], target[0][2], node_epoch
                        )

                node_wide_failure = batch_supported and (
                    node_wide_aborted
                    or has_batch_timeout_failure(batch_failed)
                    or (not batch_succeeded and is_node_wide_batch_failure(batch_failed))
                )
                if batch_supported and not node_wide_failure:
                    for target_uuid, _target_email, _s_ver, u_id, s_id in sub_tasks:
                        norm_uuid = str(target_uuid).lower()
                        if norm_uuid in batch_succeeded and norm_uuid not in batch_failed:
                            succeeded_by_sub.setdefault(s_id, set()).add(target_uuid)
                        else:
                            err_msg = str(batch_failed.get(norm_uuid, ""))
                            if err_msg.startswith("already_newer"):
                                fenced_subs[s_id] = u_id
                            else:
                                has_failures = True
                elif node_wide_failure:
                    has_failures = True
                    for target_uuid, _target_email, _s_ver, _u_id, s_id in sub_tasks:
                        norm_uuid = str(target_uuid).lower()
                        if norm_uuid in batch_succeeded and norm_uuid not in batch_failed:
                            succeeded_by_sub.setdefault(s_id, set()).add(target_uuid)
                    sample_err = next(iter(batch_failed.values()), "chunked_batch_aborted")
                    logger.warning(
                        "Batch sync aborted for server %s due to node-level failure (%s); skipping per-UUID fallback",
                        srv_id,
                        sample_err,
                    )
                else:
                    sem = asyncio.Semaphore(20)

                    async def _sync_single(
                        target_uuid: str, target_email: str, s_ver: int, u_id: int, s_id: int
                    ) -> tuple[int, int, str, bool, bool]:
                        async with sem:
                            try:
                                res_map, bump_min_ver = await cls._execute_sync_to_nodes_with_status(
                                    target, target_uuid, True, version=s_ver, user_id=u_id, sub_id=s_id, email=target_email
                                )
                                return s_id, u_id, target_uuid, (res_map.get(srv_id) is True), (bump_min_ver is not None)
                            except Exception as e:
                                logger.warning(
                                    "Failed to provision target_uuid=%s for user_id=%s on server %s: %s",
                                    target_uuid,
                                    u_id,
                                    srv_id,
                                    e,
                                )
                                return s_id, u_id, target_uuid, False, False

                    results = await asyncio.gather(*[_sync_single(*t) for t in sub_tasks], return_exceptions=True)
                    for res in results:
                        if isinstance(res, Exception):
                            has_failures = True
                            continue
                        s_id, u_id, target_uuid, ok, needs_bump = res
                        if ok:
                            succeeded_by_sub.setdefault(s_id, set()).add(target_uuid)
                        elif needs_bump:
                            fenced_subs[s_id] = u_id
                        else:
                            has_failures = True

                # Self-heal active subscriptions that hit version fencing (`already_newer` state mismatch)
                # in bounded parallel batches via sync_user_to_nodes (re-verifies DB truth & bumps version).
                if fenced_subs:
                    fenced_items = list(fenced_subs.items())
                    if len(fenced_items) > MAX_BOOTSTRAP_FENCED_HEAL:
                        has_failures = True
                        fenced_batch = fenced_items[:MAX_BOOTSTRAP_FENCED_HEAL]
                    else:
                        fenced_batch = fenced_items
                    logger.info(
                        "Self-healing %d/%d version-fenced VLESS subscriptions during bootstrap on server %s",
                        len(fenced_batch),
                        len(fenced_items),
                        srv_id,
                    )
                    heal_sem = asyncio.Semaphore(BOOTSTRAP_FENCED_HEAL_CONCURRENCY)

                    async def _heal_one(fenced_sub_id: int, fenced_user_id: int) -> tuple[int, bool]:
                        async with heal_sem:
                            try:
                                heal_res = await cls.sync_user_to_nodes(None, fenced_user_id)
                                return fenced_sub_id, (heal_res.get(srv_id) is True)
                            except Exception as heal_exc:
                                logger.warning(
                                    "Failed self-healing version-fenced VLESS sub %s (user_id=%s) on server %s: %s",
                                    fenced_sub_id,
                                    fenced_user_id,
                                    srv_id,
                                    heal_exc,
                                )
                                return fenced_sub_id, False

                    heal_results = await asyncio.gather(*(_heal_one(sid, uid) for sid, uid in fenced_batch))
                    for fenced_sub_id, healed_ok in heal_results:
                        if healed_ok:
                            succeeded_by_sub[fenced_sub_id] = set(sub_devices.get(fenced_sub_id, set()))
                        else:
                            has_failures = True

            for sub_id, exp_uuids in sub_devices.items():
                if succeeded_by_sub.get(sub_id, set()) == exp_uuids:
                    synced_count += 1

            if revoke_tasks and not has_failures:
                from services.xray_node_client import get_xray_node_client

                dedup_revoke: dict[str, int] = {}
                for r_uuid, r_ver in revoke_tasks:
                    if r_ver > dedup_revoke.get(r_uuid, 0):
                        dedup_revoke[r_uuid] = r_ver
                revoke_payload = [
                    {
                        "uuid": r_uuid,
                        "is_active": False,
                        "version": r_ver,
                        "service": "vless",
                        **({"expected_node_epoch": node_epoch} if node_epoch else {}),
                    }
                    for r_uuid, r_ver in dedup_revoke.items()
                ]
                try:
                    from services.xray_node_client import (
                        EPOCH_FENCING_ERROR_PREFIXES,
                        refresh_hub_epoch_if_fenced,
                    )

                    async with get_xray_node_client(timeout=30.0, max_retries=0) as node_client:
                        rev_supported, _rev_succeeded, rev_failed, rev_aborted = await cls._batch_sync_chunked(
                            node_client, target[0][1], target[0][2], revoke_payload, chunk_size=200
                        )
                        if node_epoch and any(
                            str(err).startswith(EPOCH_FENCING_ERROR_PREFIXES)
                            for err in rev_failed.values()
                        ):
                            await refresh_hub_epoch_if_fenced(
                                node_client, srv_id, target[0][1], target[0][2], node_epoch
                            )
                    if not rev_supported:
                        for r_uuid, r_ver in dedup_revoke.items():
                            rev_res = await cls._execute_deprovision_on_nodes(
                                target, r_uuid, version=r_ver, services=("vless",)
                            )
                            if rev_res.get(srv_id) is not True:
                                has_failures = True
                    elif rev_aborted or rev_failed:
                        has_failures = True
                        logger.warning(
                            "Partial failure revoking %d disabled exit UUIDs on server %s (aborted=%s, sample=%s)",
                            len(rev_failed),
                            srv_id,
                            rev_aborted,
                            next(iter(rev_failed.items()), None),
                        )
                except Exception as exc:
                    has_failures = True
                    logger.warning("Batch revoke of disabled exit UUIDs on server %s failed: %s", srv_id, exc)

            # Record synchronized epoch in server extra_data ONLY if all eligible subscriptions succeeded without failures
            if not has_failures and synced_count == total_eligible:
                async with session_scope() as session:
                    server = await session.get(Server, srv_id, with_for_update=True)
                    if server and node_epoch and server.xray_instance_epoch == node_epoch:
                        extra = dict(server.extra_data or {})
                        extra["vless_synced_epoch"] = node_epoch
                        server.extra_data = extra
                        flag_modified(server, "extra_data")
                        await session.flush()
                    elif server and node_epoch and server.xray_instance_epoch != node_epoch:
                        logger.warning(
                            "Skipped stamping vless_synced_epoch for server %s: epoch changed during bootstrap (%s -> %s)",
                            srv_id,
                            node_epoch,
                            server.xray_instance_epoch,
                        )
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

    @staticmethod
    async def _batch_sync_chunked(
        node_client: XrayNodeClient,
        api_url: str,
        api_key: str,
        payload: list[dict[str, Any]],
        *,
        chunk_size: int = 200,
    ) -> tuple[bool, set[str], dict[str, str], bool]:
        """Send batch_sync_clients in <= chunk_size slices to stay below node max_length."""
        from services.xray_node_client import EPOCH_FENCING_ERROR_PREFIXES

        supported = True
        succeeded: set[str] = set()
        failed: dict[str, str] = {}
        node_wide_aborted = False
        for start in range(0, len(payload), chunk_size):
            c_sup, c_ok, c_failed = await node_client.batch_sync_clients(
                api_url, api_key, payload[start : start + chunk_size]
            )
            if not c_sup:
                if start == 0:
                    return False, set(), {}, False
                node_wide_aborted = True
                break
            succeeded.update(c_ok)
            failed.update(c_failed)
            if (
                any(
                    str(err).startswith(EPOCH_FENCING_ERROR_PREFIXES)
                    for err in c_failed.values()
                )
                or has_batch_timeout_failure(c_failed)
                or (not c_ok and is_node_wide_batch_failure(c_failed))
            ):
                node_wide_aborted = True
                break
        return supported, succeeded, failed, node_wide_aborted

    @classmethod
    async def apply_due_standard_downgrades(
        cls, session: AsyncSession, *, now=None
    ) -> int:
        """Apply deferred Standard downgrades and queue background node sync for downgraded users."""
        return await vless_subscription_repo.apply_due_standard_downgrades(
            session,
            now=now,
            on_user_downgraded=cls.ensure_synced_background,
        )

    @classmethod
    def sync_all_active_to_server_background(cls, server_id: int) -> asyncio.Task:
        """Spawn background server provisioning with GC task protection."""
        task = asyncio.create_task(cls.sync_all_active_to_server(server_id))
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        return task
