"""General formatting helpers for traffic, breadcrumbs, and audit logs."""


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
