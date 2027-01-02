"""Unit tests for White Internet sync convergence, post-commit queue, and stub cleanup."""

from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config.enums import ServerHealthState, ServerLifecycleStatus, WhiteInternetStatus
from database.models import Server, WhiteInternetSubscription
from services.subscription_ui_config import STUB_SPECS_BY_KEY, build_stubs_payload, save_stub_texts
from services.white_internet_service import WhiteInternetService, expected_wi_inbound_tags
from services.workers import cleanup
from services.xray_node_client import SyncResponse, SyncResult


def _make_wi_hub(server_id: int = 10, extra_data: dict | None = None) -> Server:
    return Server(
        id=server_id,
        name=f"WI Hub {server_id}",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        role="ru_hub",
        capabilities=["ru_hub", "white_internet"],
        api_url=f"https://wi{server_id}.example.test:8444",
        api_key="test-key",
        xray_instance_epoch="ep-1",
        extra_data=extra_data
        if extra_data is not None
        else {"xhttp_locations": [{"inbound_tag": "just1k-wl-inbound-yc"}]},
    )


def _make_wi_sub(
    *,
    sub_id: int = 42,
    user_id: int = 7,
    desired_version: int = 2,
    last_synced_version: int = 1,
    pending_revoked_uuids: list[str] | None = None,
) -> WhiteInternetSubscription:
    now = datetime.now(timezone.utc)
    return WhiteInternetSubscription(
        id=sub_id,
        user_id=user_id,
        token=f"tok-{sub_id}",
        uuid="11111111-1111-4111-8111-111111111111",
        status=WhiteInternetStatus.ACTIVE,
        expires_at=now + timedelta(days=20),
        device_limit=2,
        desired_version=desired_version,
        last_synced_version=last_synced_version,
        pending_revoked_uuids=pending_revoked_uuids or [],
    )


@pytest.mark.asyncio
async def test_wi_queue_inline_sync_post_commit_unpacks_4tuple_and_updates_version():
    sub = _make_wi_sub(desired_version=2, last_synced_version=1)
    hub = _make_wi_hub(10)
    queue_session = SimpleNamespace(info={})

    read_sess = MagicMock()
    write_sess = MagicMock()
    write_sess.flush = AsyncMock()
    locked_sub = _make_wi_sub(desired_version=2, last_synced_version=1)

    sessions = [read_sess, write_sess]

    @contextlib.asynccontextmanager
    async def _fake_scope():
        yield sessions.pop(0)

    sync_hubs_mock = AsyncMock(return_value=(True, None, None))

    with (
        patch("database.connection.session_scope", _fake_scope),
        patch(
            "database.repositories.white_internet_repo.get_subscription_by_id",
            AsyncMock(return_value=sub),
        ),
        patch(
            "database.repositories.white_internet_repo.get_subscription_with_lock",
            AsyncMock(return_value=locked_sub),
        ),
        patch.object(
            WhiteInternetService,
            "_collect_inline_sync_inputs",
            AsyncMock(
                return_value=(
                    2,
                    True,
                    [sub.uuid, "22222222-2222-4222-8222-222222222222"],
                    ["33333333-3333-4333-8333-333333333333"],
                )
            ),
        ),
        patch.object(WhiteInternetService, "_sync_hubs_http", sync_hubs_mock),
    ):
        await WhiteInternetService.queue_inline_sync(
            queue_session,
            sub,
            reason="purchase",
            hub_nodes=[hub],
            force=False,
        )
        post_tasks = queue_session.info.get("post_commit_tasks", [])
        assert len(post_tasks) == 1
        await post_tasks[0]()

    assert sync_hubs_mock.await_count == 1
    assert sync_hubs_mock.await_args.kwargs["is_active"] is True
    assert sync_hubs_mock.await_args.kwargs["idempotency_key"] == "purchase:42:2"
    assert locked_sub.last_synced_version == 2
    assert locked_sub.last_sync_error is None
    assert locked_sub.last_synced_at is not None


@pytest.mark.asyncio
async def test_wi_queue_inline_sync_force_omits_idempotency_key_and_bumps_already_newer():
    sub = _make_wi_sub(desired_version=2, last_synced_version=2)
    hub = _make_wi_hub(10)
    queue_session = SimpleNamespace(info={})

    read_sess = MagicMock()
    write_sess = MagicMock()
    write_sess.flush = AsyncMock()
    locked_sub = _make_wi_sub(desired_version=2, last_synced_version=2)
    sessions = [read_sess, write_sess]

    @contextlib.asynccontextmanager
    async def _fake_scope():
        yield sessions.pop(0)

    sync_hubs_mock = AsyncMock(return_value=(False, "already_newer_mismatch", 5))

    with (
        patch("database.connection.session_scope", _fake_scope),
        patch(
            "database.repositories.white_internet_repo.get_subscription_by_id",
            AsyncMock(return_value=sub),
        ),
        patch(
            "database.repositories.white_internet_repo.get_subscription_with_lock",
            AsyncMock(return_value=locked_sub),
        ),
        patch.object(
            WhiteInternetService,
            "_collect_inline_sync_inputs",
            AsyncMock(return_value=(2, True, [sub.uuid], [])),
        ),
        patch.object(WhiteInternetService, "_sync_hubs_http", sync_hubs_mock),
    ):
        await WhiteInternetService.queue_inline_sync(
            queue_session,
            sub,
            reason="feed_resync",
            hub_nodes=[hub],
            force=True,
        )
        await queue_session.info["post_commit_tasks"][0]()

    assert sync_hubs_mock.await_args.kwargs["idempotency_key"] is None
    assert locked_sub.desired_version == 6
    assert locked_sub.last_synced_version == 2
    assert locked_sub.last_sync_error == "already_newer_mismatch"


def test_expected_wi_inbound_tags_handles_dicts_strings_and_empty():
    assert expected_wi_inbound_tags([]) == set()
    assert expected_wi_inbound_tags(["tf", {"code": "nl"}, {"inbound_tag": "just1k-wl-default"}]) == {
        "just1k-wl-inbound-tf",
        "just1k-wl-inbound-nl",
        "just1k-wl-default",
    }


@pytest.mark.asyncio
async def test_wi_sync_subscription_to_nodes_applied_verifies_inbounds_and_epoch():
    sub = _make_wi_sub(desired_version=3, last_synced_version=1)
    hub = _make_wi_hub(10)

    def _build_client(resp: SyncResponse):
        client = MagicMock()
        client.sync_client = AsyncMock(return_value=resp)
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=client)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    # 1. Partial inbounds -> fails closed, does not advance last_synced_version
    locked_fail = _make_wi_sub(desired_version=3, last_synced_version=1)
    read_sess = MagicMock()
    write_sess = MagicMock()
    write_sess.flush = AsyncMock()
    sessions = [read_sess, write_sess]

    @contextlib.asynccontextmanager
    async def _fake_scope():
        yield sessions.pop(0)

    partial_resp = SyncResponse(
        result=SyncResult.APPLIED,
        verified_epoch="ep-1",
        verified_inbounds=[],
        all_inbounds_verified=False,
    )
    with (
        patch("database.connection.session_scope", _fake_scope),
        patch("database.repositories.white_internet_repo.get_subscription_by_id", AsyncMock(return_value=sub)),
        patch("database.repositories.white_internet_repo.get_subscription_with_lock", AsyncMock(return_value=locked_fail)),
        patch.object(WhiteInternetService, "_collect_inline_sync_inputs", AsyncMock(return_value=(3, True, [sub.uuid], []))),
        patch.object(WhiteInternetService, "get_configured_hub_nodes", AsyncMock(return_value=[hub])),
        patch("services.white_internet_service.XrayNodeClient", return_value=_build_client(partial_resp)),
    ):
        ok_fail = await WhiteInternetService.sync_subscription_to_nodes(sub.id)

    assert ok_fail is False
    assert locked_fail.last_synced_version == 1
    assert locked_fail.last_sync_error is not None

    # 2. Verified inbounds & epoch -> succeeds and marks last_synced_version=3
    locked_ok = _make_wi_sub(desired_version=3, last_synced_version=1)
    sessions[:] = [MagicMock(), write_sess]
    ok_resp = SyncResponse(
        result=SyncResult.APPLIED,
        verified_epoch="ep-1",
        verified_inbounds=["just1k-wl-inbound-yc"],
        all_inbounds_verified=True,
    )
    with (
        patch("database.connection.session_scope", _fake_scope),
        patch("database.repositories.white_internet_repo.get_subscription_by_id", AsyncMock(return_value=sub)),
        patch("database.repositories.white_internet_repo.get_subscription_with_lock", AsyncMock(return_value=locked_ok)),
        patch.object(WhiteInternetService, "_collect_inline_sync_inputs", AsyncMock(return_value=(3, True, [sub.uuid], []))),
        patch.object(WhiteInternetService, "get_configured_hub_nodes", AsyncMock(return_value=[hub])),
        patch("services.white_internet_service.XrayNodeClient", return_value=_build_client(ok_resp)),
    ):
        ok_pass = await WhiteInternetService.sync_subscription_to_nodes(sub.id)

    assert ok_pass is True
    assert locked_ok.last_synced_version == 3
    assert locked_ok.last_sync_error is None


@pytest.mark.asyncio
async def test_wi_sync_all_active_to_server_sets_wi_synced_epoch():
    hub = _make_wi_hub(10, extra_data={"xhttp_locations": []})
    sub = _make_wi_sub(desired_version=4, last_synced_version=4)
    user = SimpleNamespace(id=sub.user_id, is_deleted=False, financial_hold=False)
    dev_uuid = "22222222-2222-4222-8222-222222222222"

    sess_srv = MagicMock()
    sess_srv.get = AsyncMock(return_value=hub)

    sess_rows = MagicMock()
    rows_res = MagicMock()
    rows_res.all.return_value = [(sub, user)]
    sess_rows.execute = AsyncMock(return_value=rows_res)

    sess_write = MagicMock()
    sess_write.get = AsyncMock(return_value=hub)
    sess_write.flush = AsyncMock()
    sessions = [sess_srv, sess_rows, sess_write]

    @contextlib.asynccontextmanager
    async def _fake_scope():
        yield sessions.pop(0)

    node_client = MagicMock()
    node_client.check_health = AsyncMock(return_value=(True, "ep-1", {"status": "ok"}))
    node_client.batch_sync_clients = AsyncMock(
        return_value=(True, {sub.uuid.lower(), dev_uuid.lower()}, {})
    )
    client_ctx = MagicMock()
    client_ctx.__aenter__ = AsyncMock(return_value=node_client)
    client_ctx.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("database.connection.session_scope", _fake_scope),
        patch(
            "database.repositories.user_devices_repo.partition_bi_device_uuids_by_users",
            AsyncMock(return_value=({sub.user_id: [dev_uuid]}, {})),
        ),
        patch("services.white_internet_service.XrayNodeClient", return_value=client_ctx),
        patch("services.xray_node_client.get_xray_node_client", return_value=client_ctx),
    ):
        synced = await WhiteInternetService.sync_all_active_to_server(hub.id)

    assert synced == 1
    assert hub.extra_data["wi_synced_epoch"] == "ep-1"


@pytest.mark.asyncio
async def test_cleanup_sweep_wi_pending_revocations_and_convergence():
    """Verify WI convergence resyncs out-of-sync subs and epoch-drifted hubs without pending_revoked_uuids queue."""
    rev_hub = _make_wi_hub(10, extra_data={"wi_synced_epoch": "old-ep", "xhttp_locations": []})

    # Session sequence inside _sweep_wi_pending_revocations_and_convergence:
    # 1. out-of-sync IDs query (active, inactive)
    sess_out = MagicMock()
    sess_out.scalars = AsyncMock(
        side_effect=[
            MagicMock(all=MagicMock(return_value=[50])),
            MagicMock(all=MagicMock(return_value=[])),
        ]
    )
    # 2. unsynced WI servers query
    sess_srv = MagicMock()

    sessions = [sess_out, sess_srv]

    @contextlib.asynccontextmanager
    async def _fake_scope():
        yield sessions.pop(0)

    sync_sub_mock = AsyncMock(return_value=True)
    sync_srv_mock = AsyncMock(return_value=1)

    with (
        patch.object(cleanup, "session_scope", _fake_scope),
        patch.object(WhiteInternetService, "sync_subscription_to_nodes", sync_sub_mock),
        patch.object(WhiteInternetService, "get_hub_nodes", AsyncMock(return_value=[rev_hub])),
        patch.object(WhiteInternetService, "sync_all_active_to_server", sync_srv_mock),
    ):
        await cleanup._sweep_wi_pending_revocations_and_convergence()

    sync_sub_mock.assert_awaited_once_with(50)
    sync_srv_mock.assert_awaited_once_with(10)


@pytest.mark.asyncio
async def test_cleanup_wi_inventory_drift_revokes_orphaned_uuid():
    """Verify 10-minute WI inventory drift check revokes orphaned UUIDs absent from expected active set."""
    stale_uuid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    hub = _make_wi_hub(10, extra_data={"xhttp_locations": [{"inbound_tag": "just1k-wl-inbound-yc"}]})

    node_client = MagicMock()
    node_client.get_inventory = AsyncMock(
        return_value=(
            True,
            {
                "node_epoch": "ep-1",
                "managed_inbounds": ["just1k-wl-inbound-yc"],
                "inventory": {
                    stale_uuid: {
                        "version": 3,
                        "observed_state": "active",
                        "all_inbounds_matched": True,
                        "inbounds": {"just1k-wl-inbound-yc": True},
                    }
                },
            },
            None,
        )
    )
    client_ctx = MagicMock()
    client_ctx.__aenter__ = AsyncMock(return_value=node_client)
    client_ctx.__aexit__ = AsyncMock(return_value=False)

    @contextlib.asynccontextmanager
    async def _fake_scope():
        yield MagicMock()

    deprov_mock = AsyncMock(return_value=1)

    with (
        patch.object(cleanup, "session_scope", _fake_scope),
        patch.object(cleanup, "_last_wi_inventory_sweep_by_server", {}),
        patch.object(cleanup, "_wi_inventory_fail_backoff", {}),
        patch.object(WhiteInternetService, "get_hub_nodes", AsyncMock(return_value=[hub])),
        patch("database.repositories.servers_repo.get_wi_revocation_ru_hubs", AsyncMock(return_value=[hub])),
        patch.object(cleanup, "_collect_expected_active_wi_uuids", AsyncMock(return_value=set())),
        patch.object(cleanup, "_disable_orphaned_std_uuids_on_server", deprov_mock),
        patch("services.xray_node_client.XrayNodeClient", return_value=client_ctx),
    ):
        healed = await cleanup._reconcile_wi_inventory_drift()

    assert healed == 1
    deprov_mock.assert_awaited_once()
    assert deprov_mock.await_args.args[4] == [stale_uuid]
    assert deprov_mock.await_args.kwargs["service"] == "white_internet"


@pytest.mark.asyncio
async def test_subscription_ui_config_prunes_legacy_wi_stubs():
    legacy_raw = json.dumps(
        {
            "pending_gateway": {"title": "Old pending"},
            "inline_wi_pending": {"title": "Old inline"},
            "inline_pending_setup": {"title": "Old setup"},
            "inline_no_locations": {"title": "Old no locs"},
            "expired": {"title": "Custom Expired"},
        }
    )
    payload = build_stubs_payload(legacy_raw)
    keys = {item["key"] for item in payload}
    assert keys == set(STUB_SPECS_BY_KEY.keys())
    assert "inline_no_locations" not in keys
    assert "pending_gateway" not in keys
    assert next(i for i in payload if i["key"] == "expired")["title"] == "Custom Expired"

    saved_calls: list[str | None] = []

    async def _fake_set(_sess, _key, value, *, updated_by=None):
        saved_calls.append(value)

    with (
        patch("services.subscription_ui_config.get_system_setting", AsyncMock(return_value=legacy_raw)),
        patch("services.subscription_ui_config.set_system_setting", side_effect=_fake_set),
    ):
        await save_stub_texts(MagicMock(), {"expired": {"title": "Custom Expired"}})

    assert len(saved_calls) == 1
    persisted = json.loads(saved_calls[0] or "{}")
    assert persisted == {"expired": {"title": "Custom Expired"}}
