"""Unit tests for EU hub auto-discovered relay_port metadata, topology links, and monitor trigger."""

from __future__ import annotations

import contextlib
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config.enums import ServerHealthState, ServerLifecycleStatus
from database.models import Server
from database.repositories.servers_repo import (
    merge_v2_extra_data,
    normalize_bridge_fp,
    normalize_bridge_transport,
    normalize_bridge_xhttp_path,
    resolve_effective_eu_bridge_config,
)
from services.topology_sync_service import _resolve_eu_relay_port, build_v2_topology_links
from services.workers import node_monitor


@pytest.fixture(autouse=True)
def _stub_dynamic_trusted_proxies_dns(monkeypatch: pytest.MonkeyPatch):
    """Avoid real socket.getaddrinfo lookups for *.example.test during unit tests."""
    monkeypatch.setattr(
        "utils.http_rate_limiter.refresh_dynamic_trusted_proxies",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "services.server_status_service.reconcile_server_incidents",
        AsyncMock(return_value=(0, 0)),
    )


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


@pytest.mark.asyncio
async def test_relay_port_change_clears_ru_hub_block_and_cooldown_state():
    node_monitor._monitor_states.clear()
    ru_hub = _make_ru_hub(10, blocked_eu_ids=[25, 30])
    ru_hub.extra_data["bridge_health_state"] = {
        "25": {"blocked": True, "unblock_not_before": 9999999.0},
        "30": {"blocked": True, "unblock_not_before": 9999999.0, "flap_count": 2},
    }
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
            if "eu30" in api_url:
                return True, "epoch-eu", {
                    "status": "ok",
                    "xray_running": True,
                    "grpc_ok": True,
                    "role": "eu_hub",
                    "relay_port": 8443,
                    "boot_id": "b1",
                    "starttime": 100,
                }
            return True, "epoch-ru", {
                "status": "ok",
                "xray_running": True,
                "grpc_ok": True,
                "role": "ru_hub",
                "boot_id": "b2",
                "starttime": 200,
            }

    async def _fake_get_by_id(_session, sid: int, for_update: bool = False):
        return {10: ru_hub, 30: eu30}.get(sid)

    async def _fake_update_server(_session, srv: Server, **kwargs):
        if "extra_data" in kwargs:
            srv.extra_data = kwargs["extra_data"]
        return srv

    topo_sync_mock = AsyncMock()
    with (
        patch.object(node_monitor, "session_scope", _dummy_session_scope),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=[eu30, ru_hub])),
        patch.object(node_monitor, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch("services.xray_node_client.XrayNodeClient", _FakeHealthClient),
        patch.object(
            node_monitor,
            "update_server_xray_epoch_cas",
            new=AsyncMock(side_effect=lambda _s, sid, **kw: (True, {10: ru_hub, 30: eu30}[sid])),
        ),
        patch.object(
            node_monitor,
            "update_server_health_snapshot",
            new=AsyncMock(side_effect=lambda _s, sid, **kw: ({10: ru_hub, 30: eu30}[sid], True)),
        ),
        patch.object(node_monitor, "_run_topology_sync_with_retry_tracking", topo_sync_mock),
        patch("services.topology_sync_service.is_topology_retry_pending", return_value=False),
    ):
        await node_monitor.check_node_resources_and_alerts(SimpleNamespace())

    assert eu30.extra_data["relay_port"] == 8443
    assert ru_hub.extra_data["blocked_eu_ids"] == [25]
    assert "30" not in ru_hub.extra_data["bridge_health_state"]
    assert "25" in ru_hub.extra_data["bridge_health_state"]
    topo_sync_mock.assert_awaited_once_with("monitor_cycle", only_changed=True)


@pytest.mark.asyncio
async def test_toggle_node_enable_eu_hub_refreshes_relay_port_and_clears_block_before_sync():
    from services import admin_nodes_service

    eu30 = _make_eu_hub(
        30, "198.51.100.30", "eu30.example.test", "22222222-2222-2222-2222-222222222230", relay_port=443
    )
    eu30.is_active = False
    eu30.health_state = ServerHealthState.MANUAL_DISABLED

    ru_hub = _make_ru_hub(10, blocked_eu_ids=[30])
    ru_hub.extra_data["bridge_health_state"] = {
        "30": {"blocked": True, "unblock_not_before": 9999999.0},
    }

    events: list[str] = []
    queued_tasks: list = []

    async def _fake_get_by_id(_session, sid: int, for_update: bool = False):
        return {10: ru_hub, 30: eu30}.get(sid)

    async def _fake_update_server(_session, srv: Server, **kwargs):
        for k, v in kwargs.items():
            setattr(srv, k, v)
        if "extra_data" in kwargs:
            events.append(f"update_extra:{srv.id}:{kwargs['extra_data'].get('relay_port')}")
        return srv

    class _StatusOkClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

        async def get_node_status(self, api_url: str, api_key: str, timeout: float | None = None):
            events.append("get_node_status")
            return True, {"role": "eu_hub", "relay_port": 8443}, None

    async def _fake_topo_sync():
        events.append(f"topo_sync:port={eu30.extra_data.get('relay_port')}:blocked={ru_hub.extra_data.get('blocked_eu_ids')}")
        return {10: True, 30: True}

    with (
        patch.object(admin_nodes_service, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(admin_nodes_service, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch.object(admin_nodes_service, "queue_post_commit_task", side_effect=lambda _s, fn: queued_tasks.append(fn)),
        patch.object(admin_nodes_service.AuditService, "log_action", new=AsyncMock()),
        patch.object(admin_nodes_service, "serialize_server_node", return_value={"id": 30, "is_active": True}),
    ):
        await admin_nodes_service.toggle_node(AsyncMock(), admin_id=1, server_id=30, is_active=True)

    assert len(queued_tasks) == 1

    with (
        patch.object(admin_nodes_service, "XrayNodeClient", _StatusOkClient),
        patch.object(admin_nodes_service, "session_scope", _dummy_session_scope),
        patch.object(admin_nodes_service, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(admin_nodes_service, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=[eu30, ru_hub])),
        patch.object(node_monitor, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch("services.topology_sync_service.sync_v2_topology_to_nodes_nonblocking", new=AsyncMock(side_effect=_fake_topo_sync)),
    ):
        await queued_tasks[0]()

    assert eu30.extra_data["relay_port"] == 8443
    assert "blocked_eu_ids" not in ru_hub.extra_data
    assert "bridge_health_state" not in ru_hub.extra_data
    assert events[0] == "get_node_status"
    assert events[-1] == "topo_sync:port=8443:blocked=None"

    # Graceful degradation when /v1/node/status times out: block state still cleared & topology sync still runs
    ru_hub.extra_data["blocked_eu_ids"] = [30]
    ru_hub.extra_data["bridge_health_state"] = {"30": {"blocked": True}}
    topo_sync_fallback = AsyncMock(return_value={10: True})

    class _StatusFailClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

        async def get_node_status(self, api_url: str, api_key: str, timeout: float | None = None):
            raise TimeoutError("node unreachable")

    with (
        patch.object(admin_nodes_service, "XrayNodeClient", _StatusFailClient),
        patch.object(admin_nodes_service, "session_scope", _dummy_session_scope),
        patch.object(admin_nodes_service, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(admin_nodes_service, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=[eu30, ru_hub])),
        patch.object(node_monitor, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch("services.topology_sync_service.sync_v2_topology_to_nodes_nonblocking", topo_sync_fallback),
    ):
        await queued_tasks[0]()

    assert "blocked_eu_ids" not in ru_hub.extra_data
    assert "bridge_health_state" not in ru_hub.extra_data
    topo_sync_fallback.assert_awaited_once()


def test_bridge_transport_and_fp_normalization_and_cleanup():
    assert normalize_bridge_transport(" XHTTP ") == "xhttp"
    assert normalize_bridge_transport("vision") == "vision"
    assert normalize_bridge_transport("grpc") is None
    assert normalize_bridge_fp(" Firefox ") == "firefox"
    assert normalize_bridge_fp("chrome") == "chrome"
    assert normalize_bridge_fp("safari") is None

    assert normalize_bridge_xhttp_path(" /assets_abcd1234/ ") == "/assets_abcd1234"
    assert normalize_bridge_xhttp_path("") is None
    assert normalize_bridge_xhttp_path("/sub/test") is None
    assert normalize_bridge_xhttp_path("/a" * 65) is None  # len > 128

    # Switching xhttp -> vision with empty path clears stale bridge_xhttp_path
    switched = merge_v2_extra_data(
        {
            "role": "eu_hub",
            "bridge_transport": "xhttp",
            "bridge_xhttp_path": "/assets_12345678",
            "bridge_fp": "firefox",
        },
        health_data={
            "role": "eu_hub",
            "xray_running": True,
            "bridge_transport": "vision",
            "bridge_xhttp_path": "",
            "bridge_fp": "chrome",
        },
    )
    assert switched["bridge_transport"] == "vision"
    assert "bridge_xhttp_path" not in switched
    assert switched["bridge_fp"] == "chrome"

    # Rollback to older eu_hub (omitting new keys in telemetry) clears all 3 keys
    rolled_back = merge_v2_extra_data(
        {
            "role": "eu_hub",
            "bridge_transport": "xhttp",
            "bridge_xhttp_path": "/assets_12345678",
            "bridge_fp": "firefox",
        },
        health_data={"role": "eu_hub", "xray_running": True, "relay_port": 443},
    )
    assert "bridge_transport" not in rolled_back
    assert "bridge_xhttp_path" not in rolled_back
    assert "bridge_fp" not in rolled_back

    # _build_v2_extra_patch + apply_v2_extra_patch also remove rolled-back keys
    base = {
        "role": "eu_hub",
        "relay_port": 443,
        "bridge_transport": "xhttp",
        "bridge_xhttp_path": "/assets_12345678",
        "bridge_fp": "firefox",
    }
    patch_dict = node_monitor._build_v2_extra_patch(
        base, None, {"role": "eu_hub", "xray_running": True, "relay_port": 443}
    )
    assert patch_dict["bridge_transport"] is None
    assert patch_dict["bridge_xhttp_path"] is None
    assert patch_dict["bridge_fp"] is None
    applied = node_monitor.apply_v2_extra_patch(base, patch_dict)
    assert "bridge_transport" not in applied
    assert "bridge_xhttp_path" not in applied
    assert "bridge_fp" not in applied

    # Fail-safe effective config when xhttp has no valid path
    assert resolve_effective_eu_bridge_config(
        {"relay_port": 8443, "bridge_transport": "xhttp", "bridge_fp": "firefox"}
    ) == (8443, "vision", None, "firefox")


def test_build_v2_topology_links_bridge_transport_and_fp():
    ru_hub = _make_ru_hub(10, blocked_eu_ids=[30])
    eu_default = _make_eu_hub(25, "198.51.100.25", "eu25.example.test", "11111111-1111-1111-1111-111111111125")
    eu_xhttp = _make_eu_hub(30, "198.51.100.30", "eu30.example.test", "22222222-2222-2222-2222-222222222230")
    eu_xhttp.extra_data["bridge_transport"] = "xhttp"
    eu_xhttp.extra_data["bridge_xhttp_path"] = "/assets_abcd1234/"
    eu_xhttp.extra_data["bridge_fp"] = "firefox"
    eu_broken_xhttp = _make_eu_hub(
        35, "198.51.100.35", "eu35.example.test", "44444444-4444-4444-4444-444444444435"
    )
    eu_broken_xhttp.extra_data["bridge_transport"] = "xhttp"  # missing path -> fail-safe vision
    exit1 = _make_exit_node(40, "203.0.113.40", "exit40.example.test", "33333333-3333-3333-3333-333333333340", "de")

    payloads = build_v2_topology_links([ru_hub, eu_default, eu_xhttp, eu_broken_xhttp, exit1])
    rh = payloads[10]

    std_by_ip = {b["ip"]: b for b in rh["standard"]["bridges"]}
    assert "transport" not in std_by_ip["198.51.100.25"]
    assert "fp" not in std_by_ip["198.51.100.25"]
    assert "transport" not in std_by_ip["198.51.100.35"]  # fail-safe to vision

    probe = rh["probe_bridges"][0]
    assert probe["ip"] == "198.51.100.30"
    assert probe["transport"] == "xhttp"
    assert probe["xhttp_path"] == "/assets_abcd1234"
    assert probe["fp"] == "firefox"

    # EU -> exit_node remains unmasked (no transport/xhttp_path/fp)
    assert "transport" not in payloads[30]["exit_nodes"][0]
    assert "fp" not in payloads[30]["exit_nodes"][0]


@pytest.mark.asyncio
async def test_admin_refresh_nodes_triggers_topology_sync_and_clears_block_on_eu_bridge_change():
    from services import admin_nodes_service

    ru_hub = _make_ru_hub(10, blocked_eu_ids=[30])
    ru_hub.extra_data["bridge_health_state"] = {"30": {"blocked": True, "unblock_not_before": 9999999.0}}
    eu30 = _make_eu_hub(30, "198.51.100.30", "eu30.example.test", "22222222-2222-2222-2222-222222222230")

    class _RefreshClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

        async def check_health(self, api_url: str, api_key: str):
            if "eu30" in api_url:
                return True, "epoch-eu", {
                    "status": "ok",
                    "xray_running": True,
                    "grpc_ok": True,
                    "role": "eu_hub",
                    "relay_port": 443,
                    "bridge_transport": "xhttp",
                    "bridge_xhttp_path": "/assets_99887766",
                    "bridge_fp": "firefox",
                }
            return True, "epoch-ru", {
                "status": "ok",
                "xray_running": True,
                "grpc_ok": True,
                "role": "ru_hub",
            }

    async def _fake_get_by_id(_session, sid: int, for_update: bool = False):
        return {10: ru_hub, 30: eu30}.get(sid)

    async def _fake_update_server(_session, srv: Server, **kwargs):
        for k, v in kwargs.items():
            setattr(srv, k, v)
        return srv

    topo_sync_mock = AsyncMock(return_value={10: True, 30: True})
    with (
        patch.object(admin_nodes_service, "session_scope", _dummy_session_scope),
        patch.object(admin_nodes_service, "get_all_servers", new=AsyncMock(return_value=[ru_hub, eu30])),
        patch.object(admin_nodes_service, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(admin_nodes_service, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch.object(admin_nodes_service, "is_safe_url", new=AsyncMock(return_value=True)),
        patch.object(admin_nodes_service, "XrayNodeClient", _RefreshClient),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=[ru_hub, eu30])),
        patch.object(node_monitor, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch("services.topology_sync_service.sync_v2_topology_to_nodes_nonblocking", topo_sync_mock),
    ):
        res = await admin_nodes_service._execute_refresh_nodes()

    assert eu30.extra_data["bridge_transport"] == "xhttp"
    assert eu30.extra_data["bridge_xhttp_path"] == "/assets_99887766"
    assert eu30.extra_data["bridge_fp"] == "firefox"
    assert "blocked_eu_ids" not in ru_hub.extra_data
    topo_sync_mock.assert_awaited_once_with(only_changed=True)

    # serialize_server_node returns effective fail-safe 'vision' if path is missing
    broken_eu = _make_eu_hub(31, "198.51.100.31", "eu31.example.test", "55555555-5555-5555-5555-555555555531")
    broken_eu.extra_data["bridge_transport"] = "xhttp"
    serialized = admin_nodes_service.serialize_server_node(broken_eu)
    assert serialized["bridge_transport"] == "vision"
    assert len(res["nodes"]) == 2


@pytest.mark.asyncio
async def test_node_monitor_eu_bridge_change_syncs_before_ru_hub_and_skips_stale_probe():
    node_monitor._monitor_states.clear()
    ru_hub = _make_ru_hub(10, blocked_eu_ids=[30])
    ru_hub.extra_data["bridge_health_state"] = {"30": {"blocked": True, "fails": 2}}
    eu30 = _make_eu_hub(30, "198.51.100.30", "eu30.example.test", "22222222-2222-2222-2222-222222222230")

    events: list[str] = []

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

        async def check_health(self, api_url: str, api_key: str):
            if "eu30" in api_url:
                events.append("check_eu30")
                return True, "epoch-eu", {
                    "status": "ok",
                    "xray_running": True,
                    "grpc_ok": True,
                    "role": "eu_hub",
                    "relay_port": 443,
                    "bridge_transport": "xhttp",
                    "bridge_xhttp_path": "/assets_12345678",
                    "bridge_fp": "firefox",
                }
            events.append("check_ru10")
            return True, "epoch-ru", {
                "status": "ok",
                "xray_running": True,
                "grpc_ok": True,
                "role": "ru_hub",
                "bridge_health": {
                    "198.51.100.30": {
                        "ok": False,
                        "error": "stale vision probe",
                        "checked_at": 1000.0,
                    }
                },
            }

    async def _fake_get_by_id(_session, sid: int, for_update: bool = False):
        return {10: ru_hub, 30: eu30}.get(sid)

    async def _fake_update_server(_session, srv: Server, **kwargs):
        if "extra_data" in kwargs:
            srv.extra_data = kwargs["extra_data"]
        return srv

    async def _fake_topo_sync(reason: str, *, only_changed: bool = False):
        events.append(f"topo_sync:{reason}:{only_changed}")
        return {10: True, 30: True}

    with (
        patch.object(node_monitor, "session_scope", _dummy_session_scope),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=[ru_hub, eu30])),
        patch.object(node_monitor, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch("services.xray_node_client.XrayNodeClient", _FakeClient),
        patch.object(
            node_monitor,
            "update_server_xray_epoch_cas",
            new=AsyncMock(side_effect=lambda _s, sid, **kw: (True, {10: ru_hub, 30: eu30}[sid])),
        ),
        patch.object(
            node_monitor,
            "update_server_health_snapshot",
            new=AsyncMock(side_effect=lambda _s, sid, **kw: ({10: ru_hub, 30: eu30}[sid], True)),
        ),
        patch.object(node_monitor, "_run_topology_sync_with_retry_tracking", side_effect=_fake_topo_sync),
        patch("services.topology_sync_service.is_topology_retry_pending", return_value=False),
    ):
        await node_monitor.check_node_resources_and_alerts(SimpleNamespace())

    assert events == ["check_eu30", "topo_sync:monitor_cycle:True", "check_ru10"]
    assert "blocked_eu_ids" not in ru_hub.extra_data
    assert "30" not in (ru_hub.extra_data.get("bridge_health_state") or {})


@pytest.mark.asyncio
async def test_node_monitor_last_apply_failure_invalidates_hash_once_per_failure():
    from services import topology_sync_service

    node_monitor._monitor_states.clear()
    ru_hub = _make_ru_hub(10)
    topology_sync_service._last_pushed_payload_hashes[10] = ("epoch-ru", "abc123")

    last_apply_payload = {"ok": False, "ts": 555, "error": "nginx_test_failed"}

    class _FailApplyClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

        async def check_health(self, api_url: str, api_key: str):
            return True, "epoch-ru", {
                "status": "ok",
                "xray_running": True,
                "grpc_ok": True,
                "role": "ru_hub",
                "last_apply": dict(last_apply_payload),
            }

    async def _fake_get_by_id(_session, sid: int, for_update: bool = False):
        return ru_hub if sid == 10 else None

    async def _fake_update_server(_session, srv: Server, **kwargs):
        if "extra_data" in kwargs:
            srv.extra_data = kwargs["extra_data"]
        return srv

    topo_sync_mock = AsyncMock()
    with (
        patch.object(node_monitor, "session_scope", _dummy_session_scope),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=[ru_hub])),
        patch.object(node_monitor, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch.object(node_monitor, "_send_admin_alert_msg", new=AsyncMock(return_value=True)),
        patch("services.xray_node_client.XrayNodeClient", _FailApplyClient),
        patch.object(
            node_monitor,
            "update_server_xray_epoch_cas",
            new=AsyncMock(return_value=(True, ru_hub)),
        ),
        patch.object(
            node_monitor,
            "update_server_health_snapshot",
            new=AsyncMock(return_value=(ru_hub, True)),
        ),
        patch.object(node_monitor, "_run_topology_sync_with_retry_tracking", topo_sync_mock),
        patch("services.topology_sync_service.is_topology_retry_pending", return_value=False),
    ):
        # Cycle 1: new failure -> invalidates hash and triggers 1 topology sync retry
        await node_monitor.check_node_resources_and_alerts(SimpleNamespace())
        assert 10 not in topology_sync_service._last_pushed_payload_hashes
        assert ru_hub.extra_data["last_apply_retried"] is True
        topo_sync_mock.assert_awaited_once_with("monitor_cycle", only_changed=True)

        # Cycle 2: repeat apply failure with new ts -> no repeat invalidation/sync storm
        topo_sync_mock.reset_mock()
        last_apply_payload["ts"] = 556
        topology_sync_service._last_pushed_payload_hashes[10] = ("epoch-ru", "abc123")
        await node_monitor.check_node_resources_and_alerts(SimpleNamespace())
        assert 10 in topology_sync_service._last_pushed_payload_hashes
        topo_sync_mock.assert_not_awaited()

        # Cycle 3: recovery -> clears last_apply_retried
        last_apply_payload.clear()
        last_apply_payload.update({"ok": True, "ts": 557})
        await node_monitor.check_node_resources_and_alerts(SimpleNamespace())
        assert "last_apply_retried" not in ru_hub.extra_data


@pytest.mark.asyncio
async def test_node_monitor_cas_fallback_updates_bridge_and_syncs_topology():
    node_monitor._monitor_states.clear()
    eu30 = _make_eu_hub(
        30, "198.51.100.30", "eu30.example.test", "22222222-2222-2222-2222-222222222230", relay_port=443
    )
    eu30.xray_instance_boot_id = "boot-a"
    eu30.xray_instance_starttime = 100
    ru_hub = _make_ru_hub(10, blocked_eu_ids=[30])
    ru_hub.extra_data["bridge_health_state"] = {"30": {"fails": 3}}

    class _FakeHealthClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

        async def check_health(self, api_url: str, api_key: str):
            if "ru10" in api_url:
                return True, "epoch-ru", {"status": "ok", "xray_running": True, "grpc_ok": True, "role": "ru_hub"}
            return True, "epoch-eu-new", {
                "status": "ok",
                "xray_running": True,
                "grpc_ok": True,
                "role": "eu_hub",
                "domain": "eu30.example.test",
                "relay_port": 443,
                "bridge_transport": "xhttp",
                "bridge_xhttp_path": "/assets_cas1234",
                "bridge_fp": "chrome",
            }

    async def _fake_health_snapshot(_session, server_id: int, **_kwargs):
        if server_id == 10:
            return ru_hub, True
        if server_id != 30:
            return None, False
        patched = merge_v2_extra_data(
            eu30.extra_data,
            {
                "bridge_transport": "xhttp",
                "bridge_xhttp_path": "/assets_cas1234",
                "bridge_fp": "chrome",
            },
        )
        db_copy = Server(
            id=eu30.id,
            name=eu30.name,
            role=eu30.role,
            capabilities=eu30.capabilities,
            api_url=eu30.api_url,
            api_key=eu30.api_key,
            health_state=eu30.health_state,
            is_active=True,
            extra_data=patched,
        )
        return db_copy, True

    async def _fake_get_by_id(_session, sid: int, for_update: bool = False):
        return {10: ru_hub, 30: eu30}.get(sid)

    async def _fake_update_server(_session, srv: Server, **kwargs):
        if "extra_data" in kwargs:
            srv.extra_data = kwargs["extra_data"]
        return srv

    topo_sync_mock = AsyncMock()
    with (
        patch.object(node_monitor, "session_scope", _dummy_session_scope),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=[eu30, ru_hub])),
        patch.object(node_monitor, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch("services.xray_node_client.XrayNodeClient", _FakeHealthClient),
        patch.object(
            node_monitor,
            "update_server_xray_epoch_cas",
            new=AsyncMock(return_value=(False, None)),
        ),
        patch.object(
            node_monitor,
            "update_server_health_snapshot",
            new=AsyncMock(side_effect=_fake_health_snapshot),
        ),
        patch.object(node_monitor, "_run_topology_sync_with_retry_tracking", topo_sync_mock),
        patch("services.topology_sync_service.is_topology_retry_pending", return_value=False),
    ):
        await node_monitor.check_node_resources_and_alerts(SimpleNamespace())

    topo_sync_mock.assert_awaited_once_with("monitor_cycle", only_changed=True)
    assert "blocked_eu_ids" not in ru_hub.extra_data
    assert "30" not in (ru_hub.extra_data.get("bridge_health_state") or {})


@pytest.mark.asyncio
async def test_node_monitor_and_real_topology_sync_e2e_hash_and_invalidation():
    from services import topology_sync_service

    node_monitor._monitor_states.clear()
    topology_sync_service.clear_topology_push_cache()
    ru_hub = _make_ru_hub(10)
    eu30 = _make_eu_hub(
        30, "198.51.100.30", "eu30.example.test", "22222222-2222-2222-2222-222222222230", relay_port=8443
    )
    eu30.extra_data.update({
        "bridge_transport": "xhttp",
        "bridge_xhttp_path": "/assets_e2e99",
        "bridge_fp": "firefox",
    })
    exit50 = _make_exit_node(50, "203.0.113.50", "exit50.example.test", "55555555-5555-5555-5555-555555555550")
    servers = [ru_hub, eu30, exit50]

    ru_last_apply: dict = {"ok": True, "ts": 100}
    pushed_calls: list[tuple[str, dict]] = []

    class _FakeE2EClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

        async def check_health(self, api_url: str, api_key: str):
            if "ru10" in api_url:
                return True, "epoch-ru", {
                    "status": "ok",
                    "xray_running": True,
                    "grpc_ok": True,
                    "role": "ru_hub",
                    "last_apply": dict(ru_last_apply),
                }
            if "eu30" in api_url:
                return True, "epoch-eu", {
                    "status": "ok",
                    "xray_running": True,
                    "grpc_ok": True,
                    "role": "eu_hub",
                    "relay_port": 8443,
                    "bridge_transport": "xhttp",
                    "bridge_xhttp_path": "/assets_e2e99",
                    "bridge_fp": "firefox",
                }
            return True, "epoch-exit", {"status": "ok", "xray_running": True, "grpc_ok": True, "role": "exit_node"}

        async def update_node_links(self, api_url: str, api_key: str, payload: dict):
            pushed_calls.append((api_url, payload))
            return True, {"ok": True}, ""

    by_id = {s.id: s for s in servers}

    async def _fake_get_by_id(_session, sid: int, for_update: bool = False):
        return by_id.get(sid)

    async def _fake_update_server(_session, srv: Server, **kwargs):
        if "extra_data" in kwargs:
            srv.extra_data = kwargs["extra_data"]
        return srv

    with (
        patch("database.connection.session_scope", _dummy_session_scope),
        patch.object(node_monitor, "session_scope", _dummy_session_scope),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=servers)),
        patch.object(topology_sync_service, "get_all_servers", new=AsyncMock(return_value=servers)),
        patch.object(topology_sync_service, "get_system_setting", new=AsyncMock(return_value="/assets_shared1234")),
        patch.object(topology_sync_service, "set_system_setting", new=AsyncMock()),
        patch(
            "services.subscription_ui_config.load_bi_presets_config",
            new=AsyncMock(return_value={"enabled": False, "cards": []}),
        ),
        patch.object(node_monitor, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch.object(node_monitor, "_send_admin_alert_msg", new=AsyncMock(return_value=True)),
        patch("services.xray_node_client.XrayNodeClient", _FakeE2EClient),
        patch.object(topology_sync_service, "XrayNodeClient", _FakeE2EClient),
        patch.object(
            node_monitor,
            "update_server_xray_epoch_cas",
            new=AsyncMock(side_effect=lambda _s, sid, **kw: (True, by_id[sid])),
        ),
        patch.object(
            node_monitor,
            "update_server_health_snapshot",
            new=AsyncMock(side_effect=lambda _s, sid, **kw: (by_id[sid], True)),
        ),
    ):
        # Initial real push -> populates _last_pushed_payload_hashes
        await topology_sync_service.sync_v2_topology_to_nodes_nonblocking(only_changed=True)
        assert len(pushed_calls) == 3  # ru_hub + eu_hub + exit_node
        ru_pushes = [pl for url, pl in pushed_calls if "ru10" in url]
        assert len(ru_pushes) == 1
        assert ru_pushes[0]["bi"]["bridges"][0]["transport"] == "xhttp"
        assert ru_pushes[0]["bi"]["bridges"][0]["xhttp_path"] == "/assets_e2e99"
        assert ru_pushes[0]["bi"]["bridges"][0]["fp"] == "firefox"
        assert 10 in topology_sync_service._last_pushed_payload_hashes
        assert 30 in topology_sync_service._last_pushed_payload_hashes
        assert 50 in topology_sync_service._last_pushed_payload_hashes

        # Monitor cycle with last_apply failure -> invalidates ONLY ru10 hash and re-pushes ONLY ru10
        pushed_calls.clear()
        ru_last_apply.update({"ok": False, "ts": 888, "error": "nginx_fail"})
        await node_monitor.check_node_resources_and_alerts(SimpleNamespace())
        assert len(pushed_calls) == 1
        assert "ru10" in pushed_calls[0][0]
        assert ru_hub.extra_data["last_apply_retried"] is True

        # Second failure cycle -> single-shot flag blocks repeat push
        pushed_calls.clear()
        ru_last_apply.update({"ok": False, "ts": 889, "error": "still_bad"})
        await node_monitor.check_node_resources_and_alerts(SimpleNamespace())
        assert pushed_calls == []


@pytest.mark.asyncio
async def test_admin_nodes_service_refresh_nodes_acquires_lock_and_syncs_eu_changes():
    from services import admin_nodes_service

    ru_hub = _make_ru_hub(10, blocked_eu_ids=[30])
    ru_hub.extra_data["bridge_health_state"] = {"30": {"fails": 2}}
    eu30 = _make_eu_hub(
        30, "198.51.100.30", "eu30.example.test", "22222222-2222-2222-2222-222222222230", relay_port=443
    )
    by_id = {10: ru_hub, 30: eu30}

    class _RefreshClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

        async def check_health(self, api_url: str, api_key: str):
            if "eu30" in api_url:
                return True, "epoch-eu", {
                    "status": "ok",
                    "role": "eu_hub",
                    "bridge_transport": "xhttp",
                    "bridge_xhttp_path": "/assets_adm99",
                    "bridge_fp": "firefox",
                }
            return True, "epoch-ru", {"status": "ok", "role": "ru_hub"}

        async def get_node_status(self, api_url: str, api_key: str):
            return True, {}, ""

    topo_sync = AsyncMock(return_value={10: True, 30: True})
    expected_nodes = [{"id": 10}, {"id": 30}]

    async def _fake_get_by_id(_session, sid: int, for_update: bool = False):
        return by_id.get(sid)

    async def _fake_update_server(_session, srv: Server, **kwargs):
        if "extra_data" in kwargs:
            srv.extra_data = kwargs["extra_data"]
        return srv

    with (
        patch.object(admin_nodes_service, "session_scope", _dummy_session_scope),
        patch.object(admin_nodes_service, "get_all_servers", new=AsyncMock(return_value=[ru_hub, eu30])),
        patch.object(admin_nodes_service, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(admin_nodes_service, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch.object(admin_nodes_service, "list_nodes", new=AsyncMock(return_value=expected_nodes)),
        patch.object(admin_nodes_service, "is_safe_url", new=AsyncMock(return_value=True)),
        patch.object(admin_nodes_service, "XrayNodeClient", _RefreshClient),
        patch.object(node_monitor, "get_all_servers", new=AsyncMock(return_value=[ru_hub, eu30])),
        patch.object(node_monitor, "get_server_by_id", new=AsyncMock(side_effect=_fake_get_by_id)),
        patch.object(node_monitor, "update_server", new=AsyncMock(side_effect=_fake_update_server)),
        patch("services.topology_sync_service.sync_v2_topology_to_nodes_nonblocking", topo_sync),
    ):
        res = await admin_nodes_service.refresh_nodes()

    assert res["nodes"] == expected_nodes
    assert res["probe"]["probed_count"] == 2
    assert res["probe"]["succeeded_count"] == 2
    assert "blocked_eu_ids" not in ru_hub.extra_data
    assert eu30.extra_data["bridge_transport"] == "xhttp"
    assert eu30.extra_data["bridge_xhttp_path"] == "/assets_adm99"
    topo_sync.assert_awaited_once_with(only_changed=True)


async def _open_live_pg_sessionmaker():
    url = (os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL") or "").strip()
    is_ci = os.getenv("CI_TEST_MODE", "").strip().lower() == "true"
    if not url.startswith("postgresql+asyncpg://"):
        if is_ci:
            pytest.fail(f"Expected postgresql+asyncpg URL in CI_TEST_MODE, got {url!r}")
        pytest.skip("PostgreSQL TEST_DATABASE_URL not configured")
    engine = create_async_engine(url, future=True)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        await engine.dispose()
        if is_ci:
            pytest.fail(f"PostgreSQL must be reachable in CI_TEST_MODE: {exc}")
        pytest.skip(f"PostgreSQL unavailable locally: {exc}")
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_live_postgres_server_repo_bridge_persistence_cas_and_block_clear():
    from database.repositories.servers_repo import (
        update_server,
        update_server_health_snapshot,
        update_server_xray_epoch_cas,
    )

    engine, sm = await _open_live_pg_sessionmaker()
    tag = uuid.uuid4().hex[:8]
    created_ids: list[int] = []
    try:
        async with sm() as session:
            eu = Server(
                name=f"test-pg-eu-{tag}",
                role="eu_hub",
                api_url=f"https://pg-eu-{tag}.example.test:8444",
                api_key="test-key",
                is_active=True,
                health_state=ServerHealthState.ONLINE,
                lifecycle_status=ServerLifecycleStatus.ACTIVE,
                xray_instance_epoch="ep-pg-1",
                xray_instance_boot_id="boot-pg-1",
                xray_instance_starttime=100,
                extra_data={
                    "role": "eu_hub",
                    "domain": f"pg-eu-{tag}.example.test",
                    "relay_port": 443,
                    "bridge_transport": "vision",
                    "bridge_fp": "hellochrome_155",
                },
            )
            session.add(eu)
            await session.flush()
            created_ids.append(eu.id)

            ru = Server(
                name=f"test-pg-ru-{tag}",
                role="ru_hub",
                api_url=f"https://pg-ru-{tag}.example.test:8444",
                api_key="test-key",
                is_active=True,
                health_state=ServerHealthState.ONLINE,
                lifecycle_status=ServerLifecycleStatus.ACTIVE,
                extra_data={
                    "role": "ru_hub",
                    "blocked_eu_ids": [eu.id],
                    "bridge_health_state": {str(eu.id): {"fails": 3}},
                },
            )
            session.add(ru)
            await session.flush()
            created_ids.append(ru.id)
            eu_id, ru_id = eu.id, ru.id
            await session.commit()

        # Verify JSONB patch + flag_modified persistence in PostgreSQL
        async with sm() as session:
            eu_db = (await session.execute(select(Server).where(Server.id == eu_id))).scalar_one()
            patch_xhttp = node_monitor._build_v2_extra_patch(
                eu_db.extra_data,
                None,
                {"bridge_transport": "xhttp", "bridge_xhttp_path": "/assets_pg1", "bridge_fp": "firefox"},
            )
            next_extra = node_monitor.apply_v2_extra_patch(eu_db.extra_data, patch_xhttp)
            await update_server(session, eu_db, extra_data=next_extra)
            await session.commit()

        async with sm() as session:
            eu_db = (await session.execute(select(Server).where(Server.id == eu_id))).scalar_one()
            assert eu_db.extra_data["bridge_transport"] == "xhttp"
            assert eu_db.extra_data["bridge_xhttp_path"] == "/assets_pg1"
            assert eu_db.extra_data["bridge_fp"] == "firefox"

            # Revert to vision with empty path -> bridge_xhttp_path popped in JSONB
            patch_vision = node_monitor._build_v2_extra_patch(
                eu_db.extra_data,
                None,
                {"bridge_transport": "vision", "bridge_xhttp_path": ""},
            )
            next_extra2 = node_monitor.apply_v2_extra_patch(eu_db.extra_data, patch_vision)
            await update_server(session, eu_db, extra_data=next_extra2)
            await session.commit()

        async with sm() as session:
            eu_db = (await session.execute(select(Server).where(Server.id == eu_id))).scalar_one()
            assert eu_db.extra_data["bridge_transport"] == "vision"
            assert "bridge_xhttp_path" not in eu_db.extra_data

            # Clear RU hub bridge block state under row lock in PostgreSQL
            cleared = await node_monitor.clear_eu_bridge_block_state_on_ru_hubs(session, eu_id)
            assert cleared >= 1
            await session.commit()

        async with sm() as session:
            ru_db = (await session.execute(select(Server).where(Server.id == ru_id))).scalar_one()
            assert "blocked_eu_ids" not in ru_db.extra_data
            assert "bridge_health_state" not in ru_db.extra_data

            # Real CAS epoch update + stale rejection
            cas_ok, cas_srv = await update_server_xray_epoch_cas(
                session,
                eu_id,
                expected_boot_id="boot-pg-1",
                expected_starttime=100,
                new_epoch="ep-pg-2",
                new_boot_id="boot-pg-2",
                new_starttime=200,
            )
            assert cas_ok is True and cas_srv is not None
            assert cas_srv.xray_instance_epoch == "ep-pg-2"

            stale_ok, stale_srv = await update_server_xray_epoch_cas(
                session,
                eu_id,
                expected_boot_id="boot-pg-1",
                expected_starttime=100,
                new_epoch="ep-pg-stale",
                new_boot_id="boot-pg-stale",
                new_starttime=50,
            )
            assert stale_ok is False and stale_srv is None

            snap_srv, snap_applied = await update_server_health_snapshot(
                session,
                eu_id,
                expected_health_state=ServerHealthState.ONLINE,
                new_health_state=ServerHealthState.WAITING_CONFIRMATION,
                consecutive_fails=1,
            )
            assert snap_applied is True and snap_srv is not None
            assert snap_srv.health_state == ServerHealthState.WAITING_CONFIRMATION
            await session.commit()
    finally:
        if created_ids:
            async with sm() as cleanup_session:
                await cleanup_session.execute(delete(Server).where(Server.id.in_(created_ids)))
                await cleanup_session.commit()
        await engine.dispose()
