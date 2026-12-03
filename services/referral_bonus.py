"""Referral rewards as spendable, separately attributable account credits."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import (
    REFERRAL_ACTIVE_MIN_TOPUP_RUB,
    REFERRAL_DEFAULT_RATE,
    REFERRAL_TIERS,
)
from config.enums import AdminAuditAction
from database.models import User

_logger = logging.getLogger(__name__)

REFERRAL_BONUS_SOURCE = "referral_bonus"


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


@dataclass(frozen=True)
class ReferralBonusGrantResult:
    referrer_bonus: Decimal = Decimal(0)
    purchaser_welcome_bonus: Decimal = Decimal(0)
    # Identity of the credited referrer (None when no bonus was granted).
    # Carried so the settlement layer can arm the referrer push without
    # re-querying; equality/hash intentionally cover amounts only.
    referrer_user_id: int | None = None
    referrer_telegram_id: int | None = None
    bonus_rate_pct: int = 15
    tier_upgraded: bool = False
    new_tier_name: str | None = None
    new_rate_pct: int | None = None

    def __iter__(self):
        yield self.referrer_bonus
        yield self.purchaser_welcome_bonus

    def __int__(self) -> int:
        return int(self.referrer_bonus)

    def __float__(self) -> float:
        return float(self.referrer_bonus)

    def __eq__(self, other):
        if isinstance(other, Decimal):
            return self.referrer_bonus == other
        if isinstance(other, (int, float)):
            return self.referrer_bonus == Decimal(str(other))
        if isinstance(other, tuple) and len(other) == 2:
            return (self.referrer_bonus, self.purchaser_welcome_bonus) == other
        if isinstance(other, ReferralBonusGrantResult):
            return (
                self.referrer_bonus == other.referrer_bonus
                and self.purchaser_welcome_bonus == other.purchaser_welcome_bonus
            )
        return False

    def __hash__(self):
        return hash((self.referrer_bonus, self.purchaser_welcome_bonus))

    def __add__(self, other):
        if isinstance(other, ReferralBonusGrantResult):
            return self.referrer_bonus + other.referrer_bonus
        return self.referrer_bonus + other

    def __radd__(self, other):
        return other + self.referrer_bonus


def calculate_referral_bonus(
    purchase_amount: object, rate: Decimal | None = None
) -> Decimal:
    """Return referral bonus of a purchase, rounded down to whole rubles."""
    amount = Decimal(str(purchase_amount))
    if not amount.is_finite() or amount <= 0:
        return Decimal(0)
    actual_rate = rate if rate is not None else REFERRAL_DEFAULT_RATE
    return (amount * actual_rate).quantize(
        Decimal(1), rounding=ROUND_DOWN
    )


async def _has_other_qualifying_topup(
    session: AsyncSession,
    *,
    user_id: int,
    exclude_order_id: str | uuid.UUID | None,
    exclude_payment_id: int | None,
) -> bool:
    """True if the user has any qualifying paid activity besides the current operation.

    Used to decide whether the current top-up newly activates the referral:
    the tier rate must be computed from the active count *before* this
    activation, so the very first qualifying activity must not boost its own rate.

    Mirrors the exact same qualifying condition as
    ``get_user_active_referrals_count`` / ``_referral_paid_activity_condition``
    in users_repo: real-money paid order with amount ≥ threshold *and* either a
    balance top-up (service_type == 'topup') or a direct external-gateway
    purchase (payment_method != 'wallet').  Wallet-funded non-topup orders are
    intentionally excluded because they may represent gifted balance.
    """
    from database.models import Order

    order_conds = [
        Order.user_id == user_id,
        Order.status == "paid",
        Order.amount_rub >= REFERRAL_ACTIVE_MIN_TOPUP_RUB,
        or_(
            Order.service_type == "topup",
            Order.payment_method != "wallet",
        ),
    ]
    if exclude_order_id is not None:
        try:
            excl = (
                exclude_order_id
                if isinstance(exclude_order_id, uuid.UUID)
                else uuid.UUID(str(exclude_order_id))
            )
        except (ValueError, TypeError, AttributeError):
            excl = None
        if excl is not None:
            order_conds.append(Order.id != excl)
    other_order = await session.scalar(
        select(Order.id).where(*order_conds).limit(1)
    )
    return other_order is not None


async def grant_referral_bonus_for_topup(
    session: AsyncSession,
    *,
    purchaser_user_id: int,
    payment_id: int | None = None,
    order_id: str | None = None,
    topup_amount: object,
) -> ReferralBonusGrantResult:
    purchaser = await session.scalar(
        select(User)
        .where(
            User.id == purchaser_user_id,
            User.is_deleted.is_(False),
        )
        .with_for_update()
    )
    if (
        purchaser is None
        or not hasattr(purchaser, "referred_by")
        or purchaser.referred_by is None
    ):
        return ReferralBonusGrantResult(
            referrer_bonus=Decimal(0),
            purchaser_welcome_bonus=Decimal(0),
        )

    if purchaser.referred_by == getattr(purchaser, "telegram_id", None):
        return ReferralBonusGrantResult(
            referrer_bonus=Decimal(0),
            purchaser_welcome_bonus=Decimal(0),
        )

    referrer_id = await session.scalar(
        select(User.id).where(
            User.telegram_id == purchaser.referred_by,
            User.is_deleted.is_(False),
        )
    )
    if referrer_id is None:
        return ReferralBonusGrantResult(
            referrer_bonus=Decimal(0),
            purchaser_welcome_bonus=Decimal(0),
        )

    from services.order_service import acquire_user_account_lock

    await acquire_user_account_lock(session, referrer_id)
    referrer = await session.scalar(
        select(User)
        .where(
            User.id == referrer_id,
            User.is_deleted.is_(False),
        )
        .with_for_update()
    )
    if (
        referrer is None
        or not hasattr(referrer, "id")
    ):
        return ReferralBonusGrantResult(
            referrer_bonus=Decimal(0),
            purchaser_welcome_bonus=Decimal(0),
        )

    if getattr(purchaser, "id", None) == getattr(referrer, "id", None):
        return ReferralBonusGrantResult(
            referrer_bonus=Decimal(0),
            purchaser_welcome_bonus=Decimal(0),
        )

    from database.repositories.users_repo import get_user_active_referrals_count

    active_count = await get_user_active_referrals_count(session, referrer.telegram_id)
    # Tier is earned by referrals activated BEFORE this top-up: the very
    # first qualifying activity must not boost its own rate (0-2 -> 15% for
    # the 3rd payer; 20% starts from their NEXT top-up). Repeat top-ups keep
    # the full count. Dust top-ups (< threshold) never activate, so no decrement.
    first_activation = not await _has_other_qualifying_topup(
        session,
        user_id=purchaser.id,
        exclude_order_id=order_id,
        exclude_payment_id=payment_id,
    )
    current_qualifies = Decimal(str(topup_amount)) >= REFERRAL_ACTIVE_MIN_TOPUP_RUB
    if first_activation and current_qualifies:
        effective_count = max(0, active_count - 1)
    else:
        effective_count = active_count
    tier_info = get_referral_tier(effective_count)
    bonus = calculate_referral_bonus(topup_amount, rate=tier_info.rate)
    if bonus <= 0:
        return ReferralBonusGrantResult(
            referrer_bonus=Decimal(0),
            purchaser_welcome_bonus=Decimal(0),
        )

    # 1. Grant tiered bonus (15%..30%) to referrer
    referrer_bonus_granted = Decimal(0)
    op_id = order_id or str(payment_id or "unknown")
    idempotency_key = f"referral-bonus:topup:{op_id}:{referrer.id}"
    from database.repositories.account_ledger_repo import create_admin_adjustment

    _, created = await create_admin_adjustment(
        session,
        user_id=referrer.id,
        signed_amount=bonus,
        idempotency_key=idempotency_key,
        metadata={
            "source": REFERRAL_BONUS_SOURCE,
            "source_type": REFERRAL_BONUS_SOURCE,
            "referrer_user_id": referrer.id,
            "referred_user_id": purchaser.id,
            "referred_telegram_id": purchaser.telegram_id,
            "topup_payment_id": payment_id,
            "topup_order_id": str(order_id) if order_id is not None else None,
            "bonus_rate": str(tier_info.rate),
            "tier_name": tier_info.name,
            "active_referrals_count": effective_count,
        },
        locked_user=referrer,
    )
    if created:
        referrer_bonus_granted = bonus
        from services.audit_service import AuditService
        await AuditService.log_action(
            session,
            admin_id=0,
            action=AdminAuditAction.REFERRAL_BONUS_GRANTED,
            target_type="user",
            target_id=referrer.id,
            details={
                "amount": int(bonus),
                "from_user_id": purchaser.id,
                "payment_id": payment_id,
                "order_id": order_id,
                "bonus_rate": str(tier_info.rate),
                "tier_name": tier_info.name,
                "active_referrals_count": effective_count,
            },
        )
    else:
        referrer_bonus_granted = Decimal(0)

    # 2. Purchaser welcome bonus is granted as a 25% checkout discount on first order
    purchaser_welcome_granted = Decimal(0)
    await session.flush()

    new_tier_info = get_referral_tier(active_count)
    tier_upgraded = bool(first_activation and current_qualifies and new_tier_info.rate > tier_info.rate)
    new_tier_name = new_tier_info.name if tier_upgraded else None
    new_rate_pct = int(new_tier_info.rate * 100) if tier_upgraded else None

    return ReferralBonusGrantResult(
        referrer_bonus=referrer_bonus_granted,
        purchaser_welcome_bonus=purchaser_welcome_granted,
        referrer_user_id=getattr(referrer, "id", None),
        referrer_telegram_id=getattr(referrer, "telegram_id", None),
        bonus_rate_pct=int(tier_info.rate * 100),
        tier_upgraded=tier_upgraded,
        new_tier_name=new_tier_name,
        new_rate_pct=new_rate_pct,
    )

