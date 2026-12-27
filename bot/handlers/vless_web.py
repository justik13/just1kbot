"""HTTP subscription feed endpoint for standard access (/sub/access/{token} and /sub/vless/{token})."""

from __future__ import annotations

import base64
import functools
import html
import json
import logging
import os
from pathlib import Path
import re
from typing import Any
import urllib.parse

from aiohttp import web

from bot import texts
from config import constants
from config.enums import WhiteInternetStatus
from database.connection import session_scope
from database.models import Server
from database.repositories import (
    user_devices_repo,
    users_repo,
    vless_subscription_repo,
    white_internet_repo,
)
from database.repositories.system_settings_repo import get_system_setting
from services.subscription import SubscriptionService
from services.subscription_auto_builder import (
    build_bi_auto_card,
    build_standard_auto_card,
    build_subscription_json_array,
)
from services.subscription_ui_config import (
    DEFAULT_ANNOUNCE_MODE,
    SUBSCRIPTION_ORDER_SETTING_KEYS,
    VALID_ANNOUNCE_MODES,
    VALID_BI_CDNS,
    compose_announce_text,
    is_valid_bi_preset_address,
    load_auto_cards_config,
    load_bi_presets_config,
    load_hidden_cdns,
    load_stub_texts_map,
    render_stub_template,
)
from services.vless_subscription_service import VlessSubscriptionService
from services.white_internet_service import WhiteInternetService
from utils.client_parser import extract_device_metadata, parse_client_from_user_agent
from utils.datetime_helpers import is_permanent_subscription, now_utc
from utils.formatters import format_plural
from utils.http_rate_limiter import HttpRateLimiter, get_trusted_client_ip

logger = logging.getLogger(__name__)

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


@functools.lru_cache(maxsize=1)
def get_shared_design_tokens_css() -> str:
    """Read shared Mini App design tokens as the single source of truth for all web surfaces."""
    tokens_path = Path(__file__).resolve().parents[2] / "frontend" / "miniapp" / "css" / "tokens.css"
    return tokens_path.read_text(encoding="utf-8")


@functools.lru_cache(maxsize=1)
def get_vless_landing_active_html() -> str:
    """Assemble modular landing template from single-source guides data with inline Base64 screenshots."""
    from services.guides_content import render_landing_connect_links, render_landing_guide_sections

    landing_dir = _TEMPLATES_DIR / "vless_landing"
    if not landing_dir.is_dir():
        raise FileNotFoundError(f"Landing directory not found: {landing_dir}")

    base = (landing_dir / "base.html").read_text(encoding="utf-8")
    css = (landing_dir / "css" / "landing.css").read_text(encoding="utf-8")
    js = (landing_dir / "js" / "landing.js").read_text(encoding="utf-8")
    connect_view = render_landing_connect_links(
        (landing_dir / "views" / "connect_view.html").read_text(encoding="utf-8")
    )
    guides_view = (landing_dir / "views" / "guides_view.html").read_text(encoding="utf-8")

    sections = render_landing_guide_sections()
    guide_ios = sections["ios"]
    guide_android = sections["android"]
    guide_desktop = sections["desktop"]
    guide_faq = sections["faq"]

    assets_dir = landing_dir / "assets"
    asset_placeholders = {
        "{{IMG_IOS_1}}": "ios_01_profile.jpg",
        "{{IMG_IOS_2}}": "ios_02_kazakhstan.jpg",
        "{{IMG_IOS_3}}": "ios_03_payment.jpg",
        "{{IMG_IOS_4}}": "ios_04_appstore.jpg",
        "{{IMG_ANDROID_APK}}": "android_apk_warning.jpg",
    }
    missing_assets = [fn for fn in asset_placeholders.values() if not (assets_dir / fn).is_file()]
    if missing_assets:
        raise FileNotFoundError(f"Missing required landing asset files: {missing_assets}")

    for placeholder, filename in asset_placeholders.items():
        img_path = assets_dir / filename
        b64_data = base64.b64encode(img_path.read_bytes()).decode("ascii")
        data_uri = f"data:image/jpeg;base64,{b64_data}"
        guide_ios = guide_ios.replace(placeholder, data_uri)
        guide_android = guide_android.replace(placeholder, data_uri)

    guides_view = (
        guides_view.replace("<!-- {{GUIDE_IOS}} -->", guide_ios)
        .replace("<!-- {{GUIDE_ANDROID}} -->", guide_android)
        .replace("<!-- {{GUIDE_DESKTOP}} -->", guide_desktop)
        .replace("<!-- {{GUIDE_FAQ}} -->", guide_faq)
    )

    rendered = (
        base.replace("/* {{SHARED_TOKENS_CSS}} */", get_shared_design_tokens_css())
        .replace("/* {{LANDING_CSS}} */", css)
        .replace("<!-- {{CONNECT_VIEW}} -->", connect_view)
        .replace("<!-- {{GUIDES_VIEW}} -->", guides_view)
        .replace("// {{LANDING_JS}}", js)
    )

    if "{{IMG_" in rendered:
        raise ValueError("Unreplaced image placeholders found in assembled landing HTML")
    if "<!-- {{GUIDE_" in rendered:
        raise ValueError("Unreplaced guide slot placeholders found in assembled landing HTML")

    return rendered


def _render_status_template(
    *,
    page_title: str,
    head_extra: str = "",
    extra_script: str = "",
    status_badge: str | None = None,
    status_title: str | None = None,
    status_description: str | None = None,
    extra_hint: str | None = None,
) -> str:
    rendered = (
        (_TEMPLATES_DIR / "vless_landing_status.html")
        .read_text(encoding="utf-8")
        .replace("/* {{SHARED_TOKENS_CSS}} */", get_shared_design_tokens_css())
        .replace("{page_title}", page_title)
        .replace("{head_extra}", head_extra)
        .replace("{extra_script}", extra_script)
    )
    if status_badge is not None:
        rendered = rendered.replace("{status_badge}", status_badge)
    if status_title is not None:
        rendered = rendered.replace("{status_title}", status_title)
    if status_description is not None:
        rendered = rendered.replace("{status_description}", status_description)
    if extra_hint is not None:
        rendered = rendered.replace("{extra_hint}", extra_hint)
    return rendered


@functools.lru_cache(maxsize=1)
def get_vless_landing_inactive_html() -> str:
    return _render_status_template(page_title="Подключение к сервису")


def _sanitize_telegram_proxy_url(raw_url: str | None) -> str:
    """Normalize tg://proxy or https://t.me proxy URL for safe HTML anchor rendering."""
    raw = str(raw_url or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("tg://proxy?"):
        raw = "https://t.me/proxy?" + raw[len("tg://proxy?"):]
    elif raw.lower().startswith("tg://resolve?domain="):
        domain_part = raw.split("domain=", 1)[1].split("&", 1)[0].strip().lstrip("@")
        raw = f"https://t.me/{domain_part}" if domain_part else ""
    return _sanitize_header_url(raw)


_ip_rate_limiter = HttpRateLimiter(rate_per_minute=60.0, burst=15, max_entries=2000)
_token_rate_limiter = HttpRateLimiter(rate_per_minute=30.0, burst=10, max_entries=2000)
_report_ip_limiter = HttpRateLimiter(rate_per_minute=5.0, burst=3, max_entries=2000)
_report_token_limiter = HttpRateLimiter(rate_per_minute=3.0, burst=2, max_entries=2000)
_asset_rate_limiter = HttpRateLimiter(rate_per_minute=600.0, burst=150, max_entries=2000)

HWID_PATTERN = re.compile(r"^[a-zA-Z0-9_\-:]{3,128}$")


def _get_vless_update_interval() -> str:
    val = os.getenv("VLESS_PROFILE_UPDATE_INTERVAL", "6").strip()
    return val if val.isdigit() and int(val) > 0 else "6"


_cached_bot_username: str | None = None


def _sanitize_header_url(url: str | None, fallback: str = "") -> str:
    """Sanitize URL for safe usage in HTTP headers without forbidden control chars, whitespace, or non-ASCII."""
    for candidate in (url, fallback):
        if candidate and isinstance(candidate, str):
            clean = candidate.strip()
            if (
                clean
                and clean.startswith(("http://", "https://"))
                and clean.isascii()
                and all(32 < ord(c) < 127 for c in clean)
            ):
                return clean
    return ""


def _sanitize_ascii_header(val: str | None, fallback: str = "", *, max_len: int = 256) -> str:
    """Sanitize plain header value to safe printable ASCII without CR/LF."""
    for candidate in (val, fallback):
        if candidate and isinstance(candidate, str):
            clean = candidate.strip().replace("\r", " ").replace("\n", " ")[:max_len]
            if clean and clean.isascii() and all(32 <= ord(c) < 127 for c in clean):
                return clean
    return ""


def _as_bool_setting(val: object, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


async def _load_subscription_ui_settings(session) -> dict[str, object]:
    """Load global INCY & Happ visual customization settings from SystemSetting."""
    default_interval = _get_vless_update_interval()
    interval_raw = await get_system_setting(session, "vless_profile_update_interval", default_interval)
    interval_val = str(interval_raw).strip() if interval_raw is not None else default_interval
    if not (interval_val.isdigit() and 1 <= int(interval_val) <= 24):
        interval_val = default_interval if (default_interval.isdigit() and 1 <= int(default_interval) <= 24) else "6"

    announce_mode_raw = str(
        await get_system_setting(session, "vless_announce_mode", DEFAULT_ANNOUNCE_MODE) or ""
    ).strip().lower()
    announce_mode = (
        announce_mode_raw if announce_mode_raw in VALID_ANNOUNCE_MODES else DEFAULT_ANNOUNCE_MODE
    )
    auto_cards = await load_auto_cards_config(session)
    bi_presets = await load_bi_presets_config(session)
    stubs_map = await load_stub_texts_map(session)
    hidden_cdns = await load_hidden_cdns(session)
    wi_test_card_raw = str(
        await get_system_setting(session, "wi_test_card_config", "") or ""
    ).strip()

    return {
        "profile_update_interval": interval_val,
        "announce_mode": announce_mode,
        "support_url": str(await get_system_setting(session, "vless_support_url", "") or "").strip(),
        "web_page_url": str(await get_system_setting(session, "vless_web_page_url", "") or "").strip(),
        "auto_cards": auto_cards,
        "bi_presets": bi_presets,
        "stubs": stubs_map,
        "hidden_cdns": hidden_cdns,
        "wi_test_card_config": wi_test_card_raw,
    }


def _is_valid_test_card_address(value: str) -> bool:
    """Validate an IPv4 address or strict FQDN for wi_test_card_config.address."""
    return is_valid_bi_preset_address(value)


def _build_wi_test_card_entry(
    route_entries: list[tuple[str | None, Any]],
    raw_config: str,
    *,
    client_type: str = "incy",
) -> tuple[str, str] | None:
    """Clone an existing BI XHTTP link with overridden extra/fp/mode/title from system_settings.

    Controlled dynamically via ``wi_test_card_config`` JSON without code deploys or restarts:
    ``{"enabled": true, "source_key": "exit:34:cdn_yandex", "title": "...", "extra_overrides": {...}}``.
    Returns ``None`` on missing/disabled/invalid config so live subscription feeds stay safe.
    """
    if not raw_config:
        return None
    try:
        cfg = json.loads(raw_config)
    except Exception as exc:
        logger.warning("Invalid wi_test_card_config JSON ignored: %s", exc)
        return None
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return None

    source_key = str(cfg.get("source_key") or "").strip()
    source_item: tuple[str, str] | None = None
    for rk, lk in route_entries:
        if not (isinstance(rk, str) and isinstance(lk, str)):
            continue
        if source_key:
            if rk == source_key:
                source_item = (rk, lk)
                break
        elif rk.endswith(":cdn_yandex"):
            source_item = (rk, lk)
            break
    if source_item is None:
        return None

    try:
        matched_key, src_link = source_item
        base, _sep, _frag = src_link.partition("#")
        head, sep_q, qs = base.partition("?")
        if not sep_q:
            return None
        address_override = str(cfg.get("address") or "").strip()
        old_host = ""
        address_applied = False
        if _is_valid_test_card_address(address_override):
            scheme_user, sep_at, host_port = head.partition("@")
            if sep_at:
                old_host, sep_col, port_part = host_port.rpartition(":")
                if sep_col and port_part.isdigit():
                    head = f"{scheme_user}@{address_override}:{port_part}"
                    address_applied = True
        params = [part for part in qs.split("&") if part]

        raw_extra_overrides = cfg.get("extra_overrides")
        extra_overrides = (
            dict(raw_extra_overrides) if isinstance(raw_extra_overrides, dict) else {}
        )
        raw_fp_override = str(cfg.get("fp") or "").strip().lower()
        fp_override = (
            constants.resolve_client_fingerprint(
                raw_fp_override,
                client_type=client_type,
            )
            if raw_fp_override in constants.VALID_VLESS_TLS_FINGERPRINTS
            else ""
        )
        raw_mode_override = str(cfg.get("mode") or "").strip().lower()
        if not raw_mode_override and "mode" in extra_overrides:
            raw_mode_override = str(extra_overrides.get("mode") or "").strip().lower()
        mode_override = (
            raw_mode_override if re.fullmatch(r"[a-z-]+", raw_mode_override) else ""
        )
        if mode_override:
            extra_overrides["mode"] = mode_override

        new_parts: list[str] = []
        found_extra = False
        found_fp = False
        found_mode = False
        found_host = False
        sni_val = ""
        for part in params:
            raw_k, sep_eq, raw_v = part.partition("=")
            k = urllib.parse.unquote(raw_k)
            if k == "sni" and sep_eq:
                sni_val = urllib.parse.unquote(raw_v).strip()
            elif k == "host":
                found_host = True
            if k == "extra" and extra_overrides:
                found_extra = True
                decoded_v = urllib.parse.unquote(raw_v) if sep_eq else ""
                extra_obj = json.loads(decoded_v) if decoded_v else {}
                if not isinstance(extra_obj, dict):
                    extra_obj = {}
                for ek, ev in extra_overrides.items():
                    if ek == "xmux" and isinstance(ev, dict) and isinstance(extra_obj.get("xmux"), dict):
                        extra_obj["xmux"] = {**extra_obj["xmux"], **ev}
                    else:
                        extra_obj[ek] = ev
                encoded_extra = urllib.parse.quote(json.dumps(extra_obj, separators=(",", ":")))
                new_parts.append(f"extra={encoded_extra}")
            elif k == "fp" and fp_override:
                found_fp = True
                new_parts.append(f"fp={urllib.parse.quote(fp_override, safe='')}")
            elif k == "mode" and mode_override:
                found_mode = True
                new_parts.append(f"mode={urllib.parse.quote(mode_override, safe='')}")
            else:
                new_parts.append(part)
        if address_applied and not found_host:
            host_for_cdn = sni_val or old_host.strip()
            if host_for_cdn:
                new_parts.append(f"host={urllib.parse.quote(host_for_cdn, safe='')}")
        if not found_extra and extra_overrides:
            encoded_extra = urllib.parse.quote(json.dumps(extra_overrides, separators=(",", ":")))
            new_parts.append(f"extra={encoded_extra}")
        if not found_fp and fp_override:
            new_parts.append(f"fp={urllib.parse.quote(fp_override, safe='')}")
        if not found_mode and mode_override:
            new_parts.append(f"mode={urllib.parse.quote(mode_override, safe='')}")

        raw_title = str(cfg.get("title") or "")
        for ch in ("?", "&", "\r", "\n"):
            raw_title = raw_title.replace(ch, " ")
        title = raw_title.strip() or (
            "🇸🇪 Швеция БС-Yandex (Тест)"
            if matched_key == "exit:34:cdn_yandex"
            else "🌐 БС-Yandex (Тест)"
        )
        badge = str(cfg.get("badge") or "").strip() or None
        new_qs = "&".join(new_parts)
        new_frag = WhiteInternetService._format_vless_tag(title, badge)
        return (f"{matched_key}:test", f"{head}?{new_qs}#{new_frag}")
    except Exception as exc:
        logger.warning("Failed to build wi_test_card_config entry: %s", exc)
        return None


def _resolve_stub_entry(
    stubs_map: dict[str, dict[str, object]],
    key: str,
    *,
    bot_username: str = "",
    active: int | str | None = None,
    limit: int | str | None = None,
) -> tuple[str, str, str]:
    item = stubs_map.get(key) or {}
    t_title = render_stub_template(
        str(item.get("title") or ""), bot_username=bot_username, active=active, limit=limit
    )
    t_desc = render_stub_template(
        str(item.get("desc") or ""), bot_username=bot_username, active=active, limit=limit
    )
    t_ann = render_stub_template(
        str(item.get("announce") or ""), bot_username=bot_username, active=active, limit=limit
    )
    return t_title, t_desc, t_ann


def _is_browser_request(request: web.Request) -> bool:
    """Check if incoming request is from a browser navigating to the page."""
    raw_hwid = (
        request.headers.get("X-Hwid")
        or request.headers.get("X-Device-Hwid")
        or request.headers.get("X-Device-Id")
        or ""
    ).strip().strip("{}")
    if raw_hwid:
        return False

    ua = request.headers.get("User-Agent", "").lower()
    api_tokens = (
        "curl/",
        "wget/",
        "python-requests",
        "urllib",
        "httpx",
        "xray/",
        "v2ray",
        "sing-box",
        "clash",
        "incy",
        "happ",
    )
    if any(a in ua for a in api_tokens):
        return False

    accept = request.headers.get("Accept", "").lower()
    if "text/html" in accept:
        return True

    browser_tokens = ("mozilla/", "chrome/", "safari/", "applewebkit/", "mobile/", "android", "iphone")
    return any(b in ua for b in browser_tokens)


async def _resolve_bot_username(request: web.Request) -> str:
    """Resolve current Telegram bot username dynamically without manual env setup."""
    global _cached_bot_username
    cached = request.app.get("bot_username") if hasattr(request, "app") else None
    if cached and isinstance(cached, str):
        return cached
    if _cached_bot_username:
        return _cached_bot_username

    from utils.telegram import resolve_bot_username

    bot = request.app.get("bot") if hasattr(request, "app") else None
    username = await resolve_bot_username(bot)
    if username:
        _cached_bot_username = username
        return username

    return constants.DEFAULT_FALLBACK_BOT_USERNAME


def _resolve_support_url(first_extra: dict | None, default_bot_url: str) -> str:
    extra = first_extra if isinstance(first_extra, dict) else {}
    raw = extra.get("support_url")
    if raw:
        cleaned = _sanitize_header_url(raw)
        if cleaned:
            return cleaned
    try:
        from utils.links import get_support_url

        supp_url = get_support_url()
        if supp_url:
            cleaned = _sanitize_header_url(supp_url, fallback=default_bot_url)
            if cleaned:
                return cleaned
    except Exception:
        pass
    return _sanitize_header_url(default_bot_url)


def _resolve_channel_url(first_extra: dict | None, default_bot_url: str) -> str:
    extra = first_extra if isinstance(first_extra, dict) else {}
    raw = extra.get("channel_url")
    if raw:
        cleaned = _sanitize_header_url(raw)
        if cleaned:
            return cleaned
    return _sanitize_header_url(default_bot_url)


def _clean_standard_tariff_label() -> str:
    """Return canonical display tariff label sanitized for headers and UI display."""
    return re.sub(r"^[^\w\u0400-\u04ffa-zA-Z0-9]+", "", str(texts.TARIFF_DISPLAY_STANDARD)).strip()[:40]


def _render_vless_landing_html(
    bot_username: str = "",
    is_active: bool = True,
    status_badge: str | None = None,
    status_title: str | None = None,
    status_description: str | None = None,
    page_title: str | None = None,
    tier: str = "basic",
    tariff_badge: str | None = None,
    device_limit: int | None = None,
    mtproto_proxy_url: str = "",
    backup_sub_url: str | None = None,
    status_pill_text: str = "Активный доступ",
    status_pill_cls: str = "status-pill",
    status_notice_text: str = "",
) -> str:
    """Render universal landing page for INCY 1-click import and installation guidance."""
    clean_bot = html.escape(bot_username.strip().lstrip("@")) if bot_username else constants.DEFAULT_FALLBACK_BOT_USERNAME
    bot_link = f"https://t.me/{clean_bot}"

    if not is_active:
        badge = status_badge or texts.LANDING_INACTIVE_BADGE_PAUSED
        title = status_title or texts.LANDING_INACTIVE_TITLE_DEFAULT
        desc = status_description or texts.LANDING_INACTIVE_DESC_DEFAULT
        safe_proxy = _sanitize_telegram_proxy_url(mtproto_proxy_url)
        if safe_proxy:
            extra_hint_html = (
                f'<a href="{html.escape(safe_proxy, quote=True)}" class="btn btn-secondary" rel="noopener noreferrer">Доступ к Telegram</a>'
                '<p class="hint-note">Если Telegram не открывается, нажмите «Доступ к Telegram» или напишите нам через форму поддержки ниже</p>'
            )
        else:
            extra_hint_html = '<p class="hint-note">Если Telegram не открывается, напишите нам через форму поддержки ниже</p>'
        repls = {
            "{clean_bot}": clean_bot,
            "{bot_link}": bot_link,
            "{status_badge}": html.escape(badge),
            "{status_title}": html.escape(title),
            "{status_description}": html.escape(desc),
            "{extra_hint}": extra_hint_html,
        }
        return re.sub(
            r"\{(?:clean_bot|bot_link|status_badge|status_title|status_description|extra_hint)\}",
            lambda m: repls[m.group(0)],
            get_vless_landing_inactive_html(),
        )
    badge_html = f'<div class="tier-badge">{html.escape(tariff_badge)}</div>' if tariff_badge else ""
    effective_title = page_title or texts.LANDING_VLESS_PAGE_TITLE
    notice_html = (
        f'<div class="status-notice-banner">{html.escape(status_notice_text)}</div>'
        if status_notice_text
        else ""
    )
    safe_backup = _sanitize_header_url(backup_sub_url)
    if safe_backup:
        esc_backup = html.escape(safe_backup, quote=True)
        backup_html = (
            '<div class="sub-bar">'
            '<div class="sub-bar-meta">'
            '<span class="sub-bar-label">Резервная (прямая)</span>'
            f'<code class="sub-bar-text">{html.escape(safe_backup)}</code>'
            "</div>"
            f'<button type="button" class="sub-copy-btn" data-copy-url="{esc_backup}" data-copy-toast="Резервная ссылка скопирована" onclick="copyLink(this)">'
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
            '<rect x="9" y="9" width="13" height="13" rx="2" ry="2"/>'
            '<path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>'
            "</svg>"
            '<span class="copy-btn-label">Скопировать</span>'
            "</button>"
            "</div>"
            '<p class="sub-links-hint">Если основная не грузится, используйте резервную</p>'
        )
    else:
        backup_html = ""
    eff_device_limit = max(1, int(device_limit or 1))
    repls_active = {
        "{page_title}": html.escape(effective_title),
        "{tier}": html.escape(tier),
        "{tariff_badge_html}": badge_html,
        "{device_limit}": str(eff_device_limit),
        "{status_pill_cls}": html.escape(status_pill_cls),
        "{status_pill_text}": html.escape(status_pill_text),
        "{status_notice_html}": notice_html,
        "{backup_sub_block}": backup_html,
    }
    rendered = re.sub(
        r"\{(?:page_title|tier|tariff_badge_html|device_limit|status_pill_cls|status_pill_text|status_notice_html|backup_sub_block)\}",
        lambda m: repls_active[m.group(0)],
        get_vless_landing_active_html(),
    )
    if eff_device_limit == 1:
        rendered = rendered.replace("до 1 устройств", "до 1 устройства")
    return rendered




def _format_gb_compact(num_bytes: int) -> str:
    gb = max(0, num_bytes) / (1024**3)
    return f"{int(round(gb))}" if abs(gb - round(gb)) < 0.05 else f"{gb:.1f}"


def _format_days_left(end_dt, cur_now) -> int | None:
    if not end_dt or not hasattr(end_dt, "timestamp"):
        return None
    diff_sec = end_dt.timestamp() - cur_now.timestamp()
    return max(0, int(diff_sec // 86400))


def _format_announce_summary(
    *,
    std_active: bool,
    std_end,
    wi_active: bool,
    wi_end,
    wi_available_bytes: int,
    wi_total_bytes: int = 0,
    show_devices: bool = False,
    std_devices_active: int = 0,
    std_devices_limit: int = 0,
    wi_devices_active: int = 0,
    wi_devices_limit: int = 0,
    now_dt=None,
) -> str:
    """Build 2-line stop-word-free Announce summary with days left, used/total GB, and per-tier devices."""
    cur_now = now_dt or now_utc()
    lines: list[str] = []
    if std_active:
        dev_part = f" • устр. {std_devices_active}/{std_devices_limit}" if show_devices and std_devices_limit > 0 else ""
        if std_end and is_permanent_subscription(std_end):
            lines.append(f"Стандарт: без срока • ∞{dev_part}")
        else:
            std_days = _format_days_left(std_end, cur_now)
            if std_days is not None:
                lines.append(f"Стандарт: {std_days} дн. • ∞{dev_part}")
            else:
                lines.append(f"Стандарт: активен • ∞{dev_part}")

    if wi_active:
        total_b = max(0, wi_total_bytes)
        used_b = max(0, total_b - max(0, wi_available_bytes)) if total_b > 0 else 0
        gb_part = f"{_format_gb_compact(used_b)}/{_format_gb_compact(total_b)} ГБ" if total_b > 0 else f"остаток {_format_gb_compact(wi_available_bytes)} ГБ"
        dev_part = f" • устр. {wi_devices_active}/{wi_devices_limit}" if show_devices and wi_devices_limit > 0 else ""
        wi_days = _format_days_left(wi_end, cur_now)
        if wi_days is not None:
            lines.append(f"Белый интернет: {wi_days} дн. • {gb_part}{dev_part}")
        else:
            lines.append(f"Белый интернет: {gb_part}{dev_part}")

    return "\n".join(lines)[:200]


def _make_inline_stub(text: str, description: str = "") -> str:
    """Build a non-routable stub VLESS URI with optional base64 serverDescription after #."""
    query = "encryption=none&security=none&type=tcp"
    fragment = urllib.parse.quote(text)
    clean_desc = description.strip()[:30]
    if clean_desc:
        desc_b64 = base64.b64encode(clean_desc.encode("utf-8")).decode("ascii")
        fragment = f"{fragment}?serverDescription={desc_b64}"
    return f"vless://00000000-0000-0000-0000-000000000000@127.0.0.1:443?{query}#{fragment}"


def _build_unified_notice_response(
    *,
    title_text: str,
    notice_text: str,
    common_headers: dict[str, str],
    bot_username: str,
    support_url: str,
    channel_url: str,
    announce_url: str,
    upload_bytes: int,
    download_bytes: int,
    expire_ts: int,
    ui_settings: dict[str, object] | None = None,
    extra_headers: dict[str, str] | None = None,
    desc_text: str | None = None,
) -> web.Response:
    if desc_text is not None:
        action_hint = desc_text
    else:
        action_hint = f"Откройте @{bot_username}" if bot_username else "Откройте бота"
    notice_link = _make_inline_stub(title_text, description=action_hint)
    b64_payload = base64.b64encode(notice_link.encode("utf-8")).decode("utf-8")
    b64_title = base64.b64encode(title_text.encode("utf-8")).decode("utf-8")
    b64_announce = base64.b64encode(notice_text.strip()[:200].encode("utf-8")).decode("ascii")

    cfg = ui_settings or {}
    interval_val = str(cfg.get("profile_update_interval") or _get_vless_update_interval())

    headers = {
        **common_headers,
        "Content-Type": "text/plain; charset=utf-8",
        "Profile-Update-Interval": interval_val,
        "Subscription-Userinfo": f"upload={upload_bytes}; download={download_bytes}; total=0; expire={expire_ts}",
        "Profile-Title": f"base64:{b64_title}",
        "Announce": f"base64:{b64_announce}",
        "Hide-Url": "1",
        "No-Limit-Enabled": "1",
    }

    sanitized_support = _sanitize_header_url(support_url)
    sanitized_channel = _sanitize_header_url(channel_url)
    sanitized_announce = _sanitize_header_url(announce_url, fallback=sanitized_channel)
    if sanitized_support:
        headers["Support-Url"] = sanitized_support
    if sanitized_channel:
        headers["Profile-Web-Page-Url"] = sanitized_channel
        headers["Channel-Url"] = sanitized_channel
    if sanitized_announce:
        headers["Announce-Url"] = sanitized_announce
    if extra_headers:
        headers.update(extra_headers)
    return web.Response(status=200, text=b64_payload, headers=headers)


def _compute_wi_traffic_stats(wi_sub) -> tuple[int, int]:
    """Return (total_quota_bytes, available_bytes) for a WhiteInternetSubscription."""
    traffic_limit = getattr(wi_sub, "traffic_limit_bytes", None)
    base_bytes = getattr(wi_sub, "base_traffic_bytes", None)
    extra_bytes = getattr(wi_sub, "extra_traffic_bytes", None)
    if isinstance(traffic_limit, (int, float)):
        total_quota = int(traffic_limit)
    elif isinstance(base_bytes, (int, float)) or isinstance(extra_bytes, (int, float)):
        total_quota = (int(base_bytes) if isinstance(base_bytes, (int, float)) else 0) + (
            int(extra_bytes) if isinstance(extra_bytes, (int, float)) else 0
        )
    else:
        total_quota = constants.WHITE_INTERNET_BASE_TRAFFIC_BYTES

    raw_used = getattr(wi_sub, "traffic_used_bytes", None)
    raw_over = getattr(wi_sub, "traffic_overage_bytes", None)
    used_val = max(
        0,
        (int(raw_used) if isinstance(raw_used, (int, float)) else 0)
        - (int(raw_over) if isinstance(raw_over, (int, float)) else 0),
    )
    return total_quota, max(0, total_quota - used_val)


async def serve_unified_subscription_feed(
    request: web.Request,
    *,
    token_source: str = "vless",
) -> web.Response:
    """Serve unified Base64 subscription feed (Standard + White Internet) with HWID accounting."""
    client_ip = get_trusted_client_ip(request, allow_yandex_header=True)
    allowed_ip, retry_after_ip = _ip_rate_limiter.check(client_ip)
    if not allowed_ip:
        return web.Response(
            status=429,
            text=texts.VLESS_WEB_TOO_MANY_REQUESTS,
            headers={
                "Retry-After": str(retry_after_ip),
                "Cache-Control": "no-store",
                "CDN-Cache-Control": "no-store",
            },
        )

    token = request.match_info.get("token", "").strip()
    if not token or len(token) < 16:
        return web.Response(
            status=404,
            text="Not Found",
            headers={"Cache-Control": "no-store", "CDN-Cache-Control": "no-store"},
        )

    allowed_tok, retry_after_tok = _token_rate_limiter.check(token)
    if not allowed_tok:
        return web.Response(
            status=429,
            text=texts.VLESS_WEB_TOO_MANY_REQUESTS,
            headers={
                "Retry-After": str(retry_after_tok),
                "Cache-Control": "no-store",
                "CDN-Cache-Control": "no-store",
            },
        )

    common_headers = {
        "Cache-Control": "no-store, private, no-cache, must-revalidate",
        "CDN-Cache-Control": "no-store",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }

    raw_hwid = (
        request.headers.get("X-Hwid")
        or request.headers.get("X-Device-Hwid")
        or request.headers.get("X-Device-Id")
        or ""
    ).strip().strip("{}")
    if raw_hwid and not HWID_PATTERN.match(raw_hwid):
        headers = dict(common_headers)
        headers["x-hwid-required"] = "true"
        return web.Response(status=400, text="Invalid HWID format", headers=headers)

    now = now_utc()
    user_agent = request.headers.get("User-Agent", "")
    client_name = parse_client_from_user_agent(user_agent)
    is_happ = bool((client_name and "happ" in client_name.lower()) or ("happ" in user_agent.lower()))

    async with session_scope() as session:
        vless_sub = None
        wi_sub = None
        if token_source == "white_internet":
            wi_sub = await white_internet_repo.get_subscription_by_token(session, token)
            if wi_sub is None:
                vless_sub = await vless_subscription_repo.get_subscription_by_token(session, token)
        else:
            vless_sub = await vless_subscription_repo.get_subscription_by_token(session, token)
            if vless_sub is None:
                wi_sub = await white_internet_repo.get_subscription_by_token(session, token)

        matched_sub = vless_sub or wi_sub
        if matched_sub is None:
            return web.Response(status=404, text="Not Found", headers=common_headers)

        user = await users_repo.get_user_by_id(session, matched_sub.user_id)
        if user is None or getattr(user, "is_deleted", False) is True:
            return web.Response(status=404, text="Not Found", headers=common_headers)

        if vless_sub is None:
            vless_sub = await vless_subscription_repo.get_subscription_by_user_id(session, user.id)
        if wi_sub is None:
            wi_sub = await white_internet_repo.get_subscription_by_user_id(session, user.id)

        is_financial_hold = bool(getattr(user, "financial_hold", False))
        is_std_access = SubscriptionService.check_vpn_access(user, vless_sub=vless_sub)
        if vless_sub and vless_sub.is_active and (is_financial_hold or not is_std_access):
            locked_vless = await vless_subscription_repo.lock_subscription_with_user(
                session, vless_sub.id
            )
            if locked_vless is not None:
                vless_sub = locked_vless
            if vless_sub.is_active:
                vless_sub.is_active = False
                vless_sub.version = (getattr(vless_sub, "version", 1) or 1) + 1
                session.add(vless_sub)
                VlessSubscriptionService.ensure_synced_background(user.id, session=session)

        std_active = bool(vless_sub and vless_sub.is_active and not is_financial_hold and is_std_access)
        std_end = getattr(vless_sub, "expires_at", None) if (std_active and vless_sub) else None

        wi_total_quota = 0
        wi_available_bytes = 0
        wi_is_expired = False
        wi_is_exhausted = False
        wi_is_disabled = False
        if wi_sub is not None:
            wi_total_quota, wi_available_bytes = _compute_wi_traffic_stats(wi_sub)
            wi_is_disabled = wi_sub.status == WhiteInternetStatus.DISABLED
            wi_is_expired = bool(
                wi_sub.status == WhiteInternetStatus.EXPIRED
                or (wi_sub.expires_at and wi_sub.expires_at <= now)
            )
            wi_is_exhausted = bool(
                wi_sub.status == WhiteInternetStatus.EXHAUSTED or wi_available_bytes <= 0
            )

        wi_active = bool(
            wi_sub is not None
            and not is_financial_hold
            and wi_sub.status == WhiteInternetStatus.ACTIVE
            and not wi_is_expired
            and not wi_is_exhausted
        )
        wi_end = getattr(wi_sub, "expires_at", None) if wi_active else None

        ui_settings = await _load_subscription_ui_settings(session)
        stubs_map: dict[str, dict[str, object]] = ui_settings.get("stubs") or {}  # type: ignore[assignment]
        hidden_cdns: list[str] = ui_settings.get("hidden_cdns") or []  # type: ignore[assignment]
        all_bi_cdns_hidden = set(VALID_BI_CDNS).issubset(hidden_cdns)
        wi_feed_visible = bool(wi_active and not all_bi_cdns_hidden)

        std_up = max(0, int(getattr(vless_sub, "traffic_up", 0) or 0)) if vless_sub else 0
        std_down = max(0, int(getattr(vless_sub, "traffic_down", 0) or 0)) if vless_sub else 0
        wi_up = max(0, int(getattr(wi_sub, "traffic_uplink_bytes", 0) or 0)) if wi_sub else 0
        wi_down = max(0, int(getattr(wi_sub, "traffic_downlink_bytes", 0) or 0)) if wi_sub else 0
        if wi_feed_visible and not std_active:
            upload_bytes = 0
            download_bytes = max(
                0,
                int(getattr(wi_sub, "traffic_used_bytes", 0) or 0)
                - int(getattr(wi_sub, "traffic_overage_bytes", 0) or 0),
            )
        elif std_active and not wi_feed_visible:
            upload_bytes = std_up
            download_bytes = std_down
        else:
            upload_bytes = std_up + wi_up
            download_bytes = std_down + wi_down

        std_ts = int(std_end.timestamp()) if std_end and hasattr(std_end, "timestamp") else 0
        wi_ts = int(wi_end.timestamp()) if (wi_feed_visible and wi_end and hasattr(wi_end, "timestamp")) else 0
        active_ts = [ts for ts in (std_ts, wi_ts) if ts > 0]
        expire_ts = min(active_ts) if active_ts else 0

        bot_username = await _resolve_bot_username(request)
        default_bot_url = f"https://t.me/{bot_username}"
        support_url = _sanitize_header_url(
            str(ui_settings.get("support_url") or ""),
            fallback=_resolve_support_url({}, default_bot_url),
        )
        channel_url = _sanitize_header_url(
            str(ui_settings.get("web_page_url") or ""),
            fallback=_resolve_channel_url({}, default_bot_url),
        )

        # 1. Neither option is active -> return expired/inactive stub
        if not std_active and not wi_active:
            if not raw_hwid and _is_browser_request(request):
                raw_mtproto = await get_system_setting(session, "mtproto_proxy_url", "")
                std_expired = bool(
                    vless_sub is not None
                    and getattr(vless_sub, "expires_at", None) is not None
                    and vless_sub.expires_at <= now
                )
                if is_financial_hold:
                    badge = texts.LANDING_INACTIVE_BADGE_PAUSED
                    title = texts.LANDING_INACTIVE_TITLE_DEFAULT
                    desc = texts.LANDING_INACTIVE_DESC_DEFAULT
                elif wi_sub is not None and wi_is_exhausted and not wi_is_expired:
                    badge = texts.LANDING_INACTIVE_BADGE_EXHAUSTED
                    title = texts.LANDING_INACTIVE_TITLE_EXHAUSTED
                    desc = (
                        "Срок действия «Стандарт» истёк, а трафик «Белого интернета» закончился. Для возобновления перейдите в бота."
                        if std_expired
                        else texts.LANDING_INACTIVE_DESC_EXHAUSTED
                    )
                elif wi_sub is not None and wi_is_disabled and not std_active:
                    badge = texts.LANDING_INACTIVE_BADGE_DISABLED
                    title = texts.LANDING_INACTIVE_TITLE_DISABLED
                    desc = texts.LANDING_INACTIVE_DESC_DISABLED
                else:
                    badge = texts.LANDING_INACTIVE_BADGE_EXPIRED
                    title = texts.LANDING_INACTIVE_TITLE_EXPIRED
                    desc = texts.LANDING_INACTIVE_DESC_EXPIRED

                html_body = _render_vless_landing_html(
                    bot_username=bot_username,
                    is_active=False,
                    status_badge=badge,
                    status_title=title,
                    status_description=desc,
                    mtproto_proxy_url=str(raw_mtproto or ""),
                )
                landing_headers = {
                    **common_headers,
                    "Content-Type": "text/html; charset=utf-8",
                    "Content-Security-Policy": "default-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' data:;",
                }
                return web.Response(status=200, text=html_body, headers=landing_headers)

            fallback_exp_ts = 0
            if vless_sub and getattr(vless_sub, "expires_at", None):
                fallback_exp_ts = max(fallback_exp_ts, int(vless_sub.expires_at.timestamp()))
            if wi_sub and getattr(wi_sub, "expires_at", None):
                fallback_exp_ts = max(fallback_exp_ts, int(wi_sub.expires_at.timestamp()))

            if is_financial_hold:
                stub_key = "financial_hold"
            elif wi_sub is not None and wi_is_exhausted and not wi_is_expired and not std_active:
                stub_key = "wi_exhausted"
            elif wi_sub is not None and wi_is_disabled and not std_active:
                stub_key = "wi_disabled"
            else:
                stub_key = "expired"
            stub_title, stub_desc, stub_notice = _resolve_stub_entry(
                stubs_map, stub_key, bot_username=bot_username
            )

            return _build_unified_notice_response(
                title_text=stub_title,
                notice_text=stub_notice,
                desc_text=stub_desc,
                common_headers=common_headers,
                bot_username=bot_username,
                support_url=support_url,
                channel_url=channel_url,
                announce_url=channel_url,
                upload_bytes=upload_bytes,
                download_bytes=download_bytes,
                expire_ts=fallback_exp_ts,
                ui_settings=ui_settings,
            )

        # 2. Active subscription(s), but no HWID provided -> landing page for browser or 403 for app
        wi_has_period = bool(
            wi_sub is not None
            and not is_financial_hold
            and wi_sub.status
            in (
                WhiteInternetStatus.ACTIVE,
                WhiteInternetStatus.EXHAUSTED,
            )
            and wi_sub.expires_at
            and wi_sub.expires_at > now
        )
        std_limit = await SubscriptionService.get_effective_device_limit(session, user) if std_active else 0
        wi_limit = max(1, getattr(wi_sub, "device_limit", 1) or 1) if wi_active else 0
        wi_slot_limit = max(1, getattr(wi_sub, "device_limit", 1) or 1) if wi_has_period else 0
        max_devices = max(std_limit + wi_slot_limit, 1)

        if not raw_hwid:
            if _is_browser_request(request):
                from utils.links import build_backup_sub_url

                landing_std_limit = max(1, std_limit) if std_active else max_devices
                tariff_clean = _clean_standard_tariff_label() if std_active else ""
                std_in_grace = bool(
                    std_active
                    and vless_sub is not None
                    and getattr(vless_sub, "expires_at", None) is not None
                    and not is_permanent_subscription(vless_sub.expires_at)
                    and vless_sub.expires_at <= now
                )
                wi_combo_exhausted = bool(std_active and wi_sub is not None and wi_is_exhausted and not wi_is_expired)
                if std_active:
                    if landing_std_limit > 5:
                        tier = "pro"
                    elif landing_std_limit > 2:
                        tier = "family"
                    else:
                        tier = "basic"
                    prefix = tariff_clean if tariff_clean else "Стандарт"
                    device_str = format_plural(landing_std_limit, texts.LANDING_DEVICE_FORMS_LABELS)
                    tariff_badge = f"{prefix} · {device_str}"
                    page_title = texts.LANDING_VLESS_PAGE_TITLE
                else:
                    tier = "white_internet"
                    tariff_badge = texts.LANDING_SPECIAL_ACCESS_BADGE
                    page_title = texts.LANDING_WHITE_INTERNET_PAGE_TITLE

                if std_in_grace and not wi_active:
                    pill_text = texts.LANDING_GRACE_BADGE
                    pill_cls = "status-pill status-pill-warn"
                    notice_text = "Срок подписки истёк — действует льготный период. Продлите доступ в боте."
                elif wi_combo_exhausted:
                    pill_text = "Активный доступ"
                    pill_cls = "status-pill"
                    notice_text = texts.LANDING_COMBO_EXHAUSTED_NOTE
                else:
                    pill_text = "Активный доступ"
                    pill_cls = "status-pill"
                    notice_text = ""

                backup_sub_url = build_backup_sub_url(token)
                if backup_sub_url:
                    req_host = (request.host or "").split(":", 1)[0].lower()
                    backup_host = urllib.parse.urlparse(backup_sub_url).hostname or ""
                    if req_host and backup_host.lower() == req_host:
                        backup_sub_url = None

                html_body = _render_vless_landing_html(
                    bot_username=bot_username,
                    is_active=True,
                    page_title=page_title,
                    tier=tier,
                    tariff_badge=tariff_badge,
                    device_limit=landing_std_limit,
                    backup_sub_url=backup_sub_url,
                    status_pill_text=pill_text,
                    status_pill_cls=pill_cls,
                    status_notice_text=notice_text,
                )
                landing_headers = {
                    **common_headers,
                    "Content-Type": "text/html; charset=utf-8",
                    "Content-Security-Policy": "default-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' data:;",
                }
                return web.Response(status=200, text=html_body, headers=landing_headers)

            headers = dict(common_headers)
            headers["x-hwid-required"] = "true"
            return web.Response(status=403, text="HWID required", headers=headers)

        # 3. Unified HWID registration + priority-based BI slot assignment
        device_meta = extract_device_metadata(request.headers)
        allowed_hwid, is_new_device, active_hwid_count, effective_limit, block_reason = await user_devices_repo.register_user_device(
            session, user.id, raw_hwid, max_devices, device_info=device_meta
        )
        if not allowed_hwid:
            if block_reason == "churn_limit":
                churn_cap = user_devices_repo.calculate_daily_churn_limit(effective_limit)
                limit_title, limit_desc, limit_msg = _resolve_stub_entry(
                    stubs_map,
                    "churn_limit",
                    bot_username=bot_username,
                    limit=churn_cap,
                )
            else:
                limit_title, limit_desc, limit_msg = _resolve_stub_entry(
                    stubs_map,
                    "device_limit",
                    bot_username=bot_username,
                    active=active_hwid_count,
                    limit=effective_limit,
                )
            return _build_unified_notice_response(
                title_text=limit_title,
                notice_text=limit_msg,
                desc_text=limit_desc,
                common_headers=common_headers,
                bot_username=bot_username,
                support_url=support_url,
                channel_url=channel_url,
                announce_url=channel_url,
                upload_bytes=upload_bytes,
                download_bytes=download_bytes,
                expire_ts=expire_ts,
                ui_settings=ui_settings,
                extra_headers={
                    "Device-Limit-Exceeded": "1",
                    "Device-Limit": str(effective_limit),
                    "Device-Active-Count": str(active_hwid_count),
                    "x-hwid-max-devices-reached": "true",
                    "x-hwid-limit": "true",
                    "x-hwid-active": str(active_hwid_count),
                },
            )

        devices_list = await user_devices_repo.list_user_devices(
            session,
            user.id,
            wi_device_limit=wi_limit if wi_active else 0,
            std_device_limit=std_limit if std_active else 0,
        )

        current_dev_info = next((d for d in devices_list if d.get("hwid") == raw_hwid), None)
        is_std_assigned = bool(std_active and current_dev_info and current_dev_info.get("is_std_assigned"))
        is_bi_assigned = bool(wi_active and current_dev_info and current_dev_info.get("is_bi_assigned"))
        is_bi_explicitly_disabled = bool(
            current_dev_info is not None and int(current_dev_info.get("bi_priority") or 0) < 0
        )

        client_type = "happ" if is_happ else "incy"

        # 4. Generate links for active options (with independent per-option stubs)
        stub_links: list[str] = []
        route_entries: list[tuple[str | None, str]] = []
        std_servers: list[Server] = []
        wi_hubs: list[Server] = []
        exit_nodes: list[Server] = []
        device_client_uuid = current_dev_info.get("device_uuid") if current_dev_info else None

        if (std_active and is_std_assigned and vless_sub is not None) or (wi_active and is_bi_assigned and wi_sub is not None):
            exit_nodes = await VlessSubscriptionService.get_eligible_exit_nodes(session)

        if std_active and vless_sub is not None:
            if is_std_assigned:
                std_servers = await VlessSubscriptionService.get_eligible_vless_servers(session)
                std_entries = VlessSubscriptionService.generate_vless_link_entries(
                    vless_sub,
                    std_servers,
                    exit_nodes=exit_nodes,
                    client_uuid=device_client_uuid,
                    client_type=client_type,
                )
                route_entries.extend(std_entries)

                if is_new_device:
                    locked_vless = await vless_subscription_repo.bump_subscription_version(
                        session, vless_sub.id
                    )
                    if locked_vless is not None:
                        vless_sub.version = locked_vless.version

                last_synced_version = getattr(vless_sub, "last_synced_version", None)
                current_version = getattr(vless_sub, "version", 1) or 1
                needs_sync = (
                    is_new_device
                    or vless_sub.last_synced_at is None
                    or (now - vless_sub.last_synced_at).total_seconds() > 1800
                    or (last_synced_version is not None and last_synced_version < current_version)
                )
                if needs_sync:
                    VlessSubscriptionService.ensure_synced_background(
                        user.id, session=session, cooldown=not is_new_device
                    )
            elif not (wi_active and is_bi_assigned):
                s_title, s_desc, _ = _resolve_stub_entry(
                    stubs_map, "inline_std_limit", limit=std_limit
                )
                stub_links.append(_make_inline_stub(s_title, s_desc))
        elif vless_sub and getattr(vless_sub, "expires_at", None) is not None and wi_active:
            s_title, s_desc, _ = _resolve_stub_entry(stubs_map, "inline_std_expired")
            stub_links.append(_make_inline_stub(s_title, s_desc))

        if wi_active and wi_sub is not None:
            if is_bi_assigned:
                from database.repositories import servers_repo

                wi_hubs = await servers_repo.get_wi_capable_ru_hubs(session)
                bi_presets_cfg: dict[str, Any] = ui_settings.get("bi_presets") or {}  # type: ignore[assignment]
                if wi_hubs:
                    # Keep deterministic primary hub selection among healthy hubs so shared CDN links
                    # do not flap per-node fingerprints on transient CPU/RAM load changes.
                    wi_hubs_for_links = sorted(
                        wi_hubs,
                        key=lambda srv: (
                            servers_repo.has_server_ingress_problem(srv)
                            or servers_repo.has_server_cdn_problem(srv)
                            or servers_repo.has_server_bridge_problem(srv),
                            int(srv.id or 0),
                        ),
                    )
                    seen_bi_fragments: set[str] = set()
                    seen_bi_preset_keys: set[str] = set()
                    for wi_server in wi_hubs_for_links:
                        bi_entries = VlessSubscriptionService.generate_bi_xhttp_link_entries(
                            wi_sub,
                            wi_server,
                            exit_nodes=exit_nodes,
                            client_uuid=device_client_uuid,
                            client_type=client_type,
                            hidden_cdns=hidden_cdns,
                            bi_presets_cfg=bi_presets_cfg,
                        )
                        for route_key, lk in bi_entries:
                            frag = lk.split("#", 1)[-1] if "#" in lk else lk
                            if route_key and route_key.startswith("bi:preset:"):
                                if route_key not in seen_bi_preset_keys:
                                    seen_bi_preset_keys.add(route_key)
                                    seen_bi_fragments.add(frag)
                                    route_entries.append((route_key, lk))
                                continue
                            if frag not in seen_bi_fragments:
                                seen_bi_fragments.add(frag)
                                route_entries.append((route_key, lk))

                    test_card_entry = _build_wi_test_card_entry(
                        route_entries,
                        str(ui_settings.get("wi_test_card_config") or ""),
                        client_type=client_type,
                    )
                    if test_card_entry is not None:
                        test_frag = test_card_entry[1].split("#", 1)[-1]
                        if test_frag not in seen_bi_fragments:
                            seen_bi_fragments.add(test_frag)
                            route_entries.append(test_card_entry)

                last_wi_synced_ver = getattr(wi_sub, "last_synced_version", None)
                cur_wi_ver = getattr(wi_sub, "desired_version", 1) or 1
                if is_new_device and device_client_uuid:
                    locked_wi = await white_internet_repo.get_subscription_with_lock(
                        session, wi_sub.id
                    )
                    if locked_wi is not None:
                        locked_wi.desired_version = (locked_wi.desired_version or 1) + 1
                        cur_wi_ver = locked_wi.desired_version
                        wi_sub.desired_version = cur_wi_ver
                        await session.flush()
                wi_needs_sync = (
                    is_new_device
                    or wi_sub.last_synced_at is None
                    or (now - wi_sub.last_synced_at).total_seconds() > 1800
                    or (last_wi_synced_ver is not None and last_wi_synced_ver < cur_wi_ver)
                )
                if device_client_uuid and is_bi_assigned and wi_needs_sync:
                    await WhiteInternetService.queue_inline_sync(
                        session,
                        wi_sub,
                        reason="feed_new_device" if is_new_device else "feed_resync",
                        hub_nodes=None,
                        force=True,
                    )
            elif not all_bi_cdns_hidden and not (is_bi_explicitly_disabled and std_active and is_std_assigned):
                s_title, s_desc, _ = _resolve_stub_entry(
                    stubs_map, "inline_wi_limit", limit=wi_limit
                )
                stub_links.append(_make_inline_stub(s_title, s_desc))
        elif wi_sub is not None and std_active and not all_bi_cdns_hidden:
            if wi_is_exhausted and not wi_is_expired:
                wi_stub_key = "inline_wi_exhausted"
            elif wi_is_disabled:
                wi_stub_key = "inline_wi_disabled"
            else:
                wi_stub_key = "inline_wi_expired"
            s_title, s_desc, _ = _resolve_stub_entry(stubs_map, wi_stub_key)
            stub_links.append(_make_inline_stub(s_title, s_desc))

        has_std_feed = bool(std_active and is_std_assigned and vless_sub is not None)
        has_bi_feed = bool(wi_active and is_bi_assigned and wi_sub is not None)
        if has_std_feed and has_bi_feed:
            order_profile = "combo"
        elif has_bi_feed:
            order_profile = "bi"
        else:
            order_profile = "standard"

        raw_custom_order = await get_system_setting(
            session,
            SUBSCRIPTION_ORDER_SETTING_KEYS[order_profile],
            None,
        )
        custom_order = VlessSubscriptionService.parse_subscription_server_order(raw_custom_order)
        if not custom_order and order_profile != "combo":
            raw_combo_order = await get_system_setting(
                session,
                SUBSCRIPTION_ORDER_SETTING_KEYS["combo"],
                None,
            )
            custom_order = VlessSubscriptionService.parse_subscription_server_order(raw_combo_order)

        no_servers_mode = bool((has_std_feed or has_bi_feed) and not route_entries)
        auto_cards_cfg: dict[str, dict[str, str]] = ui_settings.get("auto_cards") or {}  # type: ignore[assignment]
        auto_entries: list[tuple[str | None, dict[str, Any]]] = []
        if not no_servers_mode:
            std_cfg = auto_cards_cfg.get("standard") or {}
            std_mode = str(std_cfg.get("mode") or constants.DEFAULT_SUB_AUTO_MODE)
            if std_mode == "all" and (
                std_active and is_std_assigned and vless_sub is not None and std_servers
            ):
                std_auto = build_standard_auto_card(
                    vless_sub,
                    std_servers,
                    exit_nodes=exit_nodes,
                    client_uuid=device_client_uuid,
                    ping_url=str(std_cfg.get("ping_url") or constants.DEFAULT_AUTO_PING_URL),
                    client_type=client_type,
                    remarks=str(std_cfg.get("title") or "").strip() or None,
                    server_description=std_cfg.get("badge"),
                    custom_order=custom_order,
                )
                if std_auto is not None:
                    auto_entries.append(("auto:standard", std_auto))

            has_bi_presets = any(
                isinstance(rk, str) and rk.startswith("bi:preset:")
                for rk, _ in route_entries
            )
            bi_cfg = auto_cards_cfg.get("bi") or {}
            bi_mode = str(bi_cfg.get("mode") or constants.DEFAULT_SUB_AUTO_MODE)
            if bi_mode == "all" and not has_bi_presets and (
                wi_active and is_bi_assigned and wi_sub is not None and wi_hubs
            ):
                bi_auto = build_bi_auto_card(
                    wi_sub,
                    wi_hubs,
                    exit_nodes=exit_nodes,
                    client_uuid=device_client_uuid,
                    ping_url=str(bi_cfg.get("ping_url") or constants.DEFAULT_AUTO_PING_URL),
                    client_type=client_type,
                    remarks=str(bi_cfg.get("title") or "").strip() or None,
                    server_description=bi_cfg.get("badge"),
                    custom_order=custom_order,
                    hidden_cdns=hidden_cdns,
                )
                if bi_auto is not None:
                    auto_entries.append(("auto:bi", bi_auto))

        auto_by_key = dict(auto_entries)
        std_routes = [item for item in route_entries if item[0] and item[0].endswith(":standard")]
        bi_routes = [item for item in route_entries if not (item[0] and item[0].endswith(":standard"))]
        combined_entries: list[tuple[str | None, Any]] = [
            *( [("auto:standard", auto_by_key["auto:standard"])] if "auto:standard" in auto_by_key else [] ),
            *std_routes,
            *( [("auto:bi", auto_by_key["auto:bi"])] if "auto:bi" in auto_by_key else [] ),
            *bi_routes,
        ]
        sorted_items = VlessSubscriptionService.sort_subscription_entries(
            combined_entries,
            custom_order,
            fallback_first_keys={"auto:standard", "auto:bi"},
        )
        ordered_items: list[Any] = [*stub_links, *sorted_items]

        if no_servers_mode:
            # Active subscription with zero ONLINE nodes (e.g. bot network outage or recovery warmup):
            # return 503 so clients keep their cached working server list instead of overwriting it
            # with a 127.0.0.1 stub.
            logger.warning(
                "Unified subscription feed returning 503 (no online servers) for user_id=%s",
                user.id,
            )
            return web.Response(
                status=503,
                text="Service temporarily unavailable",
                headers={
                    **common_headers,
                    "Retry-After": "60",
                },
            )

        has_any_auto_card = any(isinstance(item, dict) for item in ordered_items)
        if has_any_auto_card:
            response_body = build_subscription_json_array(
                ordered_items=ordered_items,
                is_happ=is_happ,
            )
            feed_content_type = "application/json; charset=utf-8"
        else:
            payload = "\n".join(str(item) for item in ordered_items)
            response_body = base64.b64encode(payload.encode("utf-8")).decode("utf-8")
            feed_content_type = "text/plain; charset=utf-8"

        profile_title = await get_system_setting(
            session,
            "vless_profile_title",
            os.getenv("VLESS_PROFILE_TITLE", constants.DEFAULT_VLESS_PROFILE_TITLE)
            or constants.DEFAULT_VLESS_PROFILE_TITLE,
        )
        if not isinstance(profile_title, str) or not profile_title.strip():
            profile_title = (
                os.getenv("VLESS_PROFILE_TITLE", constants.DEFAULT_VLESS_PROFILE_TITLE)
                or constants.DEFAULT_VLESS_PROFILE_TITLE
            )

        raw_announce_url = await get_system_setting(session, "vless_announce_url", None)
        clean_announce_url = _sanitize_header_url(raw_announce_url)

        show_devices_setting = await get_system_setting(session, "vless_profile_show_devices", False)
        show_devices = _as_bool_setting(show_devices_setting, False)

        profile_title_base = str(profile_title).strip().replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
        full_title = profile_title_base[:120]

        userinfo_total = wi_total_quota if (not std_active and wi_feed_visible and wi_total_quota > 0) else 0
        b64_title = base64.b64encode(full_title.encode("utf-8")).decode("ascii")

        response_headers = {
            **common_headers,
            "Content-Type": feed_content_type,
            "Content-Disposition": 'inline; filename="Just1k.txt"; filename*=UTF-8\'\'Just1k.txt',
            "Profile-Update-Interval": str(ui_settings.get("profile_update_interval") or _get_vless_update_interval()),
            "Subscription-Userinfo": f"upload={upload_bytes}; download={download_bytes}; total={userinfo_total}; expire={expire_ts}",
            "Device-Limit": str(effective_limit),
            "Device-Active-Count": str(active_hwid_count),
            "Profile-Title": f"base64:{b64_title}",
            "Sort-Order": "none",
            "x-hwid-active": "true",
            "Hide-Url": "1",
            "No-Limit-Enabled": "1",
            "Server-Address-Resolve-Enable": "1",
            "Server-Address-Resolve-Dns-Domain": "https://common.dot.dns.yandex.net/dns-query",
            "Server-Address-Resolve-Dns-Ip": "77.88.8.8",
            "Routing": "off",
        }
        if is_happ:
            response_headers["Routing-Enable"] = "0"
            response_headers["subscriptions-sort-type"] = "without"

        sanitized_support = _sanitize_header_url(str(ui_settings.get("support_url") or ""), fallback=support_url)
        sanitized_channel = _sanitize_header_url(channel_url)
        sanitized_web_page = _sanitize_header_url(str(ui_settings.get("web_page_url") or ""), fallback=sanitized_channel)
        sanitized_announce = _sanitize_header_url(clean_announce_url, fallback=sanitized_channel)

        if sanitized_support:
            response_headers["Support-Url"] = sanitized_support
        if sanitized_web_page:
            response_headers["Profile-Web-Page-Url"] = sanitized_web_page
        if sanitized_channel:
            response_headers["Channel-Url"] = sanitized_channel

        raw_announce = await get_system_setting(session, "vless_announce", None)
        std_devices_active = sum(1 for d in devices_list if d.get("is_std_assigned")) if std_active else 0
        wi_devices_active = sum(1 for d in devices_list if d.get("is_bi_assigned")) if wi_feed_visible else 0
        auto_summary = _format_announce_summary(
            std_active=std_active,
            std_end=std_end,
            wi_active=wi_feed_visible,
            wi_end=wi_end,
            wi_available_bytes=wi_available_bytes,
            wi_total_bytes=wi_total_quota,
            show_devices=show_devices,
            std_devices_active=std_devices_active,
            std_devices_limit=std_limit,
            wi_devices_active=wi_devices_active,
            wi_devices_limit=wi_limit,
            now_dt=now,
        )
        announce_summary = compose_announce_text(
            auto_summary=auto_summary,
            custom_text=raw_announce if isinstance(raw_announce, str) else "",
            mode=str(ui_settings.get("announce_mode") or DEFAULT_ANNOUNCE_MODE),
        )
        if announce_summary:
            b64_ann = base64.b64encode(announce_summary.encode("utf-8")).decode("ascii")
            response_headers["Announce"] = f"base64:{b64_ann}"

        if sanitized_announce:
            response_headers["Announce-Url"] = sanitized_announce
        return web.Response(status=200, text=response_body, headers=response_headers)


async def vless_subscription_feed_handler(request: web.Request) -> web.Response:
    """Serve unified Base64 subscription feed for /sub/{token}, /sub/access/{token}, /sub/vless/{token}."""
    return await serve_unified_subscription_feed(request, token_source="vless")


async def vless_report_handler(request: web.Request) -> web.Response:
    """Handle emergency contact reports from standard VLESS landing pages."""
    client_ip = get_trusted_client_ip(request, allow_yandex_header=True)
    allowed_ip, retry_after_ip = _report_ip_limiter.check(client_ip)
    if not allowed_ip:
        return web.json_response(
            {"ok": False, "error": texts.LANDING_REPORT_TOO_MANY_REQUESTS},
            status=429,
            headers={"Retry-After": str(retry_after_ip), "Cache-Control": "no-store"},
        )

    token = request.match_info.get("token", "").strip()
    if not token or len(token) < 16:
        return web.json_response(
            {"ok": False, "error": texts.LANDING_REPORT_INVALID_LINK},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    allowed_tok, retry_after_tok = _report_token_limiter.check(token)
    if not allowed_tok:
        return web.json_response(
            {"ok": False, "error": texts.LANDING_REPORT_TOO_MANY_REQUESTS},
            status=429,
            headers={"Retry-After": str(retry_after_tok), "Cache-Control": "no-store"},
        )

    try:
        data = await request.json()
    except Exception:
        return web.json_response(
            {"ok": False, "error": texts.LANDING_REPORT_INVALID_REQUEST},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    if not isinstance(data, dict):
        return web.json_response(
            {"ok": False, "error": texts.LANDING_REPORT_INVALID_FORMAT},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    contact_raw = data.get("contact")
    message_raw = data.get("message")
    if not isinstance(contact_raw, str) or not isinstance(message_raw, str):
        return web.json_response(
            {"ok": False, "error": texts.LANDING_REPORT_INVALID_FORMAT},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    contact = contact_raw.strip()
    message = message_raw.strip()

    if len(contact) < 3 or len(contact) > 120:
        return web.json_response(
            {"ok": False, "error": texts.LANDING_REPORT_CONTACT_LENGTH_ERROR},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    if len(message) < 5 or len(message) > 1000:
        return web.json_response(
            {"ok": False, "error": texts.LANDING_REPORT_MESSAGE_LENGTH_ERROR},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    contact_escaped = html.escape(contact)
    message_escaped = html.escape(message)

    try:
        async with session_scope() as session:
            from database.repositories import white_internet_repo

            vless_sub = await vless_subscription_repo.get_subscription_by_token(session, token)
            wi_sub = None
            if not vless_sub:
                wi_sub = await white_internet_repo.get_subscription_by_token(session, token)
            target_sub = vless_sub or wi_sub
            if not target_sub:
                return web.json_response(
                    {"ok": False, "error": texts.LANDING_REPORT_INVALID_LINK},
                    status=404,
                    headers={"Cache-Control": "no-store"},
                )
            user = await users_repo.get_user_by_id(session, target_sub.user_id)
            if not user or getattr(user, "is_deleted", False):
                return web.json_response(
                    {"ok": False, "error": texts.LANDING_REPORT_INVALID_LINK},
                    status=404,
                    headers={"Cache-Control": "no-store"},
                )
            target_user_id = user.id

            user_tag = f"@{html.escape(user.username)}" if user.username else "—"
            user_info = f"ID: <code>{user.telegram_id}</code> ({user_tag})"
            dev_limit = await SubscriptionService.get_effective_device_limit(session, user)
            tariff_name = texts.TARIFF_DISPLAY_STANDARD
            slot_usage = await SubscriptionService.get_device_slot_usage(
                session, user, vless_sub=vless_sub, wi_sub=wi_sub
            )
            total_active = int(slot_usage["total_devices"])
            total_limit = int(slot_usage["total_limit"])
            if slot_usage["std_active"] and slot_usage["wi_has_period"]:
                devices_info = (
                    f"{total_active} / {total_limit} "
                    f"(Стандарт: {slot_usage['std_assigned_count']}/{slot_usage['std_limit']}, "
                    f"БИ: {slot_usage['bi_assigned_count']}/{slot_usage['wi_slot_limit']})"
                )
            else:
                eff_limit = total_limit if total_limit > 0 else dev_limit
                devices_info = f"{total_active} / {eff_limit if eff_limit > 0 else '—'}"
            is_access_active = SubscriptionService.check_vpn_access(user, vless_sub=vless_sub)
            if getattr(user, "financial_hold", False):
                sub_status = "HOLD"
            elif wi_sub is not None and not is_access_active:
                sub_status = str(getattr(wi_sub, "status", "EXPIRED") or "EXPIRED").upper()
            elif (vless_sub and not getattr(vless_sub, "is_active", True)) or not is_access_active:
                sub_status = "EXPIRED"
            else:
                sub_status = "ACTIVE"
    except Exception as exc:
        logger.error("Failed to query subscription info for emergency report: %s", exc)
        return web.json_response(
            {"ok": False, "error": texts.LANDING_REPORT_DELIVERY_FAILED},
            status=500,
            headers={"Cache-Control": "no-store"},
        )

    category_name = f"{texts.LANDING_VLESS_PAGE_TITLE} ({tariff_name})" if tariff_name != "—" else texts.LANDING_VLESS_PAGE_TITLE
    admin_text = texts.ADMIN_ALERT_EMERGENCY_SUPPORT.format(
        user_info=user_info,
        category=category_name,
        sub_status=html.escape(sub_status),
        devices_info=devices_info,
        client_ip=html.escape(client_ip),
        contact=contact_escaped,
        message=message_escaped,
    )

    bot = request.app.get("bot")
    delivered = False
    if bot:
        from bot.keyboards.notifications import get_admin_user_keyboard
        from config.settings import get_settings
        from utils.telegram import safe_send_message

        admin_ids = get_settings().ADMIN_IDS
        reply_markup = get_admin_user_keyboard(target_user_id)
        for aid in admin_ids:
            try:
                msg_id = await safe_send_message(
                    bot,
                    aid,
                    admin_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
                if msg_id is not None:
                    delivered = True
            except Exception as exc:
                logger.error("Failed to send emergency support alert to admin %s: %s", aid, exc)
    else:
        logger.warning("Emergency support report received, but bot instance not set on app")

    if not delivered:
        return web.json_response(
            {"ok": False, "error": texts.LANDING_REPORT_DELIVERY_FAILED},
            status=502,
            headers={"Cache-Control": "no-store"},
        )

    return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})


async def vless_guide_video_handler(request: web.Request) -> web.Response:
    """Serve the iOS region-change video guide with HTTP Range support and long cache."""
    client_ip = get_trusted_client_ip(request, allow_yandex_header=True)
    allowed, retry_after = _asset_rate_limiter.check(client_ip)
    if not allowed:
        return web.Response(
            status=429,
            text="Too Many Requests",
            headers={"Retry-After": str(retry_after)},
        )
    video_path = (_TEMPLATES_DIR / "vless_landing" / "assets" / "happ_guide.mp4").resolve()
    if not video_path.is_file():
        return web.Response(status=404, text="Not Found")
    return web.FileResponse(
        video_path,
        headers={
            "Content-Type": "video/mp4",
            "Cache-Control": "public, max-age=604800",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


def setup_vless_web_routes(app: web.Application) -> None:
    """Register HTTP subscription feed route for unified and legacy VLESS access."""
    app.router.add_get("/sub/assets/happ_guide.mp4", vless_guide_video_handler)
    app.router.add_get("/sub/access/{token}", vless_subscription_feed_handler)
    app.router.add_get("/sub/vless/{token}", vless_subscription_feed_handler)
    app.router.add_get("/sub/{token}", vless_subscription_feed_handler)
    app.router.add_post("/sub/access/{token}/report", vless_report_handler)
    app.router.add_post("/sub/vless/{token}/report", vless_report_handler)
    app.router.add_post("/sub/{token}/report", vless_report_handler)
