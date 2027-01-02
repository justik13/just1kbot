"""General formatting helpers for traffic, datetime, breadcrumbs, and audit logs."""
from datetime import date, datetime, time, timezone
import html
import re

from utils.datetime_helpers import format_datetime_msk


def format_traffic(bytes_value: int) -> str:
    if bytes_value <= 0:
        return "0 B"

    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    size = bytes_value
    unit_index = 0

    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1

    if unit_index == 0:
        return f"{int(size)} {units[unit_index]}"
    return f"{size:.1f} {units[unit_index]}"


def format_tg_time(
    dt: datetime | date | None,
    format_spec: str = "dt",
    fallback_format: str = "%d.%m.%Y %H:%M",
    custom_fallback: str | None = None,
) -> str:
    """Render a datetime into a localized Telegram <tg-time> HTML tag.

    Telegram clients automatically convert the unix timestamp into the user's
    local time zone and language format.
    """
    if dt is None:
        return "—"

    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    elif isinstance(dt, date):
        dt = datetime.combine(dt, time.min, tzinfo=timezone.utc)
    else:
        return "—"

    unix_ts = int(dt.timestamp())
    raw_fallback = custom_fallback if custom_fallback is not None else format_datetime_msk(dt, fallback_format)
    escaped_fallback = html.escape(raw_fallback)
    if unix_ts <= 0:
        return escaped_fallback

    if format_spec:
        clean_spec = re.sub(r"[^a-zA-Z0-9_-]", "", format_spec)
        if clean_spec:
            return f'<tg-time unix="{unix_ts}" format="{clean_spec}">{escaped_fallback}</tg-time>'
    return f'<tg-time unix="{unix_ts}">{escaped_fallback}</tg-time>'


def pluralize(count: int, forms: tuple[str, str, str]) -> str:
    """Russian noun pluralization: forms = (one, few, many)."""
    n = abs(count) % 100
    n1 = n % 10
    if 11 <= n <= 19:
        return forms[2]
    if n1 == 1:
        return forms[0]
    if 2 <= n1 <= 4:
        return forms[1]
    return forms[2]


def format_plural(count: int, forms: tuple[str, str, str]) -> str:
    """Format count with pluralized noun, e.g. '1 день', '2 дня', '5 дней'."""
    return f"{count} {pluralize(count, forms)}"


def country_code_to_flag(code: str | None) -> str:
    """Convert a 2-letter ASCII ISO country code into an emoji flag."""
    if not code:
        return ""
    clean = str(code).strip().upper()
    if clean == "UK":
        clean = "GB"
    if len(clean) == 2 and clean.isascii() and clean.isalpha():
        return chr(0x1F1E6 + ord(clean[0]) - ord("A")) + chr(
            0x1F1E6 + ord(clean[1]) - ord("A")
        )
    return ""


def flag_emoji_to_country_code(raw: str | None) -> str:
    """Extract a 2-letter ISO country code from a regional-indicator flag emoji."""
    chars = [ch for ch in str(raw or "").strip() if 0x1F1E6 <= ord(ch) <= 0x1F1FF]
    if len(chars) >= 2:
        code = chr(ord("A") + ord(chars[0]) - 0x1F1E6) + chr(
            ord("A") + ord(chars[1]) - 0x1F1E6
        )
        return "GB" if code == "UK" else code
    return ""
