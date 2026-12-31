"""Single Source of Truth for Standard and White Internet pricing formulas."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import math

from config.constants import (
    REFERRAL_TIERS,
    STANDARD_MAX_DEVICES,
    STANDARD_MIN_DEVICES,
    STANDARD_PLANS,
    STANDARD_PLANS_EFFECTIVE_AT,
    STANDARD_PLANS_NEXT,
    WHITE_INTERNET_BASE_DURATION_DAYS,
    WHITE_INTERNET_BASE_PRICE_RUB,
    WHITE_INTERNET_BASE_TRAFFIC_BYTES,
    WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB,
    WHITE_INTERNET_MAX_DEVICE_LIMIT,
    WHITE_INTERNET_MAX_EXPIRY_DAYS,
    WHITE_INTERNET_MAX_QUOTA_BYTES,
)
from utils.datetime_helpers import is_permanent_subscription, now_utc


def get_active_standard_plans(
    now: datetime | None = None,
) -> dict[int, tuple[int, int]]:
    """Return active Standard pricing table for the given timestamp (default: now UTC)."""
    ref = now or now_utc()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    if ref >= STANDARD_PLANS_EFFECTIVE_AT:
        return STANDARD_PLANS_NEXT
    return STANDARD_PLANS


def calculate_standard_price(
    device_limit: int,
    duration_days: int,
    *,
    now: datetime | None = None,
) -> int:
    """Calculate Standard plan price in RUB for given device_limit (2..10) and duration_days (7/30/90)."""
    plans = get_active_standard_plans(now)
    if duration_days not in plans:
        raise ValueError(
            f"Unsupported duration_days: {duration_days}. Allowed: {sorted(plans)}"
        )
    if device_limit < STANDARD_MIN_DEVICES or device_limit > STANDARD_MAX_DEVICES:
        raise ValueError(
            f"Unsupported device_limit: {device_limit}. Allowed: {STANDARD_MIN_DEVICES}..{STANDARD_MAX_DEVICES}"
        )
    base_price, step_price = plans[duration_days]
    return base_price + (device_limit - STANDARD_MIN_DEVICES) * step_price


def calculate_standard_upgrade_price(
    current_device_limit: int,
    target_device_limit: int,
    days_left: int,
    *,
    now: datetime | None = None,
) -> int:
    """Calculate proportional mid-term Standard device upgrade cost in whole RUB."""
    if target_device_limit <= current_device_limit:
        raise ValueError("target_device_limit must be greater than current_device_limit")
    base_limit = max(STANDARD_MIN_DEVICES, int(current_device_limit))
    diff_30 = calculate_standard_price(
        target_device_limit, 30, now=now
    ) - calculate_standard_price(base_limit, 30, now=now)
    eff_days = max(1, int(days_left))
    return max(1, math.ceil(eff_days * (diff_30 / 30.0)))


def calculate_wi_tier_price(
    device_limit: int,
    base_price: Decimal | None = None,
) -> Decimal:
    """Calculate White Internet monthly renewal/subscription price based on device slots.

    1 device  = base_price (50 GiB base)
    2 devices = base_price + extra_price (100 GiB base)
    3 devices = base_price + 2 * extra_price (150 GiB base)
    """
    limit = max(1, min(int(device_limit), WHITE_INTERNET_MAX_DEVICE_LIMIT))
    base = base_price if base_price is not None else WHITE_INTERNET_BASE_PRICE_RUB
    return base + Decimal(limit - 1) * WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB


def calculate_wi_add_slot_quote(
    expires_at: datetime | None,
    now: datetime | None = None,
) -> tuple[Decimal, int]:
    """Calculate proportional mid-term WI device slot add-on (price_rub, gb_added).

    Derived from WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB and WHITE_INTERNET_BASE_DURATION_DAYS:
      price = max(1, ceil(days_left * extra_price / 30))
      gb_added = max(1, round(days_left * 50 / 30))
    """
    full_gb = max(1, WHITE_INTERNET_BASE_TRAFFIC_BYTES // (1024**3))
    if not expires_at:
        return WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB, full_gb
    ref_now = now or now_utc()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    exp = (
        expires_at
        if expires_at.tzinfo is not None
        else expires_at.replace(tzinfo=timezone.utc)
    )
    if is_permanent_subscription(exp):
        return WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB, full_gb
    days_left = min(
        float(WHITE_INTERNET_MAX_EXPIRY_DAYS),
        max(0.0, (exp - ref_now).total_seconds() / 86400.0),
    )
    period = float(WHITE_INTERNET_BASE_DURATION_DAYS)
    extra_price = float(WHITE_INTERNET_EXTRA_DEVICE_PRICE_RUB)
    price = max(1, math.ceil(days_left * extra_price / period))
    max_gb = max(1, WHITE_INTERNET_MAX_QUOTA_BYTES // (1024**3))
    gb_added = min(max_gb, max(1, round(days_left * float(full_gb) / period)))
    return Decimal(price), int(gb_added)


@dataclass(frozen=True)
class ReferralTierInfo:
    rate: Decimal
    name: str
    needed_for_next: int | None = None
    next_tier_name: str | None = None
    next_rate: Decimal | None = None


def get_referral_tier(active_count: int) -> ReferralTierInfo:
    """Determine referral tier, rate, and progress to next tier based on active referrals count."""
    count = max(0, int(active_count))
    tiers = sorted(REFERRAL_TIERS, key=lambda t: t[0])
    current_tier = tiers[0]
    next_tier = None

    for i, tier in enumerate(tiers):
        threshold, _rate, _name = tier
        if count >= threshold:
            current_tier = tier
            next_tier = tiers[i + 1] if i + 1 < len(tiers) else None
        else:
            break

    _threshold, rate, name = current_tier
    if next_tier is not None:
        next_threshold, next_rate, next_name = next_tier
        return ReferralTierInfo(
            rate=rate,
            name=name,
            needed_for_next=next_threshold - count,
            next_tier_name=next_name,
            next_rate=next_rate,
        )
    return ReferralTierInfo(
        rate=rate,
        name=name,
        needed_for_next=None,
        next_tier_name=None,
        next_rate=None,
    )


__all__ = [
    "ReferralTierInfo",
    "get_referral_tier",
    "get_active_standard_plans",
    "calculate_standard_price",
    "calculate_standard_upgrade_price",
    "calculate_wi_tier_price",
    "calculate_wi_add_slot_quote",
]
