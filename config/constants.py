"""Neutral, dependency-free system and protocol constants.

This module sits at Level 0 in the application layered architecture and has zero
internal dependencies, allowing safe downward imports by utils, database,
integrations, services, and bot layers without architectural cycles.
"""

import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from config.enums import (
    AccountLedgerEntryType,
    AdminAuditAction,
    OrderServiceType,
    OrderStatus,
    ServerHealthState,
    ServerLifecycleStatus,
    ServiceType,
    WebhookInboxStatus,
    WhiteInternetProvisioningStatus,
    WhiteInternetStatus,
)


# Protocol
XRAY_PROTOCOL = "xray"
VLESS_PROTOCOL = "vless"
WHITE_INTERNET_CAPABILITY = "white_internet"

# Default HTTP rate limiter settings
RATE_LIMIT_REQUESTS_PER_MINUTE = 30.0
RATE_LIMIT_BURST = 10

# Subscriptions & Lifetimes
PERMANENT_SUBSCRIPTION_DAYS = 36500
PERMANENT_END_DATE = datetime(2100, 1, 1, tzinfo=timezone.utc)
VPN_ACCESS_GRACE_HOURS = 4
MIN_TOPUP_RUB: Decimal = Decimal("20")
STANDARD_MAX_EXPIRY_DAYS = 180
STANDARD_MIN_DEVICES = 2
STANDARD_MAX_DEVICES = 10
STANDARD_PLANS: dict[int, tuple[int, int]] = {
    7: (39, 12),
    30: (99, 30),
    90: (255, 78),
}

# YooKassa Official Webhook IP Ranges
YOOKASSA_IP_RANGES = (
    "185.71.76.0/27",
    "185.71.77.0/27",
    "77.75.153.0/25",
    "77.75.154.128/25",
    "77.75.156.11/32",
    "77.75.156.35/32",
    "2a02:5180::/32",
)

# Operational & Worker timings
STALE_PAYMENT_THRESHOLD = 300
WORKER_ERROR_SLEEP_INTERVAL = 60
NOTIFICATION_INTERVAL = 1800
TRAFFIC_SYNC_INTERVAL = 60
SELF_HEALING_MAX_PER_CYCLE = 50

# Local payment-expiry window: the cleanup worker marks a payment canceled
# only after a provider GET still reports pending.
# API Client timings and concurrency
API_CONCURRENCY_LIMIT = 20
API_RETRY_COUNT = 2
API_TIMEOUT = 15

# UI & Message limits
TELEGRAM_MESSAGE_LIMIT = 4096


# White Internet Service Constants
WHITE_INTERNET_SERVICE_TYPE = "white_internet"
WHITE_INTERNET_BASE_PRICE_RUB = Decimal(os.getenv("WHITE_INTERNET_BASE_PRICE_RUB", "250.00"))
WHITE_INTERNET_BASE_DURATION_DAYS = int(os.getenv("WHITE_INTERNET_BASE_DURATION_DAYS", "30"))
WHITE_INTERNET_BASE_TRAFFIC_BYTES = int(
    os.getenv("WHITE_INTERNET_BASE_TRAFFIC_BYTES", str(53_687_091_200))
)  # 50 GiB
WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB = Decimal(
    os.getenv("WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB", "200.00")
)
WHITE_INTERNET_EXTRA_DEVICE_TRAFFIC_BYTES = int(
    os.getenv("WHITE_INTERNET_EXTRA_DEVICE_TRAFFIC_BYTES", str(53_687_091_200))
)  # 50 GiB
WHITE_INTERNET_MAX_DEVICE_LIMIT = min(
    3, max(1, int(os.getenv("WHITE_INTERNET_MAX_DEVICE_LIMIT", "3")))
)  # Enforced by PostgreSQL CheckConstraint: 1 <= device_limit <= 3
WHITE_INTERNET_HWID_TTL_HOURS = int(os.getenv("WHITE_INTERNET_HWID_TTL_HOURS", "48"))
WHITE_INTERNET_MAX_EXPIRY_DAYS = int(os.getenv("WHITE_INTERNET_MAX_EXPIRY_DAYS", "60"))
WHITE_INTERNET_DEVICE_RESET_COOLDOWN_SECONDS = int(
    os.getenv("WHITE_INTERNET_DEVICE_RESET_COOLDOWN_SECONDS", "900")
)  # 15 minutes
WHITE_INTERNET_MAX_QUOTA_BYTES = int(
    os.getenv("WHITE_INTERNET_MAX_QUOTA_BYTES", str(161_061_273_600))
)  # 150 GiB
WHITE_INTERNET_TOPUP_PACKS: dict[int, Decimal] = {
    10: Decimal(os.getenv("WHITE_INTERNET_TOPUP_10GB_PRICE_RUB", "40.00")),
    25: Decimal(os.getenv("WHITE_INTERNET_TOPUP_25GB_PRICE_RUB", "100.00")),
    50: Decimal(os.getenv("WHITE_INTERNET_TOPUP_50GB_PRICE_RUB", "200.00")),
}
DEFAULT_WHITE_INTERNET_PATH = os.getenv("WHITE_INTERNET_XHTTP_PATH", "/assets/v1")
DEFAULT_WHITE_INTERNET_PADDING_KEY = os.getenv("WHITE_INTERNET_PADDING_KEY", "dc")
WHITE_INTERNET_TLS_FINGERPRINT = os.getenv("WHITE_INTERNET_TLS_FINGERPRINT", "firefox")
DEFAULT_VLESS_TLS_FINGERPRINT = "firefox"
VALID_VLESS_TLS_FINGERPRINTS = frozenset({
    "chrome",
    "firefox",
    "safari",
    "ios",
    "android",
    "edge",
    "360",
    "qq",
    "random",
    "randomized",
    "randomizednoalpn",
    "hellochrome_120",
    "hellochrome_131",
    "hellochrome_133",
    "hellochrome_155",
    "hellofirefox_120",
    "hellofirefox_148",
    "hellosafari_26_3",
})
VALID_FRAGMENT_PACKETS = frozenset({"tlshello", "1-3", "1", "all"})
VALID_WI_ALPN_OPTIONS = frozenset({"h2,http/1.1", "h2", "http/1.1"})
DEFAULT_FRAGMENT_PACKETS = "tlshello"
DEFAULT_FRAGMENT_LENGTH = "10-30"
DEFAULT_FRAGMENT_INTERVAL = "5-15"

VALID_SUB_AUTO_MODES = frozenset({"off", "admins", "all"})
DEFAULT_SUB_AUTO_MODE = "off"
DEFAULT_AUTO_PING_URL = "https://www.gstatic.com/generate_204"
AUTO_MAX_OUTBOUNDS = 6

_INT_OR_RANGE_RE = re.compile(r"^(\d+)(?:-(\d+))?$")


def normalize_int_or_range(
    val: object,
    *,
    min_val: int,
    max_val: int,
    field_label: str = "значение",
) -> str | None:
    """Validate and normalize an integer or 'min-max' range string."""
    if val is None:
        return None
    clean = str(val).strip()
    if not clean:
        return ""
    match = _INT_OR_RANGE_RE.fullmatch(clean)
    if not match:
        raise ValueError(f"{field_label}: ожидается число или диапазон min-max")
    low = int(match.group(1))
    high = int(match.group(2)) if match.group(2) is not None else low
    if low > high:
        raise ValueError(f"{field_label}: минимум не может быть больше максимума")
    if low < min_val or high > max_val:
        raise ValueError(f"{field_label}: допустимые границы {min_val}–{max_val}")
    return f"{low}-{high}" if match.group(2) is not None else str(low)


def parse_int_or_range_for_json(val: object) -> int | str:
    """Return int for single-number strings and 'min-max' for ranges (Xray Int32Range)."""
    clean = str(val or "").strip()
    if clean.isdigit():
        return int(clean)
    return clean


def resolve_client_fingerprint(
    fp: str | None,
    *,
    client_type: str = "incy",
    default: str = DEFAULT_VLESS_TLS_FINGERPRINT,
) -> str:
    """Resolve uTLS fingerprint safely for target client core (Happ uses Xray 26.10.31)."""
    clean = str(fp or "").strip().lower()
    eff = clean if clean in VALID_VLESS_TLS_FINGERPRINTS else default
    # Happ Desktop 4.8.x embeds Xray 26.10.31 where hellochrome_155 is unsupported (fatal error).
    if str(client_type or "").strip().lower() == "happ" and eff == "hellochrome_155":
        return "hellochrome_133"
    return eff
_vless_fp_env = os.getenv("VLESS_TLS_FINGERPRINT", DEFAULT_VLESS_TLS_FINGERPRINT).strip().lower()
VLESS_TLS_FINGERPRINT = (
    _vless_fp_env if _vless_fp_env in VALID_VLESS_TLS_FINGERPRINTS else DEFAULT_VLESS_TLS_FINGERPRINT
)
DEFAULT_WHITE_INTERNET_SUB_PATH_PREFIX = "/sub/wl"
WHITE_INTERNET_SUB_PATH_PREFIX = (
    os.getenv("WHITE_INTERNET_SUB_PATH_PREFIX", DEFAULT_WHITE_INTERNET_SUB_PATH_PREFIX)
    .strip()
    .rstrip("/")
)
if not WHITE_INTERNET_SUB_PATH_PREFIX.startswith("/"):
    WHITE_INTERNET_SUB_PATH_PREFIX = f"/{WHITE_INTERNET_SUB_PATH_PREFIX}"


WHITE_INTERNET_DEFAULT_DEVICE_LIMIT: int = 1

DEFAULT_VLESS_PROFILE_TITLE = "✦ Just1k"

DEFAULT_WHITE_INTERNET_CHANNEL_URL = os.getenv("TELEGRAM_CHANNEL_URL", "").strip()
WHITE_INTERNET_CHANNEL_URL = os.getenv(
    "WHITE_INTERNET_CHANNEL_URL", DEFAULT_WHITE_INTERNET_CHANNEL_URL
).strip()

DEFAULT_WHITE_INTERNET_SUPPORT_URL = (
    f"https://t.me/{os.getenv('SUPPORT_BOT_USERNAME', '').lstrip('@')}"
    if os.getenv("SUPPORT_BOT_USERNAME")
    else ""
)
WHITE_INTERNET_SUPPORT_URL = os.getenv(
    "WHITE_INTERNET_SUPPORT_URL", DEFAULT_WHITE_INTERNET_SUPPORT_URL
).strip()

DEFAULT_FALLBACK_BOT_USERNAME = "just1k13bot"


def _validate_xhttp_padding_bytes(val: str | None) -> str:
    default_val = "100-1000"
    if not val or not isinstance(val, str):
        return default_val
    clean = val.strip()
    if re.match(r"^\d+-\d+$|^\d+$", clean):
        return clean
    return default_val


def _validate_xhttp_post_bytes(val: str | None) -> int:
    default_val = 16384  # 16 KB default: eliminates 4 Mbps upload bottleneck while staying safe for CDN
    if not val or not isinstance(val, str):
        return default_val
    try:
        parsed = int(val.strip())
        if 1024 <= parsed <= 65536:
            return parsed
    except ValueError:
        pass
    return default_val


def _validate_xhttp_min_posts_interval(val: str | None) -> int:
    default_val = 10  # 10 ms: 3x lower interval between upload packets
    if not val or not isinstance(val, str):
        return default_val
    try:
        parsed = int(val.strip())
        if 0 <= parsed <= 1000:
            return parsed
    except ValueError:
        pass
    return default_val


# Referral System Constants
REFERRAL_TIERS: tuple[tuple[int, Decimal, str], ...] = (
    (0, Decimal("0.15"), "Standard"),
    (3, Decimal("0.20"), "Silver"),
    (7, Decimal("0.25"), "Gold"),
    (15, Decimal("0.30"), "Platinum"),
)
REFERRAL_DEFAULT_RATE: Decimal = Decimal("0.15")
REFERRAL_WELCOME_DISCOUNT_PERCENT: Decimal = Decimal("0.25")
# Minimum qualifying top-up for a referral to become "active".
# Dust top-ups below this threshold neither activate the referral
# (leaderboard/tier counting) nor consume the inviter's tier step.
# 67 RUB: discounted first Base-30 tariff (99 - 25% = 75 RUB) qualifies,
# while 7-day plan (39 - 25% = 30 RUB) intentionally does NOT activate.
REFERRAL_ACTIVE_MIN_TOPUP_RUB: Decimal = Decimal("67")


CANONICAL_XHTTP_PROFILE: dict[str, Any] = {
    "mode": "packet-up",
    # Uplink without request bodies: Yandex Cloud CDN edge answers 413 to ANY
    # request carrying a body (observed 28-29.09.2026, all methods). Header
    # placement keeps uploads bodiless (data travels in data-{i} headers).
    "uplinkHTTPMethod": "GET",
    "uplinkDataPlacement": "header",
    "uplinkDataKey": "data",
    # Tuned post bytes and interval for fast upload without exceeding CDN edge header limits:
    "scMaxEachPostBytes": _validate_xhttp_post_bytes(os.getenv("WHITE_INTERNET_SC_MAX_EACH_POST_BYTES")),
    "scMaxConcurrentPosts": 1,
    "scMinPostsIntervalMs": _validate_xhttp_min_posts_interval(
        os.getenv("WHITE_INTERNET_SC_MIN_POSTS_INTERVAL_MS")
    ),
    "xPaddingPlacement": "queryInHeader",
    "xPaddingKey": DEFAULT_WHITE_INTERNET_PADDING_KEY,
    "xPaddingHeader": "X-Cache",
    "xPaddingMethod": "tokenish",
    "xPaddingObfsMode": True,
    "xPaddingBytes": _validate_xhttp_padding_bytes(os.getenv("WHITE_INTERNET_PADDING_BYTES")),
    "xmux": {
        "maxConnections": 2,
        "cMaxReuseTimes": "10-20",
        "hMaxRequestTimes": "300-500",
        "hMaxReusableSecs": "120-240",
    },
    "security": "tls",
    "alpn": ["h2", "http/1.1"],
    "fp": WHITE_INTERNET_TLS_FINGERPRINT,
}

CANONICAL_XHTTP_TURBOFLARE_PROFILE: dict[str, Any] = {
    **CANONICAL_XHTTP_PROFILE,
    "uplinkHTTPMethod": "POST",
    "uplinkDataPlacement": "body",
    "uplinkDataKey": "",
    "scMaxEachPostBytes": 65536,
    "scMaxConcurrentPosts": 2,
    "scMinPostsIntervalMs": 10,
    "xPaddingPlacement": "header",
}


__all__ = [
    "API_CONCURRENCY_LIMIT",
    "API_RETRY_COUNT",
    "API_TIMEOUT",
    "AccountLedgerEntryType",
    "AdminAuditAction",
    "AUTO_MAX_OUTBOUNDS",
    "CANONICAL_XHTTP_PROFILE",
    "CANONICAL_XHTTP_TURBOFLARE_PROFILE",
    "DEFAULT_AUTO_PING_URL",
    "DEFAULT_FALLBACK_BOT_USERNAME",
    "DEFAULT_FRAGMENT_INTERVAL",
    "DEFAULT_FRAGMENT_LENGTH",
    "DEFAULT_FRAGMENT_PACKETS",
    "DEFAULT_SUB_AUTO_MODE",
    "DEFAULT_VLESS_PROFILE_TITLE",
    "DEFAULT_WHITE_INTERNET_CHANNEL_URL",
    "DEFAULT_WHITE_INTERNET_SUPPORT_URL",
    "normalize_int_or_range",
    "parse_int_or_range_for_json",
    "resolve_client_fingerprint",
    "OrderServiceType",
    "OrderStatus",
    "MIN_TOPUP_RUB",
    "NOTIFICATION_INTERVAL",
    "PERMANENT_END_DATE",
    "PERMANENT_SUBSCRIPTION_DAYS",
    "RATE_LIMIT_BURST",
    "RATE_LIMIT_REQUESTS_PER_MINUTE",
    "REFERRAL_DEFAULT_RATE",
    "REFERRAL_TIERS",
    "REFERRAL_ACTIVE_MIN_TOPUP_RUB",
    "REFERRAL_WELCOME_DISCOUNT_PERCENT",
    "SELF_HEALING_MAX_PER_CYCLE",
    "STANDARD_MAX_DEVICES",
    "STANDARD_MAX_EXPIRY_DAYS",
    "STANDARD_MIN_DEVICES",
    "STANDARD_PLANS",
    "ServerHealthState",
    "ServerLifecycleStatus",
    "ServiceType",
    "STALE_PAYMENT_THRESHOLD",
    "TELEGRAM_MESSAGE_LIMIT",
    "TRAFFIC_SYNC_INTERVAL",
    "DEFAULT_WHITE_INTERNET_SUB_PATH_PREFIX",
    "VPN_ACCESS_GRACE_HOURS",
    "WHITE_INTERNET_BASE_DURATION_DAYS",
    "WHITE_INTERNET_BASE_PRICE_RUB",
    "WHITE_INTERNET_BASE_TRAFFIC_BYTES",
    "WHITE_INTERNET_CHANNEL_URL",
    "WHITE_INTERNET_DEFAULT_DEVICE_LIMIT",
    "WHITE_INTERNET_DEVICE_RESET_COOLDOWN_SECONDS",
    "WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB",
    "WHITE_INTERNET_EXTRA_DEVICE_TRAFFIC_BYTES",
    "WHITE_INTERNET_MAX_DEVICE_LIMIT",
    "WHITE_INTERNET_MAX_EXPIRY_DAYS",
    "WHITE_INTERNET_MAX_QUOTA_BYTES",
    "WHITE_INTERNET_SERVICE_TYPE",
    "WHITE_INTERNET_SUB_PATH_PREFIX",
    "WHITE_INTERNET_SUPPORT_URL",
    "WHITE_INTERNET_TOPUP_PACKS",
    "DEFAULT_VLESS_TLS_FINGERPRINT",
    "VALID_FRAGMENT_PACKETS",
    "VALID_SUB_AUTO_MODES",
    "VALID_VLESS_TLS_FINGERPRINTS",
    "VALID_WI_ALPN_OPTIONS",
    "VLESS_PROTOCOL",
    "VLESS_TLS_FINGERPRINT",
    "WebhookInboxStatus",
    "WhiteInternetProvisioningStatus",
    "WhiteInternetStatus",
    "WORKER_ERROR_SLEEP_INTERVAL",
    "WHITE_INTERNET_CAPABILITY",
    "XRAY_PROTOCOL",
    "YOOKASSA_IP_RANGES",
]
