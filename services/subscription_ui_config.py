"""Shared configuration helpers for subscription UI, auto cards, route order profiles, and feed stubs."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import ipaddress
import json
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from bot import texts
from config import constants
from database.repositories.system_settings_repo import get_system_setting, set_system_setting

SUBSCRIPTION_ORDER_SETTING_KEYS: dict[str, str] = {
    "combo": "subscription_server_order",
    "standard": "subscription_server_order_standard",
    "bi": "subscription_server_order_bi",
}

VALID_ANNOUNCE_MODES = frozenset({"append", "replace"})
DEFAULT_ANNOUNCE_MODE = "append"

AUTO_CARDS_SETTING_KEY = "sub_auto_cards_config"
BI_PRESETS_SETTING_KEY = "sub_bi_presets_config"
STUB_TEXTS_SETTING_KEY = "sub_stub_texts"
HIDDEN_CDNS_SETTING_KEY = "sub_hidden_cdns"

VALID_BI_CDNS: tuple[str, ...] = ("cdn_yandex", "cdn_turboflare")

SUBSCRIPTION_ROUTE_KEY_RE = re.compile(
    r"^(?:auto:(?:standard|bi)|bi:preset:(?:primary|backup|backup2)|exit:([1-9]\d*):(standard|cdn_yandex|cdn_turboflare))$"
)

BI_PRESET_SPECS: tuple[dict[str, Any], ...] = (
    {
        "slot": "primary",
        "key": "bi:preset:primary",
        "label": "Основная",
        "default_enabled": True,
        "default_icon": "🌐",
        "default_title": "Основная",
        "default_badge": "Автовыбор",
        "default_address": "",
        "default_profile": "prod",
    },
    {
        "slot": "backup",
        "key": "bi:preset:backup",
        "label": "Резерв",
        "default_enabled": True,
        "default_icon": "🌐",
        "default_title": "Резерв",
        "default_badge": "Запасной канал",
        "default_address": "188.72.112.2",
        "default_profile": "prod",
    },
    {
        "slot": "backup2",
        "key": "bi:preset:backup2",
        "label": "Резерв 2",
        "default_enabled": True,
        "default_icon": "🌐",
        "default_title": "Резерв 2",
        "default_badge": "Ускоренный",
        "default_address": "",
        "default_profile": "fast",
    },
)

BI_PRESET_SPECS_BY_SLOT: dict[str, dict[str, Any]] = {
    spec["slot"]: spec for spec in BI_PRESET_SPECS
}

AUTO_CARD_DEFAULTS: dict[str, dict[str, str]] = {
    "standard": {
        "key": "auto:standard",
        "contour": "standard",
        "default_title": "⚡ Авто · Стандарт",
        "default_badge": "Автовыбор сервера",
        "default_ping_url": constants.DEFAULT_AUTO_PING_URL,
    },
    "bi": {
        "key": "auto:bi",
        "contour": "bi",
        "default_title": "⚡ Авто · БЕЛЫЙ ИНТЕРНЕТ",
        "default_badge": "Автовыбор сервера",
        "default_ping_url": constants.DEFAULT_AUTO_PING_URL,
    },
}


@dataclass(frozen=True)
class StubSpec:
    key: str
    group: str  # "full" | "inline"
    label: str
    default_title: str
    default_desc: str
    default_announce: str | None = None
    vars_hint: str = ""


STUB_SPECS: tuple[StubSpec, ...] = (
    StubSpec(
        key="expired",
        group="full",
        label="Подписка закончилась",
        vars_hint="{bot_username}",
        default_title=texts.VLESS_FEED_EXPIRED_TITLE,
        default_desc="Откройте @{bot_username}",
        default_announce=texts.VLESS_FEED_EXPIRED_NOTICE,
    ),
    StubSpec(
        key="wi_exhausted",
        group="full",
        label="Трафик закончился (0 ГБ)",
        vars_hint="{bot_username}",
        default_title=texts.WL_FEED_EXHAUSTED_TITLE,
        default_desc="Откройте @{bot_username}",
        default_announce=texts.WL_FEED_EXHAUSTED_NOTICE,
    ),
    StubSpec(
        key="wi_disabled",
        group="full",
        label="Доступ отключён админом",
        vars_hint="{bot_username}",
        default_title=texts.WL_FEED_DISABLED_TITLE,
        default_desc="Откройте @{bot_username}",
        default_announce=texts.WL_FEED_DISABLED_NOTICE,
    ),
    StubSpec(
        key="financial_hold",
        group="full",
        label="Доступ приостановлен (холд)",
        vars_hint="{bot_username}",
        default_title="⛔ Доступ приостановлен",
        default_desc="Откройте @{bot_username}",
        default_announce="⛔ Доступ временно приостановлен. Напишите в поддержку: @{bot_username}",
    ),
    StubSpec(
        key="device_limit",
        group="full",
        label="Превышен лимит устройств",
        vars_hint="{active}, {limit}, {bot_username}",
        default_title=texts.VLESS_FEED_DEVICE_LIMIT_TITLE,
        default_desc="Откройте @{bot_username}",
        default_announce=texts.VLESS_FEED_DEVICE_LIMIT_NOTICE,
    ),
    StubSpec(
        key="churn_limit",
        group="full",
        label="Лимит смен устройств в сутки",
        vars_hint="{limit}, {bot_username}",
        default_title=texts.VLESS_FEED_DEVICE_LIMIT_TITLE,
        default_desc="Откройте @{bot_username}",
        default_announce=texts.VLESS_FEED_CHURN_LIMIT_NOTICE,
    ),
    StubSpec(
        key="inline_std_limit",
        group="inline",
        label="Стандарт: лимит устройств",
        vars_hint="{limit}",
        default_title=texts.FEED_STUB_STD_DEVICE_LIMIT,
        default_desc="Управление в кабинете",
    ),
    StubSpec(
        key="inline_std_expired",
        group="inline",
        label="Стандарт: истёк (при активном БИ)",
        default_title=texts.FEED_STUB_STD_EXPIRED,
        default_desc="Управление в кабинете",
    ),
    StubSpec(
        key="inline_wi_exhausted",
        group="inline",
        label="БИ: 0 ГБ (при активном Стандарте)",
        default_title=texts.FEED_STUB_WI_EXHAUSTED,
        default_desc="Докупите ГБ в кабинете",
    ),
    StubSpec(
        key="inline_wi_expired",
        group="inline",
        label="БИ: истёк (при активном Стандарте)",
        default_title=texts.FEED_STUB_WI_EXPIRED,
        default_desc="Продлите в кабинете",
    ),
    StubSpec(
        key="inline_wi_disabled",
        group="inline",
        label="БИ: отключён (при активном Стандарте)",
        default_title=texts.FEED_STUB_WI_DISABLED,
        default_desc="Поддержка в кабинете",
    ),
    StubSpec(
        key="inline_wi_limit",
        group="inline",
        label="БИ: лимит устройств",
        vars_hint="{limit}",
        default_title=texts.FEED_STUB_WI_DEVICE_LIMIT,
        default_desc="Управление в кабинете",
    ),
)

STUB_SPECS_BY_KEY: dict[str, StubSpec] = {spec.key: spec for spec in STUB_SPECS}


def _parse_json_dict(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def normalize_auto_cards_dict(raw_data: object) -> dict[str, dict[str, str]]:
    """Normalize stored auto cards config with defaults."""
    data = _parse_json_dict(raw_data)

    out: dict[str, dict[str, str]] = {}
    for scope, meta in AUTO_CARD_DEFAULTS.items():
        entry = data.get(scope) if isinstance(data.get(scope), dict) else {}
        raw_mode = str(entry.get("mode") or "").strip().lower()
        mode = raw_mode if raw_mode in constants.VALID_SUB_AUTO_MODES else constants.DEFAULT_SUB_AUTO_MODE
        title = str(entry.get("title") or "").strip()[:120] or meta["default_title"]
        badge_raw = entry.get("badge")
        badge = meta["default_badge"] if badge_raw is None else str(badge_raw).strip()[:30]
        ping_url = str(entry.get("ping_url") or "").strip()[:300] or constants.DEFAULT_AUTO_PING_URL
        out[scope] = {
            "key": meta["key"],
            "contour": meta["contour"],
            "default_title": meta["default_title"],
            "default_badge": meta["default_badge"],
            "default_ping_url": meta["default_ping_url"],
            "mode": mode,
            "title": title,
            "badge": badge,
            "ping_url": ping_url,
        }
    return out


async def load_auto_cards_config(session: AsyncSession) -> dict[str, dict[str, str]]:
    """Load per-contour Auto cards config from SystemSetting."""
    raw_cfg = await get_system_setting(session, AUTO_CARDS_SETTING_KEY, None)
    return normalize_auto_cards_dict(raw_cfg)


async def save_auto_cards_config(
    session: AsyncSession,
    cards_patch: dict[str, dict[str, Any]],
    *,
    updated_by: int | None = None,
) -> dict[str, dict[str, str]]:
    """Persist per-contour Auto cards config."""
    current = await load_auto_cards_config(session)
    merged: dict[str, dict[str, str]] = {}
    for scope, meta in AUTO_CARD_DEFAULTS.items():
        cur_item = current[scope]
        patch_item = cards_patch.get(scope) if isinstance(cards_patch.get(scope), dict) else {}
        raw_mode = patch_item.get("mode")
        mode = (
            str(raw_mode).strip().lower()
            if raw_mode is not None and str(raw_mode).strip().lower() in constants.VALID_SUB_AUTO_MODES
            else cur_item["mode"]
        )
        raw_title = patch_item.get("title")
        title = (
            (str(raw_title).strip()[:120] or meta["default_title"])
            if raw_title is not None
            else cur_item["title"]
        )
        raw_badge = patch_item.get("badge")
        badge = str(raw_badge).strip()[:30] if raw_badge is not None else cur_item["badge"]
        raw_ping = patch_item.get("ping_url")
        ping_url = (
            (str(raw_ping).strip()[:300] or meta["default_ping_url"])
            if raw_ping is not None
            else cur_item["ping_url"]
        )
        merged[scope] = {
            "mode": mode,
            "title": title,
            "badge": badge,
            "ping_url": ping_url,
        }

    encoded = json.dumps(merged, ensure_ascii=False, separators=(",", ":"))
    await set_system_setting(session, AUTO_CARDS_SETTING_KEY, encoded, updated_by=updated_by)
    return normalize_auto_cards_dict(merged)


def build_stubs_payload(raw_overrides: object) -> list[dict[str, Any]]:
    """Return full ordered list of stub definitions + effective customized values."""
    overrides = _parse_json_dict(raw_overrides)
    result: list[dict[str, Any]] = []
    for spec in STUB_SPECS:
        ov = overrides.get(spec.key) if isinstance(overrides.get(spec.key), dict) else {}
        title_raw = ov.get("title")
        desc_raw = ov.get("desc")
        title = str(title_raw).strip()[:100] if isinstance(title_raw, str) and title_raw.strip() else spec.default_title
        desc = str(desc_raw).strip()[:30] if isinstance(desc_raw, str) else spec.default_desc
        announce: str | None = None
        if spec.default_announce is not None:
            ann_raw = ov.get("announce")
            announce = (
                str(ann_raw).strip()[:200]
                if isinstance(ann_raw, str) and ann_raw.strip()
                else spec.default_announce
            )
        result.append(
            {
                "key": spec.key,
                "group": spec.group,
                "label": spec.label,
                "vars_hint": spec.vars_hint,
                "default_title": spec.default_title,
                "default_desc": spec.default_desc,
                "default_announce": spec.default_announce,
                "title": title,
                "desc": desc,
                "announce": announce,
            }
        )
    return result


async def load_stub_texts_map(session: AsyncSession) -> dict[str, dict[str, Any]]:
    """Load effective stub texts keyed by stub identifier."""
    raw = await get_system_setting(session, STUB_TEXTS_SETTING_KEY, None)
    return {item["key"]: item for item in build_stubs_payload(raw)}


async def save_stub_texts(
    session: AsyncSession,
    updates: dict[str, dict[str, Any]],
    *,
    updated_by: int | None = None,
) -> list[dict[str, Any]]:
    """Merge stub overrides (resetting items equal to defaults) and persist JSON."""
    raw = await get_system_setting(session, STUB_TEXTS_SETTING_KEY, None)
    stored = _parse_json_dict(raw)
    next_stored: dict[str, dict[str, str]] = {}

    for spec in STUB_SPECS:
        cur_ov = stored.get(spec.key) if isinstance(stored.get(spec.key), dict) else {}
        patch = updates.get(spec.key) if isinstance(updates.get(spec.key), dict) else None

        if patch is None:
            cand_title = cur_ov.get("title")
            cand_desc = cur_ov.get("desc")
            cand_ann = cur_ov.get("announce")
        else:
            cand_title = patch.get("title")
            cand_desc = patch.get("desc")
            cand_ann = patch.get("announce")

        eff_title = (
            str(cand_title).strip()[:100]
            if isinstance(cand_title, str) and cand_title.strip()
            else spec.default_title
        )
        eff_desc = str(cand_desc).strip()[:30] if isinstance(cand_desc, str) else spec.default_desc

        ov_entry: dict[str, str] = {}
        if eff_title != spec.default_title:
            ov_entry["title"] = eff_title
        if eff_desc != spec.default_desc:
            ov_entry["desc"] = eff_desc
        if spec.default_announce is not None:
            eff_ann = (
                str(cand_ann).strip()[:200]
                if isinstance(cand_ann, str) and cand_ann.strip()
                else spec.default_announce
            )
            if eff_ann != spec.default_announce:
                ov_entry["announce"] = eff_ann

        if ov_entry:
            next_stored[spec.key] = ov_entry

    encoded = json.dumps(next_stored, ensure_ascii=False, separators=(",", ":")) if next_stored else None
    await set_system_setting(session, STUB_TEXTS_SETTING_KEY, encoded, updated_by=updated_by)
    return build_stubs_payload(next_stored)


def render_stub_template(
    template: str,
    *,
    bot_username: str = "",
    active: int | str | None = None,
    limit: int | str | None = None,
) -> str:
    """Safely substitute supported stub variables without raising on stray braces."""
    out = str(template or "")
    out = out.replace("{bot_username}", bot_username or "")
    if active is not None:
        out = out.replace("{active}", str(active))
    if limit is not None:
        out = out.replace("{limit}", str(limit))
    return out


def normalize_hidden_cdns(raw: object) -> list[str]:
    """Normalize hidden BI CDN identifiers into canonical order."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except ValueError:
            return []
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    found = {item.strip().lower() for item in raw if isinstance(item, str)}
    return [cdn for cdn in VALID_BI_CDNS if cdn in found]


async def load_hidden_cdns(session: AsyncSession) -> list[str]:
    """Load globally hidden BI CDN identifiers from SystemSetting."""
    raw = await get_system_setting(session, HIDDEN_CDNS_SETTING_KEY, None)
    return normalize_hidden_cdns(raw)


async def save_hidden_cdns(
    session: AsyncSession,
    hidden_cdns: Iterable[str],
    *,
    updated_by: int | None = None,
) -> list[str]:
    """Persist globally hidden BI CDN identifiers in SystemSetting."""
    normalized = normalize_hidden_cdns(list(hidden_cdns))
    encoded = json.dumps(normalized, separators=(",", ":")) if normalized else None
    await set_system_setting(session, HIDDEN_CDNS_SETTING_KEY, encoded, updated_by=updated_by)
    return normalized


def compose_announce_text(*, auto_summary: str, custom_text: str, mode: str) -> str:
    """Combine automatic status summary with optional admin custom banner (max 200 chars)."""
    clean_auto = (auto_summary or "").strip()
    clean_custom = (custom_text or "").strip()
    if not clean_custom:
        return clean_auto[:200]
    if str(mode or DEFAULT_ANNOUNCE_MODE).strip().lower() == "replace":
        return clean_custom[:200]
    combined = f"{clean_auto}\n{clean_custom}" if clean_auto else clean_custom
    return combined[:200]


def is_valid_bi_preset_address(value: str) -> bool:
    """Validate a public IPv4 address or strict ASCII FQDN for CDN edge override."""
    clean = str(value or "").strip()
    if not clean or len(clean) > 253:
        return False
    try:
        ip = ipaddress.IPv4Address(clean)
        return ip.is_global
    except ValueError:
        pass
    if clean.startswith(".") or clean.endswith(".") or "." not in clean:
        return False
    labels = clean.split(".")
    if len(labels[-1]) < 2 or labels[-1].isdigit():
        return False
    return all(
        bool(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label))
        for label in labels
    )


def _normalize_bi_preset_badge_for_dedup(badge: str) -> str:
    clean = str(badge or "").strip().lower()
    return "" if clean == "none" else clean


def _sanitize_bi_preset_text(value: object, *, max_len: int) -> str:
    clean = str(value or "")
    for ch in ("?", "&", "\r", "\n"):
        clean = clean.replace(ch, " ")
    return clean.strip()[:max_len]


def _sanitize_bi_preset_icon(value: object) -> str:
    clean = str(value or "")
    for ch in ("?", "&", "\r", "\n"):
        clean = clean.replace(ch, "")
    clean = clean.strip()[:16]
    if len(clean) == 2 and clean.isascii() and clean.isalpha():
        code = clean.upper()
        return chr(0x1F1E6 + ord(code[0]) - ord("A")) + chr(0x1F1E6 + ord(code[1]) - ord("A"))
    return clean


def compose_bi_preset_display_title(icon: object, title: object) -> str:
    """Combine optional preset icon (emoji/flag) and title without duplicating the prefix."""
    clean_icon = _sanitize_bi_preset_icon(icon)
    clean_title = _sanitize_bi_preset_text(title, max_len=60)
    if not clean_title:
        return ""
    if not clean_icon or clean_title.startswith(clean_icon):
        return clean_title
    return f"{clean_icon} {clean_title}"[:60]


def normalize_bi_presets_dict(raw_data: object) -> dict[str, Any]:
    """Normalize stored server-side BI auto presets config with defaults."""
    data = _parse_json_dict(raw_data)
    enabled = bool(data.get("enabled", False))
    raw_cards_obj = data.get("cards")
    cards_by_slot: dict[str, dict[str, Any]] = {}
    if isinstance(raw_cards_obj, dict):
        for slot, val in raw_cards_obj.items():
            if isinstance(slot, str) and isinstance(val, dict):
                cards_by_slot[slot.strip().lower()] = val
    elif isinstance(raw_cards_obj, list):
        for item in raw_cards_obj:
            if isinstance(item, dict) and isinstance(item.get("slot"), str):
                cards_by_slot[item["slot"].strip().lower()] = item

    cards: list[dict[str, Any]] = []
    for spec in BI_PRESET_SPECS:
        slot = spec["slot"]
        entry = cards_by_slot.get(slot, {})
        card_enabled = (
            bool(entry["enabled"])
            if "enabled" in entry and entry["enabled"] is not None
            else bool(spec["default_enabled"])
        )
        raw_title = entry.get("title")
        if "icon" in entry and entry["icon"] is not None:
            icon = _sanitize_bi_preset_icon(entry["icon"])
            title = (
                _sanitize_bi_preset_text(raw_title, max_len=60) or spec["default_title"]
                if raw_title is not None
                else spec["default_title"]
            )
        elif raw_title is not None:
            parsed_title = _sanitize_bi_preset_text(raw_title, max_len=60)
            def_icon = str(spec["default_icon"])
            if not parsed_title:
                icon = def_icon
                title = spec["default_title"]
            elif def_icon and parsed_title.startswith(f"{def_icon} "):
                icon = def_icon
                title = parsed_title[len(def_icon) :].strip() or spec["default_title"]
            else:
                icon = ""
                title = parsed_title
        else:
            icon = str(spec["default_icon"])
            title = spec["default_title"]
        raw_badge = entry.get("badge")
        badge = (
            _sanitize_bi_preset_text(raw_badge, max_len=30)
            if raw_badge is not None
            else spec["default_badge"]
        )
        raw_addr = entry.get("address")
        if raw_addr is None:
            address = spec["default_address"]
        else:
            cand_addr = str(raw_addr).strip()
            address = cand_addr if (not cand_addr or is_valid_bi_preset_address(cand_addr)) else spec["default_address"]
        raw_profile = str(entry.get("profile") or "").strip().lower()
        profile = (
            raw_profile
            if raw_profile in constants.VALID_BI_PRESET_PROFILES
            else spec["default_profile"]
        )
        cards.append(
            {
                "slot": slot,
                "key": spec["key"],
                "label": spec["label"],
                "enabled": card_enabled,
                "icon": icon,
                "title": title,
                "badge": badge,
                "address": address,
                "profile": profile,
                "default_enabled": spec["default_enabled"],
                "default_icon": spec["default_icon"],
                "default_title": spec["default_title"],
                "default_badge": spec["default_badge"],
                "default_address": spec["default_address"],
                "default_profile": spec["default_profile"],
            }
        )

    return {
        "enabled": enabled,
        "cards": cards,
    }


async def load_bi_presets_config(session: AsyncSession) -> dict[str, Any]:
    """Load server-side BI auto presets config from SystemSetting."""
    raw_cfg = await get_system_setting(session, BI_PRESETS_SETTING_KEY, None)
    return normalize_bi_presets_dict(raw_cfg)


async def save_bi_presets_config(
    session: AsyncSession,
    patch: dict[str, Any],
    *,
    updated_by: int | None = None,
) -> dict[str, Any]:
    """Validate, merge, and persist server-side BI auto presets config."""
    current = await load_bi_presets_config(session)
    next_enabled = (
        bool(patch["enabled"])
        if "enabled" in patch and patch["enabled"] is not None
        else bool(current["enabled"])
    )

    patch_cards_raw = patch.get("cards")
    patch_by_slot: dict[str, dict[str, Any]] = {}
    if isinstance(patch_cards_raw, dict):
        for slot, val in patch_cards_raw.items():
            if isinstance(slot, str) and isinstance(val, dict):
                patch_by_slot[slot.strip().lower()] = val
    elif isinstance(patch_cards_raw, list):
        for item in patch_cards_raw:
            if isinstance(item, dict) and isinstance(item.get("slot"), str):
                patch_by_slot[item["slot"].strip().lower()] = item

    cur_by_slot = {c["slot"]: c for c in current["cards"]}
    merged_cards: dict[str, dict[str, Any]] = {}
    seen_enabled_labels: set[tuple[str, str]] = set()
    enabled_count = 0

    for spec in BI_PRESET_SPECS:
        slot = spec["slot"]
        cur = cur_by_slot[slot]
        p = patch_by_slot.get(slot, {})

        c_enabled = (
            bool(p["enabled"])
            if "enabled" in p and p["enabled"] is not None
            else bool(cur["enabled"])
        )
        c_icon = (
            _sanitize_bi_preset_icon(p["icon"])
            if "icon" in p and p["icon"] is not None
            else cur["icon"]
        )
        c_title = (
            _sanitize_bi_preset_text(p["title"], max_len=60) or spec["default_title"]
            if "title" in p and p["title"] is not None
            else cur["title"]
        )
        c_badge = (
            _sanitize_bi_preset_text(p["badge"], max_len=30)
            if "badge" in p and p["badge"] is not None
            else cur["badge"]
        )
        if "address" in p and p["address"] is not None:
            c_addr = str(p["address"]).strip()
            if c_addr and not is_valid_bi_preset_address(c_addr):
                raise ValueError(
                    f"Некорректный адрес в «{spec['label']}»: допустимо пусто, IPv4 или домен"
                )
        else:
            c_addr = cur["address"]

        if "profile" in p and p["profile"] is not None:
            c_profile = str(p["profile"]).strip().lower()
            if c_profile not in constants.VALID_BI_PRESET_PROFILES:
                raise ValueError(f"Некорректный профиль в «{spec['label']}»: {c_profile!r}")
        else:
            c_profile = cur["profile"]

        if c_enabled:
            enabled_count += 1
            if next_enabled:
                display_title = compose_bi_preset_display_title(c_icon, c_title)
                label_key = (display_title.lower(), _normalize_bi_preset_badge_for_dedup(c_badge))
                if label_key in seen_enabled_labels:
                    raise ValueError(
                        f"Дублируется название и бейдж у включённых карточек: «{display_title}»"
                    )
                seen_enabled_labels.add(label_key)

        merged_cards[slot] = {
            "enabled": c_enabled,
            "icon": c_icon,
            "title": c_title,
            "badge": c_badge,
            "address": c_addr,
            "profile": c_profile,
        }

    if next_enabled and enabled_count == 0:
        raise ValueError("При включённом авто-режиме должна быть активна хотя бы 1 карточка")

    stored = {"enabled": next_enabled, "cards": merged_cards}
    encoded = json.dumps(stored, ensure_ascii=False, separators=(",", ":"))
    await set_system_setting(session, BI_PRESETS_SETTING_KEY, encoded, updated_by=updated_by)
    return normalize_bi_presets_dict(stored)
