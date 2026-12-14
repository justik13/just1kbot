"""Unit tests for MiniApp HMAC authentication, YooKassa IP checks, and HWID subscription guards."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import make_mocked_request

from bot.handlers import vless_web, webhook as webhook_handler
from bot.handlers.webhook import _is_yookassa_ip
from bot.miniapp.auth import require_admin_user, require_authenticated_user
from config.enums import WhiteInternetStatus
from database.repositories.user_devices_repo import calculate_daily_churn_limit
from integrations.payment_gateways.yookassa import SucceededWebhookVerification
from services.miniapp_auth_service import (
    InitDataExpiredError,
    authenticate_miniapp_request,
    validate_telegram_init_data,
)


def _build_signed_init_data(
    bot_token: str,
    *,
    user_id: int = 1001,
    auth_date: int | None = None,
    username: str = "tester",
) -> str:
    ts = int(time.time()) if auth_date is None else auth_date
    payload = {
        "auth_date": str(ts),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps(
            {"id": user_id, "first_name": "Test", "last_name": "User", "username": username},
            separators=(",", ":"),
        ),
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(payload.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode({**payload, "hash": sig})


def test_validate_telegram_init_data_cases():
    token = "123456:TEST_BOT_TOKEN"
    good = _build_signed_init_data(token, user_id=777, username="alice")
    parsed = validate_telegram_init_data(good, token)
    assert parsed is not None
    assert parsed["id"] == 777
    assert parsed["username"] == "alice"

    # Tampered hash or wrong bot token must fail
    assert validate_telegram_init_data(good, "999999:OTHER_TOKEN") is None
    assert validate_telegram_init_data(good + "tamper", token) is None
    assert validate_telegram_init_data("auth_date=123&hash=abc", token) is None

    # Expired auth_date
    expired = _build_signed_init_data(token, auth_date=int(time.time()) - 90000)
    assert validate_telegram_init_data(expired, token, raise_on_expired=False) is None
    with pytest.raises(InitDataExpiredError):
        validate_telegram_init_data(expired, token, raise_on_expired=True)

    # Future auth_date beyond skew must be rejected
    future = _build_signed_init_data(token, auth_date=int(time.time()) + 3600)
    assert validate_telegram_init_data(future, token) is None


@pytest.mark.asyncio
async def test_miniapp_auth_and_admin_guards(monkeypatch: pytest.MonkeyPatch):
    token = "123456:GUARD_TOKEN"
    fake_settings = SimpleNamespace(BOT_TOKEN=token, ADMIN_IDS=[42])
    monkeypatch.setattr("services.miniapp_auth_service.get_settings", lambda: fake_settings)
    monkeypatch.setattr("utils.admin.get_settings", lambda: fake_settings)
    monkeypatch.setattr("bot.miniapp.auth.check_miniapp_rate_limit", lambda _req: None)

    admin_init = _build_signed_init_data(token, user_id=42, username="boss")
    user_init = _build_signed_init_data(token, user_id=99, username="member")
    expired_init = _build_signed_init_data(token, user_id=99, auth_date=int(time.time()) - 90000)

    assert authenticate_miniapp_request(None) is None
    ctx = authenticate_miniapp_request(admin_init)
    assert ctx is not None and ctx.is_admin is True and ctx.telegram_id == 42

    req_missing = make_mocked_request("GET", "/api/user/profile")
    ok_ctx, err = await require_authenticated_user(req_missing)
    assert ok_ctx is None and err is not None and err.status == 401

    req_expired = make_mocked_request(
        "GET", "/api/user/profile", headers={"X-Telegram-Init-Data": expired_init}
    )
    ok_ctx, err = await require_authenticated_user(req_expired)
    assert ok_ctx is None and err is not None and err.status == 401
    assert json.loads(err.text)["code"] == "init_data_expired"

    req_non_admin = make_mocked_request(
        "GET", "/api/admin/nodes", headers={"Authorization": f"tma {user_init}"}
    )
    ok_ctx, err = await require_admin_user(req_non_admin)
    assert ok_ctx is None and err is not None and err.status == 403

    req_admin = make_mocked_request(
        "GET", "/api/admin/nodes", headers={"Authorization": f"Bearer {admin_init}"}
    )
    ok_ctx, err = await require_admin_user(req_admin)
    assert err is None and ok_ctx is not None and ok_ctx.is_admin is True


def test_yookassa_ip_allowlist_and_daily_churn_formula(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "bot.handlers.webhook.get_settings",
        lambda: SimpleNamespace(yookassa_allowed_ip_ranges=("185.71.76.0/27", "77.75.156.11/32")),
    )
    assert _is_yookassa_ip("185.71.76.5") is True
    assert _is_yookassa_ip("77.75.156.11") is True
    assert _is_yookassa_ip("192.168.1.10") is False
    assert _is_yookassa_ip("not-an-ip") is False

    assert calculate_daily_churn_limit(1) == 3
    assert calculate_daily_churn_limit(2) == 4
    assert calculate_daily_churn_limit(5) == 7  # Python round(2.5) == 2 -> 5 + 2
    assert calculate_daily_churn_limit(10) == 15


@pytest.mark.asyncio
async def test_subscription_feed_rejects_bad_and_missing_hwid_and_limit_exceeded(
    monkeypatch: pytest.MonkeyPatch,
):
    token = "tok-1234567890abcdef"
    monkeypatch.setattr(vless_web._ip_rate_limiter, "check", lambda _ip: (True, 0))
    monkeypatch.setattr(vless_web._token_rate_limiter, "check", lambda _tok: (True, 0))

    # 1. Short token -> 404; invalid HWID format -> 400 before DB access
    short_req = make_mocked_request("GET", "/sub/short", match_info={"token": "short"})
    assert (await vless_web.serve_unified_subscription_feed(short_req)).status == 404

    bad_req = make_mocked_request(
        "GET",
        f"/sub/{token}",
        match_info={"token": token},
        headers={"X-Hwid": "bad hwid!!", "User-Agent": "Happ/2.0"},
    )
    resp_bad = await vless_web.serve_unified_subscription_feed(bad_req)
    assert resp_bad.status == 400
    assert resp_bad.headers.get("x-hwid-required") == "true"

    # Prepare active WI subscription + mocked DB for missing HWID & limit exceeded checks
    fake_user = SimpleNamespace(id=7, is_deleted=False, financial_hold=False)
    fake_wi = SimpleNamespace(
        id=11,
        user_id=7,
        token=token,
        uuid="11111111-1111-4111-8111-111111111111",
        status=WhiteInternetStatus.ACTIVE,
        expires_at=datetime.now(timezone.utc) + timedelta(days=15),
        base_traffic_bytes=50 * 1024**3,
        extra_traffic_bytes=0,
        traffic_used_bytes=0,
        traffic_uplink_bytes=0,
        traffic_downlink_bytes=0,
        traffic_overage_bytes=0,
        device_limit=1,
    )

    class _DummyCtx:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *_args):
            return None

    with (
        patch.object(vless_web, "session_scope", lambda: _DummyCtx()),
        patch.object(vless_web.vless_subscription_repo, "get_subscription_by_token", AsyncMock(return_value=None)),
        patch.object(vless_web.vless_subscription_repo, "get_subscription_by_user_id", AsyncMock(return_value=None)),
        patch.object(vless_web.white_internet_repo, "get_subscription_by_token", AsyncMock(return_value=fake_wi)),
        patch.object(vless_web.users_repo, "get_user_by_id", AsyncMock(return_value=fake_user)),
        patch.object(vless_web, "_resolve_bot_username", AsyncMock(return_value="just1k_test_bot")),
        patch.object(vless_web, "_load_subscription_ui_settings", AsyncMock(return_value={"stubs": {}})),
    ):
        # 2. Missing HWID from app client -> 403 HWID required
        no_hwid_req = make_mocked_request(
            "GET",
            f"/sub/{token}",
            match_info={"token": token},
            headers={"User-Agent": "Happ/2.0"},
        )
        resp_missing = await vless_web.serve_unified_subscription_feed(no_hwid_req)
        assert resp_missing.status == 403
        assert resp_missing.headers.get("x-hwid-required") == "true"

        # 3. Device slot limit reached -> notice response with Device-Limit-Exceeded headers
        with patch.object(
            vless_web.user_devices_repo,
            "register_user_device",
            AsyncMock(return_value=(False, False, 1, 1, "slot_limit")),
        ):
            limit_req = make_mocked_request(
                "GET",
                f"/sub/{token}",
                match_info={"token": token},
                headers={"X-Hwid": "device-overflow-99", "User-Agent": "Happ/2.0"},
            )
            resp_limit = await vless_web.serve_unified_subscription_feed(limit_req)
            assert resp_limit.status == 200
            assert resp_limit.headers.get("Device-Limit-Exceeded") == "1"
            assert resp_limit.headers.get("Device-Limit") == "1"
            assert resp_limit.headers.get("Device-Active-Count") == "1"
            assert resp_limit.headers.get("x-hwid-max-devices-reached") == "true"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected_status"),
    [
        ("retry_timeout", 503),
        ("retry_temp", 503),
        ("retry_pending", 503),
        ("retry_network", 503),
        ("retry_error", 500),
        ("reject_status", 400),
        ("reject_amount", 400),
    ],
)
async def test_yookassa_webhook_api_verification_outcomes(
    monkeypatch: pytest.MonkeyPatch, outcome: str, expected_status: int
):
    monkeypatch.setenv("CI_TEST_MODE", "false")

    class _DummyPreSession:
        async def scalar(self, *_args, **_kwargs):
            return None

    class _DummyCtx:
        async def __aenter__(self):
            return _DummyPreSession()

        async def __aexit__(self, *_args):
            return None

    payload = {
        "type": "notification",
        "event": "payment.succeeded",
        "object": {
            "id": "pay_verify_1",
            "status": "succeeded",
            "amount": {"value": "100.00", "currency": "RUB"},
            "metadata": {"order_id": "11111111-1111-4111-8111-111111111111"},
        },
    }
    req = make_mocked_request("POST", "/webhook/yookassa")
    req.json = AsyncMock(return_value=payload)  # type: ignore[method-assign]

    fake_gw = SimpleNamespace(
        verify_succeeded_webhook=AsyncMock(
            return_value=SucceededWebhookVerification(
                outcome=outcome,
                status_str="canceled" if outcome == "reject_status" else "pending",
                detail="test_detail",
            )
        )
    )

    with (
        patch.object(webhook_handler, "session_scope", lambda: _DummyCtx()),
        patch.object(webhook_handler, "_is_yookassa_ip", return_value=True),
        patch.object(webhook_handler, "_get_real_ip", return_value="185.71.76.5"),
        patch("integrations.payment_gateways.factory.get_payment_gateway", return_value=fake_gw),
    ):
        resp = await webhook_handler.yookassa_webhook_handler(req)

    assert resp.status == expected_status
    fake_gw.verify_succeeded_webhook.assert_awaited_once()
