"""Lightweight helper functions for traffic accounting and node host metric accumulation."""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple


GIB_BYTES = 1024 ** 3
GB_BYTES = 1000 ** 3
HOSTING_TRAFFIC_MODES = ("rx_tx", "tx", "rx")
HOSTING_TRAFFIC_UNITS = ("gib", "gb")


class ServerHostingUsage(NamedTuple):
    limit_gb: int | None
    reset_day: int
    current_cycle: str
    host_bytes: int
    host_gb: float
    pct: float
    mode: str = "rx_tx"
    unit: str = "gib"
    unit_bytes: int = GIB_BYTES
    tx_bytes: int = 0
    rx_bytes: int = 0


def get_server_hosting_reset_day(extra: dict | None) -> int:
    """Extracts clamped hosting billing reset day (1..31) from Server.extra_data."""
    raw = (extra or {}).get("hosting_reset_day", 1)
    if isinstance(raw, bool):
        return 1
    try:
        day = int(raw or 1)
    except (TypeError, ValueError):
        return 1
    return max(1, min(31, day))


def get_server_hosting_traffic_mode(extra: dict | None) -> str:
    """Return normalized host traffic accounting mode ('rx_tx', 'tx', or 'rx')."""
    raw = str((extra or {}).get("hosting_traffic_mode") or "rx_tx").strip().lower()
    return raw if raw in HOSTING_TRAFFIC_MODES else "rx_tx"


def get_server_hosting_traffic_unit(extra: dict | None) -> str:
    """Return normalized host traffic unit ('gib' for 1024^3 or 'gb' for 1000^3)."""
    raw = str((extra or {}).get("hosting_traffic_unit") or "gib").strip().lower()
    return raw if raw in HOSTING_TRAFFIC_UNITS else "gib"


def get_server_hosting_unit_bytes(extra: dict | None) -> int:
    """Return multiplier in bytes for the server's configured host traffic unit."""
    return GB_BYTES if get_server_hosting_traffic_unit(extra) == "gb" else GIB_BYTES


def get_server_hosting_usage(
    extra: dict | None,
    current_time: datetime | None = None,
) -> ServerHostingUsage:
    """Computes current-cycle host traffic usage and hosting limit percentage from Server.extra_data."""
    from utils.datetime_helpers import get_hosting_billing_cycle, now_utc

    data = extra if isinstance(extra, dict) else {}
    now = current_time or now_utc()
    reset_day = get_server_hosting_reset_day(data)
    current_cycle = get_hosting_billing_cycle(now, reset_day)
    mode = get_server_hosting_traffic_mode(data)
    unit = get_server_hosting_traffic_unit(data)
    unit_bytes = GB_BYTES if unit == "gb" else GIB_BYTES

    raw_limit = data.get("hosting_limit_gb")
    limit_gb: int | None = None
    if raw_limit is not None and not isinstance(raw_limit, bool):
        try:
            parsed_limit = int(raw_limit)
            if parsed_limit > 0:
                limit_gb = parsed_limit
        except (TypeError, ValueError):
            pass

    def _cycle_bytes(key: str) -> int:
        if data.get("host_traffic_cycle") != current_cycle:
            return 0
        try:
            return max(0, int(data.get(key, 0) or 0))
        except (TypeError, ValueError):
            return 0

    host_bytes = _cycle_bytes("host_monthly_traffic_bytes")
    tx_bytes = _cycle_bytes("host_monthly_tx_bytes")
    rx_bytes = _cycle_bytes("host_monthly_rx_bytes")
    host_gb = host_bytes / unit_bytes
    pct = (host_bytes / (limit_gb * unit_bytes) * 100.0) if limit_gb else 0.0

    return ServerHostingUsage(
        limit_gb=limit_gb,
        reset_day=reset_day,
        current_cycle=current_cycle,
        host_bytes=host_bytes,
        host_gb=host_gb,
        pct=pct,
        mode=mode,
        unit=unit,
        unit_bytes=unit_bytes,
        tx_bytes=tx_bytes,
        rx_bytes=rx_bytes,
    )


def _calc_direction_delta(curr: int, prev: object) -> int:
    if prev is None or isinstance(prev, bool):
        return 0
    try:
        prev_int = int(prev)
    except (TypeError, ValueError):
        return 0
    return (curr - prev_int) if curr >= prev_int else curr


def accumulate_host_traffic_cycle(
    extra: dict,
    host_tx: int,
    host_rx: int,
    current_cycle: str,
) -> bool:
    """Accumulates cumulative host bytes into extra_data monthly metric with reboot protection.

    Tracks TX and RX baselines separately so switching accounting mode never causes counter jumps.
    Returns True if extra was modified, False otherwise.
    """
    tx_val = max(0, int(host_tx or 0))
    rx_val = max(0, int(host_rx or 0))
    raw_total = tx_val + rx_val
    if raw_total <= 0:
        return False

    mode = get_server_hosting_traffic_mode(extra)
    host_cycle = extra.get("host_traffic_cycle")
    last_raw = extra.get("host_last_raw_bytes")
    last_tx = extra.get("host_last_tx_bytes")
    last_rx = extra.get("host_last_rx_bytes")

    has_split_baselines = last_tx is not None and last_rx is not None
    if has_split_baselines:
        delta_tx = _calc_direction_delta(tx_val, last_tx)
        delta_rx = _calc_direction_delta(rx_val, last_rx)
        if mode == "tx":
            mode_delta = delta_tx
        elif mode == "rx":
            mode_delta = delta_rx
        else:
            mode_delta = delta_tx + delta_rx
    elif last_raw is not None:
        # Seamless one-time bridge from legacy combined host_last_raw_bytes baseline
        raw_delta = _calc_direction_delta(raw_total, last_raw)
        delta_tx = 0
        delta_rx = 0
        mode_delta = raw_delta if mode == "rx_tx" else 0
    else:
        delta_tx = 0
        delta_rx = 0
        mode_delta = 0

    if host_cycle != current_cycle:
        extra["host_traffic_cycle"] = current_cycle
        extra["host_monthly_traffic_bytes"] = (
            mode_delta if (has_split_baselines or last_raw is not None) else 0
        )
        extra["host_monthly_tx_bytes"] = delta_tx
        extra["host_monthly_rx_bytes"] = delta_rx
        extra["host_traffic_offset_bytes"] = 0
        extra["host_last_raw_bytes"] = raw_total
        extra["host_last_tx_bytes"] = tx_val
        extra["host_last_rx_bytes"] = rx_val
        return True

    if not has_split_baselines or delta_tx > 0 or delta_rx > 0 or mode_delta > 0:
        extra["host_monthly_traffic_bytes"] = (
            int(extra.get("host_monthly_traffic_bytes", 0) or 0) + mode_delta
        )
        if delta_tx > 0:
            extra["host_monthly_tx_bytes"] = (
                int(extra.get("host_monthly_tx_bytes", 0) or 0) + delta_tx
            )
        if delta_rx > 0:
            extra["host_monthly_rx_bytes"] = (
                int(extra.get("host_monthly_rx_bytes", 0) or 0) + delta_rx
            )
        extra["host_last_raw_bytes"] = raw_total
        extra["host_last_tx_bytes"] = tx_val
        extra["host_last_rx_bytes"] = rx_val
        return True

    return False


def accumulate_server_traffic_extra(
    server_obj,
    delta_bytes: int,
    host_tx: int,
    host_rx: int,
    now,
    *,
    accumulate_host: bool = True,
) -> bool:
    """Update monthly_traffic_bytes and host_monthly_traffic_bytes on server_obj.extra_data."""
    from utils.datetime_helpers import get_hosting_billing_cycle

    raw_extra = getattr(server_obj, "extra_data", None)
    extra = dict(raw_extra) if isinstance(raw_extra, dict) else {}
    changed = False
    current_cycle = now.strftime("%Y-%m")

    if delta_bytes > 0:
        if extra.get("traffic_cycle") != current_cycle:
            extra["traffic_cycle"] = current_cycle
            extra["monthly_traffic_bytes"] = delta_bytes
        else:
            extra["monthly_traffic_bytes"] = int(extra.get("monthly_traffic_bytes", 0)) + delta_bytes
        changed = True

    if accumulate_host and (host_tx > 0 or host_rx > 0):
        host_cycle = get_hosting_billing_cycle(now, get_server_hosting_reset_day(extra))
        if accumulate_host_traffic_cycle(extra, host_tx, host_rx, host_cycle):
            changed = True

    if changed:
        server_obj.extra_data = extra
    return changed


