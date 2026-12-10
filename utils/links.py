"""Shared URL builders and normalizers for subscriptions and support links."""

from __future__ import annotations

from config.settings import get_settings


def get_subscription_domains() -> tuple[str, str]:
    """Return primary and backup subscription domains from settings."""
    settings = get_settings()
    primary = (settings.SUBSCRIPTION_DOMAIN or "").strip().rstrip("/")
    backup = (settings.SUBSCRIPTION_BACKUP_DOMAIN or "").strip().rstrip("/")
    if not primary or not backup:
        dom = (settings.DOMAIN or "").strip().rstrip("/")
        parts = dom.split(".")
        root_dom = ".".join(parts[-2:]) if len(parts) >= 2 else dom
        if not primary:
            primary = dom
        if not backup:
            backup = f"sub.{root_dom}" if root_dom else dom
    return primary, backup


def build_sub_url(token: str) -> str:
    """Build primary subscription URL for the given token."""
    primary_domain, _ = get_subscription_domains()
    if primary_domain and not primary_domain.startswith("http"):
        return f"https://{primary_domain}/sub/{token}"
    if primary_domain:
        return f"{primary_domain}/sub/{token}"
    return f"/sub/{token}"


def build_backup_sub_url(token: str) -> str | None:
    """Generate backup direct subscription URL if backup domain differs from primary CDN domain."""
    if not token:
        return None
    primary_domain, backup_domain = get_subscription_domains()
    if not backup_domain or backup_domain == primary_domain:
        return None
    if not backup_domain.startswith("http"):
        return f"https://{backup_domain}/sub/{token}"
    return f"{backup_domain}/sub/{token}"


def normalize_support_url(raw_support: str | None) -> str | None:
    """Normalize SUPPORT_USERNAME config value into an HTTPS Telegram URL."""
    raw = (raw_support or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if low.startswith(("https://", "http://")):
        return raw if raw.rstrip("/") not in ("https:", "http:") else None
    if low.startswith("t.me/"):
        path = raw[5:].lstrip("/")
        return f"https://t.me/{path}" if path else None
    if low.startswith("tg://resolve?domain="):
        domain_part = raw.split("=", 1)[1].split("&", 1)[0].strip().lstrip("@")
        return f"https://t.me/{domain_part}" if domain_part else None
    support_username = raw.lstrip("@").strip()
    return f"https://t.me/{support_username}" if support_username else None


def get_support_url() -> str | None:
    """Return normalized support URL from application settings, or None if unset."""
    try:
        return normalize_support_url(getattr(get_settings(), "SUPPORT_USERNAME", None))
    except Exception:
        return None
