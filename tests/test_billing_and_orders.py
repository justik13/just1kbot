"""Unit tests for pure billing calculation, payment split, and webhook validation."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest

from bot.handlers.webhook import _validate_webhook_payload
from bot.miniapp.handlers_user import _calc_payment_split
from config.constants import MIN_TOPUP_RUB, STANDARD_PLANS_EFFECTIVE_AT
from config.tariffs import calculate_standard_price, calculate_standard_upgrade_price
from integrations.payment_gateways.yookassa import YooKassaGateway


def test_standard_tariff_calculation():
    msk = timezone(timedelta(hours=3))
    before_cutover = datetime(2027, 1, 7, 23, 59, 59, tzinfo=msk)
    at_cutover = STANDARD_PLANS_EFFECTIVE_AT

    # Before Jan 8, 2027 00:00 MSK: legacy schedule (39/99/255, steps 12/30/78)
    assert calculate_standard_price(2, 7, now=before_cutover) == 39
    assert calculate_standard_price(2, 30, now=before_cutover) == 99
    assert calculate_standard_price(3, 30, now=before_cutover) == 129
    assert calculate_standard_price(5, 30, now=before_cutover) == 189
    assert calculate_standard_price(2, 90, now=before_cutover) == 255
    assert calculate_standard_upgrade_price(2, 3, 30, now=before_cutover) == 30

    # From Jan 8, 2027 00:00 MSK: updated schedule (49/129/329, steps 15/35/89)
    assert calculate_standard_price(2, 7, now=at_cutover) == 49
    assert calculate_standard_price(3, 7, now=at_cutover) == 64
    assert calculate_standard_price(2, 30, now=at_cutover) == 129
    assert calculate_standard_price(3, 30, now=at_cutover) == 164
    assert calculate_standard_price(5, 30, now=at_cutover) == 234
    assert calculate_standard_price(2, 90, now=at_cutover) == 329
    assert calculate_standard_price(3, 90, now=at_cutover) == 418
    assert calculate_standard_upgrade_price(2, 3, 30, now=at_cutover) == 35


def test_payment_split_card_threshold():
    # When use_balance is False, full amount goes to card (with min topup floor)
    res = _calc_payment_split(100, real_avail=50, bonus_avail=0, use_balance=False)
    assert res == {"bonus_used": 0, "real_used": 0, "card_to_pay": 100, "change_left": 0}

    # When full balance available, 0 card to pay
    res = _calc_payment_split(100, real_avail=100, bonus_avail=0, use_balance=True)
    assert res == {"bonus_used": 0, "real_used": 100, "card_to_pay": 0, "change_left": 0}

    # Bonus is used first
    res = _calc_payment_split(100, real_avail=50, bonus_avail=70, use_balance=True)
    assert res == {"bonus_used": 70, "real_used": 30, "card_to_pay": 0, "change_left": 0}

    # Min card topup threshold enforcement (topup + auto-purchase model):
    # missing = 10 < MIN_TOPUP_RUB (39) -> card_to_pay = 39, change_left = 29 remains on balance
    res = _calc_payment_split(100, real_avail=90, bonus_avail=0, use_balance=True)
    assert res["card_to_pay"] == int(MIN_TOPUP_RUB)
    assert res["real_used"] == 90
    assert res["change_left"] == int(MIN_TOPUP_RUB) - 10


@pytest.mark.asyncio
async def test_yookassa_parse_webhook_currency_mismatch():
    gw = YooKassaGateway()
    res = await gw.parse_webhook({
        "event": "payment.succeeded",
        "object": {
            "id": "pay_usd",
            "status": "succeeded",
            "amount": {"value": "100.00", "currency": "USD"},
            "metadata": {"order_id": str(uuid.uuid4())},
        },
    })
    assert res.is_paid is False
    assert res.amount_rub is None
    assert getattr(res, "mismatch_reason", None) is not None


def test_validate_webhook_payload_contract():
    event, _obj, provider_id, payment_id = _validate_webhook_payload({
        "type": "notification",
        "event": "payment.succeeded",
        "object": {"id": "pay_123"},
    })
    assert event == "payment.succeeded"
    assert provider_id == "pay_123"
    assert payment_id == "pay_123"

    r_event, _r_obj, r_prov_id, r_pay_id = _validate_webhook_payload({
        "type": "notification",
        "event": "refund.succeeded",
        "object": {"id": "ref_1", "payment_id": "pay_123"},
    })
    assert r_event == "refund.succeeded"
    assert r_prov_id == "ref_1"
    assert r_pay_id == "pay_123"

    with pytest.raises(ValueError, match="unsupported_event"):
        _validate_webhook_payload({
            "type": "notification",
            "event": "payout.succeeded",
            "object": {"id": "po_1"},
        })

    with pytest.raises(ValueError, match="identity"):
        _validate_webhook_payload({
            "type": "notification",
            "event": "refund.succeeded",
            "object": {"id": "ref_only"},
        })
