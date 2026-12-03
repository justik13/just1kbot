"""Unit tests for EU hub auto-discovered relay_port metadata, topology links, and monitor trigger."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from config.enums import ServerHealthState, ServerLifecycleStatus
from database.models import Server
from database.repositories.servers_repo import merge_v2_extra_data
from services.topology_sync_service import _resolve_eu_relay_port, build_v2_topology_links
from services.workers import node_monitor


def _make_ru_hub(server_id: int = 10, blocked_eu_ids: list[int] | None = None) -> Server:
    extra = {
        "role": "ru_hub",
        "ip": f"10.0.0.{server_id}",
        "domain": f"ru{server_id}.example.test",
        "xray_api_url": f"https://ru{server_id}.example.test:8444",
    }
    if blocked_eu_ids is not None:
        extra["blocked_eu_ids"] = blocked_eu_ids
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
        xray_instance_epoch="epoch-ru",
        extra_data=extra,
    )


def _make_eu_hub(
    server_id: int,
    ip: str,
    domain: str,
    bridge_uuid: str,
    *,
    relay_port: int | None = None,
) -> Server:
    extra: dict = {
        "role": "eu_hub",
        "ip": ip,
        "domain": domain,
        "bridge_uuid": bridge_uuid,
        "xray_api_url": f"https://{domain}:8444",
    }
    if relay_port is not None:
        extra["relay_port"] = relay_port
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
        extra_data=extra,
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


def test_merge_v2_extra_data_relay_port_validation():
    merged = merge_v2_extra_data({"role": "eu_hub"}, status_data={"role": "eu_hub", "relay_port": 8443})
    assert merged["relay_port"] == 8443

    # String port from health_data is normalized to int
    merged_str = merge_v2_extra_data({"role": "eu_hub"}, health_data={"role": "eu_hub", "relay_port": "8443"})
    assert merged_str["relay_port"] == 8443

    # status_data takes precedence over health_data
    merged_pref = merge_v2_extra_data(
        {"role": "eu_hub"},
        status_data={"role": "eu_hub", "relay_port": 8443},
        health_data={"role": "eu_hub", "relay_port": 443},
    )
    assert merged_pref["relay_port"] == 8443

    # Invalid values are ignored and do not clobber existing valid relay_port
    for bad in (0, -1, 65536, "not-a-port", True, False, None):
        res = merge_v2_extra_data({"role": "eu_hub", "relay_port": 8443}, health_data={"relay_port": bad})
        assert res["relay_port"] == 8443

    assert _resolve_eu_relay_port({"relay_port": 8443}) == 8443
    assert _resolve_eu_relay_port({"relay_port": "8443"}) == 8443
    assert _resolve_eu_relay_port({"relay_port": True}) == 443
    assert _resolve_eu_relay_port({"relay_port": 70000}) == 443
    assert _resolve_eu_relay_port({}) == 443
    assert _resolve_eu_relay_port(None) == 443


def test_build_v2_topology_links_mixed_eu_relay_ports():
    ru_hub = _make_ru_hub(10)
    eu25 = _make_eu_hub(25, "198.51.100.25", "eu25.example.test", "11111111-1111-1111-1111-111111111125")
    eu30 = _make_eu_hub(
        30, "198.51.100.30", "eu30.example.test", "22222222-2222-2222-2222-222222222230", relay_port=8443
    )
    exit1 = _make_exit_node(40, "203.0.113.40", "exit40.example.test", "33333333-3333-3333-3333-333333333340", "de")

    payloads = build_v2_topology_links([ru_hub, eu25, eu30, exit1])
    rh_payload = payloads[10]

    std_by_ip = {b["ip"]: b for b in rh_payload["standard"]["bridges"]}
    bi_by_ip = {b["ip"]: b for b in rh_payload["bi"]["bridges"]}
    assert std_by_ip["198.51.100.25"]["port"] == 443
    assert std_by_ip["198.51.100.30"]["port"] == 8443
    assert bi_by_ip["198.51.100.25"]["port"] == 443
    assert bi_by_ip["198.51.100.30"]["port"] == 8443

    # EU -> exit_node remains port 443
    assert payloads[30]["exit_nodes"][0]["port"] == 443

    # When eu30 is blocked on ru_hub, probe_bridges carries relay_port 8443
    ru_hub_blocked = _make_ru_hub(10, blocked_eu_ids=[30])
    payloads_blocked = build_v2_topology_links([ru_hub_blocked, eu25, eu30, exit1])
    rh_blocked = payloads_blocked[10]
    assert len(rh_blocked["standard"]["bridges"]) == 1
    assert rh_blocked["standard"]["bridges"][0]["ip"] == "198.51.100.25"
    assert rh_blocked["standard"]["bridges"][0]["port"] == 443
    assert len(rh_blocked["probe_bridges"]) == 1
    assert rh_blocked["probe_bridges"][0]["ip"] == "198.51.100.30"
    assert rh_blocked["probe_bridges"][0]["port"] == 8443


@contextlib.asynccontextmanager
async def _dummy_session_scope():
    yield AsyncMock()


@pytest.mark.asyncio
async def test_node_monitor_triggers_topology_sync_on_eu_hub_relay_port_change():
    node_monitor._monitor_states.clear()
    eu30 = _make_eu_hub(
        30, "198.51.100.30", "eu30.example.test", "22222222-2222-2222-2222-222222222230", relay_port=443
    )

    class _FakeHealthClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

        async def check_health(self, api_url: str, api_key: str):
            return True, "epoch-eu", {
                "status": "ok",
                "xray_running": True,
                "grpc_ok": True,
                "role": "eu_hub",
                "relay_port": 8443,
                "boot_id": "b1",
                "starttime": 100,
            }

    topo_sync_mock = AsyncMock()
    with (
        patch.object(node_monitor, "session_scope", _dummy_session_scope),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=[eu30])),
        patch("services.xray_node_client.XrayNodeClient", _FakeHealthClient),
        patch.object(
            node_monitor,
            "update_server_xray_epoch_cas",
            new=AsyncMock(return_value=(True, eu30)),
        ),
        patch.object(
            node_monitor,
            "update_server_health_snapshot",
            new=AsyncMock(return_value=(eu30, True)),
        ),
        patch.object(node_monitor, "_run_topology_sync_with_retry_tracking", topo_sync_mock),
        patch("services.topology_sync_service.is_topology_retry_pending", return_value=False),
    ):
        await node_monitor.check_node_resources_and_alerts(SimpleNamespace())

    assert eu30.extra_data["relay_port"] == 8443
    topo_sync_mock.assert_awaited_once_with("monitor_cycle", only_changed=True)

    # Subsequent cycle with unchanged relay_port=8443 must NOT trigger topology sync
    topo_sync_mock.reset_mock()
    with (
        patch.object(node_monitor, "session_scope", _dummy_session_scope),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=[eu30])),
        patch("services.xray_node_client.XrayNodeClient", _FakeHealthClient),
        patch.object(
            node_monitor,
            "update_server_xray_epoch_cas",
            new=AsyncMock(return_value=(True, eu30)),
        ),
        patch.object(
            node_monitor,
            "update_server_health_snapshot",
            new=AsyncMock(return_value=(eu30, True)),
        ),
        patch.object(node_monitor, "_run_topology_sync_with_retry_tracking", topo_sync_mock),
        patch("services.topology_sync_service.is_topology_retry_pending", return_value=False),
    ):
        await node_monitor.check_node_resources_and_alerts(SimpleNamespace())

    topo_sync_mock.assert_not_awaited()
