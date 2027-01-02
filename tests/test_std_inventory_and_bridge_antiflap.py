"""Unit tests for Standard (:std) inventory reconciliation and EU bridge anti-flap hysteresis."""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config.enums import ServerHealthState, ServerLifecycleStatus
from database.models import Server
from services import topology_sync_service
from services.workers import cleanup, node_monitor
from services.xray_node_client import SyncResponse, SyncResult


def _make_ru_hub(server_id: int = 10, extra_data: dict | None = None) -> Server:
    return Server(
        id=server_id,
        name=f"RU Hub {server_id}",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        role="ru_hub",
        capabilities=["ru_hub", "vless"],
        api_url=f"https://ru{server_id}.example.test:8444",
        api_key="test-key",
        xray_instance_epoch="epoch-1",
        extra_data=extra_data if extra_data is not None else {
            "role": "ru_hub",
            "ip": f"10.0.0.{server_id}",
            "domain": f"ru{server_id}.example.test",
            "xray_api_url": f"https://ru{server_id}.example.test:8444",
        },
    )


def _make_eu_hub(server_id: int, ip: str, domain: str, bridge_uuid: str) -> Server:
    return Server(
        id=server_id,
        name=f"EU Hub {server_id}",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        role="eu_hub",
        capabilities=["eu_hub"],
        api_url=f"https://{domain}:8444",
        api_key="test-key",
        xray_instance_epoch="epoch-eu",
        extra_data={
            "role": "eu_hub",
            "ip": ip,
            "domain": domain,
            "bridge_uuid": bridge_uuid,
            "xray_api_url": f"https://{domain}:8444",
        },
    )


def _make_exit_node(server_id: int, ip: str, domain: str, bridge_uuid: str, loc_code: str = "nl") -> Server:
    return Server(
        id=server_id,
        name=f"Exit {server_id}",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        role="exit_node",
        capabilities=["exit_node"],
        api_url=f"https://{domain}:8444",
        api_key="test-key",
        xray_instance_epoch="epoch-exit",
        extra_data={
            "role": "exit_node",
            "ip": ip,
            "domain": domain,
            "bridge_uuid": bridge_uuid,
            "location_code": loc_code,
            "in_standard": True,
            "in_white_internet": True,
            "xray_api_url": f"https://{domain}:8444",
        },
    )


@contextlib.asynccontextmanager
async def _dummy_session_scope():
    yield MagicMock()


class _FakeXrayClient:
    def __init__(
        self,
        *,
        inventory_response: tuple[bool, dict | None, str | None],
        batch_response: tuple[bool, set[str], dict[str, str]] | None = None,
        sync_responses: list[SyncResponse] | None = None,
    ):
        self.inventory_response = inventory_response
        self.batch_response = batch_response
        self.sync_responses = list(sync_responses or [])
        self.get_inventory_calls: list[dict] = []
        self.batch_calls: list[list[dict]] = []
        self.sync_calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return None

    async def get_inventory(self, api_url: str, api_key: str, client_ids=None, service: str | None = None):
        self.get_inventory_calls.append({"api_url": api_url, "service": service, "client_ids": client_ids})
        return self.inventory_response

    async def batch_sync_clients(self, api_url: str, api_key: str, clients: list[dict], *, timeout: float = 60.0):
        self.batch_calls.append(clients)
        if self.batch_response is not None:
            return self.batch_response
        return True, {str(c["uuid"]).lower() for c in clients}, {}

    async def sync_client(
        self,
        api_url: str,
        api_key: str,
        client_uuid: str,
        is_active: bool,
        version: int | None = None,
        expected_node_epoch: str | None = None,
        idempotency_key: str | None = None,
        service: str | None = None,
        email: str | None = None,
    ) -> SyncResponse:
        self.sync_calls.append({
            "uuid": client_uuid,
            "is_active": is_active,
            "version": version,
            "expected_node_epoch": expected_node_epoch,
            "service": service,
        })
        if self.sync_responses:
            return self.sync_responses.pop(0)
        return SyncResponse(SyncResult.APPLIED, verified_inbounds=["just1k-vless-direct"], all_inbounds_verified=True)


@pytest.mark.asyncio
async def test_std_inventory_reconcile_deprovisions_orphans_with_safe_version():
    cleanup._last_vless_inventory_sweep_by_server.clear()
    cleanup._vless_inventory_fail_backoff.clear()

    active_base = "11111111-2222-3333-4444-555555555555"
    active_exit = str(uuid.uuid5(uuid.UUID(active_base), "nl")).lower()
    orphan_a = "1db87238-0000-0000-0000-000000000001"
    orphan_b = "f892e342-0000-0000-0000-000000000002"

    fake_client = _FakeXrayClient(
        inventory_response=(
            True,
            {
                "status": "ok",
                "node_epoch": "epoch-1",
                "managed_inbounds": ["just1k-vless-direct"],
                "inventory": {
                    active_base: {"observed_state": "active", "inbounds": {"just1k-vless-direct": True}, "version": 3},
                    active_exit: {"observed_state": "active", "inbounds": {"just1k-vless-direct": True}, "version": 3},
                    orphan_a: {"observed_state": "active", "inbounds": {"just1k-vless-direct": True}, "version": 1},
                    orphan_b: {"observed_state": "active", "inbounds": {"just1k-vless-direct": True}, "version": 5},
                },
            },
            None,
        )
    )

    ru_hub = _make_ru_hub(10)
    with (
        patch.object(cleanup, "session_scope", _dummy_session_scope),
        patch(
            "services.vless_subscription_service.VlessSubscriptionService.get_revocation_target_servers",
            new=AsyncMock(return_value=[ru_hub]),
        ),
        patch.object(
            cleanup,
            "_collect_expected_active_std_uuids",
            new=AsyncMock(return_value={active_base, active_exit}),
        ),
        patch("services.xray_node_client.XrayNodeClient", return_value=fake_client),
    ):
        deprovisioned = await cleanup._reconcile_vless_inventory_drift()
        # Immediate second call must respect 600s per-server cooldown
        deprovisioned_again = await cleanup._reconcile_vless_inventory_drift()

    assert deprovisioned == 2
    assert deprovisioned_again == 0
    assert len(fake_client.get_inventory_calls) == 1
    assert fake_client.get_inventory_calls[0]["service"] == "vless"
    assert len(fake_client.batch_calls) == 1
    by_uuid = {item["uuid"]: item for item in fake_client.batch_calls[0]}
    assert set(by_uuid.keys()) == {orphan_a, orphan_b}
    assert by_uuid[orphan_a]["service"] == "vless"
    assert by_uuid[orphan_a]["is_active"] is False
    assert by_uuid[orphan_a]["version"] == 2
    assert by_uuid[orphan_b]["service"] == "vless"
    assert by_uuid[orphan_b]["is_active"] is False
    assert by_uuid[orphan_b]["version"] == 6


@pytest.mark.asyncio
async def test_std_inventory_reconcile_never_touches_white_internet():
    cleanup._last_vless_inventory_sweep_by_server.clear()
    cleanup._vless_inventory_fail_backoff.clear()

    wi_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    ru_hub = _make_ru_hub(11)

    # Case 1: managed_inbounds contains a WI inbound -> fail closed
    client_mixed_managed = _FakeXrayClient(
        inventory_response=(
            True,
            {
                "status": "ok",
                "managed_inbounds": ["just1k-vless-direct", "just1k-wl-default"],
                "inventory": {
                    wi_uuid: {"observed_state": "active", "inbounds": {"just1k-wl-default": True}, "version": 4},
                },
            },
            None,
        )
    )
    with (
        patch.object(cleanup, "session_scope", _dummy_session_scope),
        patch(
            "services.vless_subscription_service.VlessSubscriptionService.get_revocation_target_servers",
            new=AsyncMock(return_value=[ru_hub]),
        ),
        patch.object(cleanup, "_collect_expected_active_std_uuids", new=AsyncMock(return_value=set())),
        patch("services.xray_node_client.XrayNodeClient", return_value=client_mixed_managed),
    ):
        assert await cleanup._reconcile_vless_inventory_drift() == 0
    assert client_mixed_managed.batch_calls == []
    assert client_mixed_managed.sync_calls == []

    # Case 2: entry only present on just1k-wl-default inbound -> ignored
    cleanup._last_vless_inventory_sweep_by_server.clear()
    cleanup._vless_inventory_fail_backoff.clear()
    client_wi_only_entry = _FakeXrayClient(
        inventory_response=(
            True,
            {
                "status": "ok",
                "managed_inbounds": ["just1k-vless-direct"],
                "inventory": {
                    wi_uuid: {
                        "observed_state": "partial",
                        "inbounds": {"just1k-vless-direct": False, "just1k-wl-default": True},
                        "version": 4,
                    },
                },
            },
            None,
        )
    )
    with (
        patch.object(cleanup, "session_scope", _dummy_session_scope),
        patch(
            "services.vless_subscription_service.VlessSubscriptionService.get_revocation_target_servers",
            new=AsyncMock(return_value=[ru_hub]),
        ),
        patch.object(cleanup, "_collect_expected_active_std_uuids", new=AsyncMock(return_value=set())),
        patch("services.xray_node_client.XrayNodeClient", return_value=client_wi_only_entry),
    ):
        assert await cleanup._reconcile_vless_inventory_drift() == 0
    assert client_wi_only_entry.batch_calls == []
    assert client_wi_only_entry.sync_calls == []


@pytest.mark.asyncio
async def test_std_inventory_reconcile_fail_closed_on_db_and_api_errors():
    cleanup._last_vless_inventory_sweep_by_server.clear()
    cleanup._vless_inventory_fail_backoff.clear()
    ru_hub = _make_ru_hub(12)
    orphan = "1db87238-0000-0000-0000-000000000099"

    # 1) DB error on initial expected read -> no API calls, no revocation
    fake_client = _FakeXrayClient(inventory_response=(True, {"inventory": {}}, None))
    with (
        patch.object(cleanup, "session_scope", _dummy_session_scope),
        patch(
            "services.vless_subscription_service.VlessSubscriptionService.get_revocation_target_servers",
            new=AsyncMock(return_value=[ru_hub]),
        ),
        patch.object(cleanup, "_collect_expected_active_std_uuids", new=AsyncMock(side_effect=RuntimeError("db down"))),
        patch("services.xray_node_client.XrayNodeClient", return_value=fake_client),
    ):
        assert await cleanup._reconcile_vless_inventory_drift() == 0
    assert fake_client.get_inventory_calls == []

    # 2) Node API failure -> fail closed, sets backoff
    api_fail_client = _FakeXrayClient(inventory_response=(False, None, "HTTP 503"))
    with (
        patch.object(cleanup, "session_scope", _dummy_session_scope),
        patch(
            "services.vless_subscription_service.VlessSubscriptionService.get_revocation_target_servers",
            new=AsyncMock(return_value=[ru_hub]),
        ),
        patch.object(cleanup, "_collect_expected_active_std_uuids", new=AsyncMock(return_value=set())),
        patch("services.xray_node_client.XrayNodeClient", return_value=api_fail_client),
    ):
        assert await cleanup._reconcile_vless_inventory_drift() == 0
    assert api_fail_client.batch_calls == []
    assert 12 in cleanup._vless_inventory_fail_backoff

    # 3) DB error on TOCTOU re-check -> fail closed, zero revocation
    cleanup._last_vless_inventory_sweep_by_server.clear()
    cleanup._vless_inventory_fail_backoff.clear()
    toctou_fail_client = _FakeXrayClient(
        inventory_response=(
            True,
            {
                "status": "ok",
                "managed_inbounds": ["just1k-vless-direct"],
                "inventory": {
                    orphan: {"observed_state": "active", "inbounds": {"just1k-vless-direct": True}, "version": 2},
                },
            },
            None,
        )
    )
    with (
        patch.object(cleanup, "session_scope", _dummy_session_scope),
        patch(
            "services.vless_subscription_service.VlessSubscriptionService.get_revocation_target_servers",
            new=AsyncMock(return_value=[ru_hub]),
        ),
        patch.object(
            cleanup,
            "_collect_expected_active_std_uuids",
            new=AsyncMock(side_effect=[set(), RuntimeError("db recheck timeout")]),
        ),
        patch("services.xray_node_client.XrayNodeClient", return_value=toctou_fail_client),
    ):
        assert await cleanup._reconcile_vless_inventory_drift() == 0
    assert toctou_fail_client.batch_calls == []

    # 4) UUID legitimately added between first read and TOCTOU re-check -> NOT revoked
    cleanup._last_vless_inventory_sweep_by_server.clear()
    cleanup._vless_inventory_fail_backoff.clear()
    with (
        patch.object(cleanup, "session_scope", _dummy_session_scope),
        patch(
            "services.vless_subscription_service.VlessSubscriptionService.get_revocation_target_servers",
            new=AsyncMock(return_value=[ru_hub]),
        ),
        patch.object(
            cleanup,
            "_collect_expected_active_std_uuids",
            new=AsyncMock(side_effect=[set(), {orphan}]),
        ),
        patch("services.xray_node_client.XrayNodeClient", return_value=toctou_fail_client),
    ):
        assert await cleanup._reconcile_vless_inventory_drift() == 0
    assert toctou_fail_client.batch_calls == []


@pytest.mark.asyncio
async def test_std_inventory_reconcile_fallback_and_already_newer_retry():
    cleanup._last_vless_inventory_sweep_by_server.clear()
    cleanup._vless_inventory_fail_backoff.clear()

    ru_hub = _make_ru_hub(13)
    orphan = "f892e342-0000-0000-0000-000000000007"
    fake_client = _FakeXrayClient(
        inventory_response=(
            True,
            {
                "status": "ok",
                "node_epoch": "epoch-1",
                "managed_inbounds": ["just1k-vless-direct"],
                "inventory": {
                    orphan: {"observed_state": "active", "inbounds": {"just1k-vless-direct": True}, "version": 3},
                },
            },
            None,
        ),
        batch_response=(False, set(), {}),
        sync_responses=[
            SyncResponse(
                SyncResult.ALREADY_NEWER,
                raw_data={"state": "active", "version": 7, "all_inbounds_verified": True},
            ),
            SyncResponse(
                SyncResult.APPLIED,
                verified_inbounds=["just1k-vless-direct"],
                all_inbounds_verified=True,
            ),
        ],
    )
    with (
        patch.object(cleanup, "session_scope", _dummy_session_scope),
        patch(
            "services.vless_subscription_service.VlessSubscriptionService.get_revocation_target_servers",
            new=AsyncMock(return_value=[ru_hub]),
        ),
        patch.object(cleanup, "_collect_expected_active_std_uuids", new=AsyncMock(return_value=set())),
        patch("services.xray_node_client.XrayNodeClient", return_value=fake_client),
    ):
        deprov = await cleanup._reconcile_vless_inventory_drift()

    assert deprov == 1
    assert len(fake_client.sync_calls) == 2
    assert fake_client.sync_calls[0]["version"] == 4
    assert fake_client.sync_calls[0]["service"] == "vless"
    assert fake_client.sync_calls[1]["version"] == 8
    assert fake_client.sync_calls[1]["service"] == "vless"


@pytest.mark.asyncio
async def test_bridge_antiflap_hysteresis_cooldown_and_escalating_backoff():
    node_monitor._monitor_states.clear()
    ru_hub = _make_ru_hub(100, extra_data={"role": "ru_hub"})
    eu1 = _make_eu_hub(201, "198.51.100.1", "eu1.example.test", "11111111-1111-1111-1111-111111111111")
    eu2 = _make_eu_hub(202, "198.51.100.2", "eu2.example.test", "22222222-2222-2222-2222-222222222222")

    eu_by_id = {eu1.id: eu1, eu2.id: eu2}
    eu_by_ip = {"198.51.100.1": eu1, "198.51.100.2": eu2}
    eu_by_dom = {"eu1.example.test": eu1, "eu2.example.test": eu2}
    enabled_eus = {eu1.id, eu2.id}

    async def _fake_update_server(_session, srv, **kwargs):
        if "extra_data" in kwargs:
            srv.extra_data = kwargs["extra_data"]
        return srv

    now_box = [10000.0]

    async def _eval(ok: bool, checked_at: float) -> bool:
        with (
            patch.object(node_monitor, "session_scope", _dummy_session_scope),
            patch.object(node_monitor, "get_server_by_id", new=AsyncMock(return_value=ru_hub)),
            patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
            patch.object(node_monitor, "_send_admin_alert_msg", new=AsyncMock(return_value=True)),
            patch.object(node_monitor.time, "time", side_effect=lambda: now_box[0]),
        ):
            return await node_monitor._evaluate_ru_hub_bridge_health(
                bot=SimpleNamespace(),
                server=ru_hub,
                bridge_health_map={
                    "198.51.100.1": {"ok": ok, "error": "" if ok else "timeout", "checked_at": checked_at},
                },
                eu_hubs_by_id=eu_by_id,
                eu_hubs_by_ip=eu_by_ip,
                eu_hubs_by_domain=eu_by_dom,
                all_enabled_eu_ids=enabled_eus,
            )

    # 1) First fail -> not blocked yet
    assert await _eval(False, 1.0) is False
    assert ru_hub.extra_data.get("blocked_eu_ids") is None

    # 2) Second consecutive fail -> blocked with 900s cooldown (flap_count=0)
    now_box[0] = 10060.0
    assert await _eval(False, 2.0) is True
    assert ru_hub.extra_data.get("blocked_eu_ids") == [201]
    bh_entry = ru_hub.extra_data["bridge_health_state"]["201"]
    assert bh_entry["flap_count"] == 0
    assert bh_entry["unblock_not_before"] == pytest.approx(10060.0 + node_monitor.BRIDGE_BLOCK_COOLDOWN_SECONDS)

    # 3) 5 consecutive healthy samples BEFORE cooldown expires -> MUST remain blocked, topology_dirty=False
    for i in range(5):
        now_box[0] += 60.0
        assert await _eval(True, 10.0 + i) is False
    assert ru_hub.extra_data.get("blocked_eu_ids") == [201]

    # 4) Advance past 900s cooldown -> next healthy sample unblocks (succs >= 5 and cooldown elapsed)
    now_box[0] = 10060.0 + node_monitor.BRIDGE_BLOCK_COOLDOWN_SECONDS + 1.0
    assert await _eval(True, 20.0) is True
    assert ru_hub.extra_data.get("blocked_eu_ids") is None
    assert ru_hub.extra_data["bridge_health_state"]["201"]["last_unblocked_at"] == pytest.approx(now_box[0])

    # 5) Flaps again within BRIDGE_FLAP_WINDOW_SECONDS -> re-blocks with escalated 2x cooldown (1800s)
    now_box[0] += 60.0
    assert await _eval(False, 21.0) is False
    now_box[0] += 60.0
    assert await _eval(False, 22.0) is True
    assert ru_hub.extra_data.get("blocked_eu_ids") == [201]
    bh_entry2 = ru_hub.extra_data["bridge_health_state"]["201"]
    assert bh_entry2["flap_count"] == 1
    assert bh_entry2["unblock_not_before"] == pytest.approx(now_box[0] + node_monitor.BRIDGE_BLOCK_COOLDOWN_SECONDS * 2)


@pytest.mark.asyncio
async def test_bridge_effective_partition_suppresses_noop_topology_dirty():
    node_monitor._monitor_states.clear()
    ru_hub = _make_ru_hub(101, extra_data={"role": "ru_hub"})
    eu_only = _make_eu_hub(301, "198.51.100.9", "eu-only.example.test", "33333333-3333-3333-3333-333333333333")

    async def _fake_update_server(_session, srv, **kwargs):
        if "extra_data" in kwargs:
            srv.extra_data = kwargs["extra_data"]
        return srv

    for idx in (1.0, 2.0):
        with (
            patch.object(node_monitor, "session_scope", _dummy_session_scope),
            patch.object(node_monitor, "get_server_by_id", new=AsyncMock(return_value=ru_hub)),
            patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
            patch.object(node_monitor, "_send_admin_alert_msg", new=AsyncMock(return_value=True)),
        ):
            dirty = await node_monitor._evaluate_ru_hub_bridge_health(
                bot=SimpleNamespace(),
                server=ru_hub,
                bridge_health_map={"198.51.100.9": {"ok": False, "error": "timeout", "checked_at": idx}},
                eu_hubs_by_id={eu_only.id: eu_only},
                eu_hubs_by_ip={"198.51.100.9": eu_only},
                eu_hubs_by_domain={"eu-only.example.test": eu_only},
                all_enabled_eu_ids={eu_only.id},
            )
    # Fail-safe keeps the sole EU hub routed, so effective topology did not change
    assert ru_hub.extra_data.get("blocked_eu_ids") == [301]
    assert dirty is False


@pytest.mark.asyncio
async def test_push_v2_topology_links_only_changed_skips_identical_payloads():
    topology_sync_service.clear_topology_push_cache()

    ru_hub = _make_ru_hub(1)
    eu1 = _make_eu_hub(2, "198.51.100.1", "eu1.example.test", "11111111-1111-1111-1111-111111111111")
    eu2 = _make_eu_hub(3, "198.51.100.2", "eu2.example.test", "22222222-2222-2222-2222-222222222222")
    exit1 = _make_exit_node(4, "203.0.113.1", "exit1.example.test", "44444444-4444-4444-4444-444444444444")
    servers = [ru_hub, eu1, eu2, exit1]

    pushed_urls: list[str] = []

    class _MockNodeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

        async def update_node_links(self, api_url: str, api_key: str, payload: dict):
            pushed_urls.append(api_url)
            return True, {"status": "ok"}, None

    with patch.object(topology_sync_service, "XrayNodeClient", _MockNodeClient):
        # 1) Full push populates cache for all 4 nodes
        res1 = await topology_sync_service.push_v2_topology_links(servers, only_changed=False)
        assert set(res1.keys()) == {1, 2, 3, 4}
        assert len(pushed_urls) == 4

        # 2) Identical state with only_changed=True pushes to 0 nodes
        pushed_urls.clear()
        res2 = await topology_sync_service.push_v2_topology_links(servers, only_changed=True)
        assert res2 == {}
        assert pushed_urls == []

        # 3) Blocking eu1 on ru_hub only changes ru_hub's payload -> only ru_hub (id=1) is pushed
        ru_hub.extra_data = dict(ru_hub.extra_data or {}, blocked_eu_ids=[2])
        res3 = await topology_sync_service.push_v2_topology_links(servers, only_changed=True)
        assert res3 == {1: True}
        assert pushed_urls == ["https://ru1.example.test:8444"]

        # 4) Epoch change on eu1 forces push only to eu1
        pushed_urls.clear()
        eu1.xray_instance_epoch = "epoch-eu-restarted"
        res4 = await topology_sync_service.push_v2_topology_links(servers, only_changed=True)
        assert res4 == {2: True}
        assert pushed_urls == ["https://eu1.example.test:8444"]
