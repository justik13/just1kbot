"""HTTP REST Client for interacting with the Just1kNode v2 (ru_hub, eu_hub, exit_node) xray-api daemon."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import enum
import json
import logging
import os
import re
import ssl
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from utils.logging_security import sanitize_short
from utils.security import (
    SafeResolver,
    _allow_local_http,
    _host_is_localish,
    allow_local_networks,
)

logger = logging.getLogger(__name__)

_SSL_CONTEXT_CACHE: dict[tuple[str | None, bool], tuple[int | None, ssl.SSLContext]] = {}


async def _read_bounded(stream: aiohttp.StreamReader, max_bytes: int) -> tuple[bytes, bool]:
    buf = bytearray()
    async for chunk in stream.iter_chunked(65536):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return bytes(buf[:max_bytes]), True
    return bytes(buf), False


EPOCH_FENCING_ERROR_PREFIXES: tuple[str, ...] = (
    "Epoch fencing failed",
    "epoch_drift_during_mutation",
)

NODE_WIDE_BATCH_FAILURE_PREFIXES: tuple[str, ...] = (
    "Network failure:",
    "Unexpected failure:",
    "HTTP 401",
    "HTTP 403",
    "HTTP 429",
    "HTTP 5",
    "Node epoch is unavailable",
    "No managed Xray inbounds",
    "Client store corrupted",
    "batch_timeout:",
    *EPOCH_FENCING_ERROR_PREFIXES,
)


def is_node_wide_batch_failure(failed: dict[str, Any] | None) -> bool:
    """Return True when all batch failures represent a node-wide error rather than per-UUID issues."""
    if not failed:
        return False
    return all(str(err).startswith(NODE_WIDE_BATCH_FAILURE_PREFIXES) for err in failed.values())


def has_batch_timeout_failure(failed: dict[str, Any] | None) -> bool:
    """Return True when any item in a batch failed due to node-side batch_timeout."""
    if not failed:
        return False
    return any(str(err).startswith("batch_timeout:") for err in failed.values())


def _sanitize_url(url: str) -> str:
    """Mask UUIDs and sensitive endpoints in URL for safe logging."""
    return re.sub(
        r"/v1/clients/(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32})(?=/|$|\?)",
        "/v1/clients/[MASKED]",
        url,
    )


class SyncResult(str, enum.Enum):
    APPLIED = "applied"
    ALREADY_NEWER = "already_newer"
    FENCED = "fenced"
    FAILED = "failed"


class SyncResponse:
    """Structured response returned by `sync_client`."""

    def __init__(
        self,
        result: SyncResult,
        error: str | None = None,
        verified_epoch: str | None = None,
        verified_inbounds: list[str] | None = None,
        all_inbounds_verified: bool = False,
        raw_data: dict[str, Any] | None = None,
    ):
        self.result = result
        self.error = error
        self.verified_epoch = verified_epoch
        self.verified_inbounds = verified_inbounds or []
        self.all_inbounds_verified = all_inbounds_verified
        self.raw_data = raw_data or {}

    def __repr__(self):
        return f"<SyncResponse result={self.result} epoch={self.verified_epoch} inbounds={self.verified_inbounds}>"


class TrafficSnapshot(tuple):
    """Normalized traffic snapshot tuple (epoch, boot_id, starttime, users) with host net bytes."""

    host_tx_bytes: int
    host_rx_bytes: int
    users_by_service: dict[str, dict[str, dict[str, int]]]

    def __new__(
        cls,
        epoch: str | None,
        boot_id: str | None,
        starttime: int | None,
        users: dict[str, dict[str, int]] | None,
        host_tx_bytes: int = 0,
        host_rx_bytes: int = 0,
        users_by_service: dict[str, dict[str, dict[str, int]]] | None = None,
    ):
        obj = super().__new__(cls, (epoch, boot_id, starttime, users))
        obj.host_tx_bytes = host_tx_bytes
        obj.host_rx_bytes = host_rx_bytes
        obj.users_by_service = users_by_service if isinstance(users_by_service, dict) else {}
        return obj


class XrayNodeClient:
    """Client for node-level Xray API management (port 8444/tcp)."""

    def __init__(
        self,
        timeout: float = 10.0,
        max_retries: int = 2,
        ca_file: str | None = None,
        allow_insecure_tls: bool | None = None,
        use_safe_resolver: bool = True,
    ):
        self.timeout = timeout
        self.max_retries = max_retries
        self.ca_file = ca_file or os.getenv("XRAY_NODE_CA_FILE")
        if allow_insecure_tls is None:
            raw_insecure = os.getenv("XRAY_NODE_ALLOW_INSECURE_TLS")
            if raw_insecure is not None:
                allow_insecure_tls = raw_insecure.strip().lower() in {"1", "true", "yes", "on"}
            else:
                try:
                    from config.settings import get_settings

                    allow_insecure_tls = bool(getattr(get_settings(), "XRAY_NODE_ALLOW_INSECURE_TLS", False))
                except Exception:
                    allow_insecure_tls = False
        self.allow_insecure_tls = allow_insecure_tls
        self.use_safe_resolver = use_safe_resolver
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> XrayNodeClient:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    async def close(self) -> None:
        """Close internal aiohttp ClientSession and connector pool."""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    def _get_headers(self, api_key: str) -> dict[str, str]:
        return {
            "X-API-Key": api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _ssl_context(self) -> ssl.SSLContext:
        """Return cached TLS context, refreshing only if the custom CA bundle mtime changes."""
        insecure = bool(self.allow_insecure_tls and not self.ca_file)
        cache_key = (self.ca_file, insecure)
        ca_mtime_ns: int | None = None
        if self.ca_file:
            try:
                ca_mtime_ns = os.stat(self.ca_file).st_mtime_ns
            except OSError:
                ca_mtime_ns = None
        cached = _SSL_CONTEXT_CACHE.get(cache_key)
        if cached is not None and cached[0] == ca_mtime_ns:
            return cached[1]
        ctx = ssl.create_default_context(cafile=self.ca_file)
        if insecure:
            logger.warning(
                "[SECURITY] XrayNodeClient TLS certificate verification is DISABLED "
                "(XRAY_NODE_ALLOW_INSECURE_TLS=true and no CA file configured)."
            )
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        _SSL_CONTEXT_CACHE[cache_key] = (ca_mtime_ns, ctx)
        return ctx

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            resolver = (
                SafeResolver(allow_local=allow_local_networks())
                if self.use_safe_resolver
                else None
            )
            connector = aiohttp.TCPConnector(
                limit=50,
                ttl_dns_cache=300,
                enable_cleanup_closed=True,
                ssl=self._ssl_context(),
                resolver=resolver,
            )
            client_timeout = aiohttp.ClientTimeout(total=self.timeout)
            self._session = aiohttp.ClientSession(
                timeout=client_timeout,
                connector=connector,
            )
        return self._session

    async def _make_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        json_data: dict[str, Any] | None = None,
        request_timeout: float | None = None,
        max_retries: int | None = None,
        parse_error_json: bool = False,
    ) -> tuple[int, Any, str | None]:
        safe_url = _sanitize_url(url)
        try:
            parsed_url = urlsplit(url)
        except ValueError:
            return 0, None, f"Refusing malformed node API URL: {safe_url}"
        scheme = (parsed_url.scheme or "").lower()
        host_l = (parsed_url.hostname or "").lower()
        if scheme != "https":
            if not (scheme == "http" and _allow_local_http() and _host_is_localish(host_l)):
                return 0, None, f"Refusing non-HTTPS node API URL: {safe_url}"
        max_resp_bytes = 8 * 1024 * 1024
        max_err_bytes = 1024 * 1024
        session = await self._get_session()
        retries_limit = self.max_retries if max_retries is None else max_retries
        effective_timeout = request_timeout if request_timeout is not None else self.timeout
        client_timeout = aiohttp.ClientTimeout(total=effective_timeout) if effective_timeout is not None else None

        for attempt in range(retries_limit + 1):
            try:
                async with session.request(
                    method,
                    url,
                    headers=headers,
                    json=json_data,
                    timeout=client_timeout,
                    allow_redirects=False,
                ) as resp:
                    status_code = resp.status
                    if status_code in (200, 201):
                        raw_body, exceeded = await _read_bounded(resp.content, max_resp_bytes)
                        if exceeded:
                            return 0, None, f"Response body exceeded {max_resp_bytes} bytes limit"
                        body_text = raw_body.decode(resp.charset or "utf-8", errors="replace")
                        try:
                            data = json.loads(body_text)
                            return status_code, data, None
                        except Exception:
                            return status_code, body_text, None
                    if status_code in (204,):
                        return status_code, None, None

                    raw_err, _ = await _read_bounded(resp.content, max_err_bytes)
                    text = raw_err.decode(resp.charset or "utf-8", errors="replace")
                    if status_code in (502, 503, 504) and attempt < retries_limit:
                        logger.warning(
                            "%s %s failed with status %d (attempt %d/%d), retrying...",
                            method, safe_url, status_code, attempt + 1, retries_limit + 1
                        )
                        await asyncio.sleep(1.5 * (2**attempt))
                        continue
                    err_data: Any = None
                    if parse_error_json and text:
                        try:
                            err_data = json.loads(text)
                        except (ValueError, TypeError):
                            err_data = None
                    return status_code, err_data, f"HTTP {status_code}: {sanitize_short(text, limit=200)}"
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                err_detail = str(exc) or type(exc).__name__
                if attempt < retries_limit:
                    logger.warning(
                        "%s %s failed with %s (attempt %d/%d), retrying...",
                        method, safe_url, err_detail, attempt + 1, retries_limit + 1
                    )
                    await asyncio.sleep(1.5 * (2**attempt))
                    continue
                return 0, None, f"Network failure: {err_detail}"
            except Exception as exc:
                err_detail = str(exc) or type(exc).__name__
                return 0, None, f"Unexpected failure: {err_detail}"

        return 0, None, "Max retries exceeded"

    async def check_health(
        self, api_url: str, api_key: str, timeout: float | None = None
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        """Check node health fail-closed: must have status=ok, xray_running=True, grpc_ok=True."""
        url = f"{api_url.rstrip('/')}/v1/health"
        headers = self._get_headers(api_key)
        status_code, data, err = await self._make_request("GET", url, headers, request_timeout=timeout)

        if status_code == 200 and isinstance(data, dict):
            is_ok = (
                data.get("status") == "ok"
                and data.get("xray_running", False) is True
                and data.get("grpc_ok", False) is True
            )
            node_epoch = data.get("node_epoch")
            return is_ok, node_epoch, data

        logger.warning("Node health check failed for %s: %s", _sanitize_url(url), err)
        return False, None, None

    async def check_health_detailed(
        self, api_url: str, api_key: str, timeout: float | None = 5.0
    ) -> tuple[bool, int, dict[str, Any] | None, str | None]:
        """Single-attempt /v1/health check preserving HTTP status, error text, and JSON body on non-200."""
        url = f"{api_url.rstrip('/')}/v1/health"
        headers = self._get_headers(api_key)
        status_code, data, err = await self._make_request(
            "GET",
            url,
            headers,
            request_timeout=timeout,
            max_retries=0,
            parse_error_json=True,
        )
        payload = data if isinstance(data, dict) else None
        is_ok = (
            status_code == 200
            and payload is not None
            and payload.get("status") == "ok"
            and payload.get("xray_running", False) is True
            and payload.get("grpc_ok", False) is True
        )
        if not is_ok and err is None:
            if status_code == 200 and payload is None:
                err = "Некорректный JSON в ответе /v1/health"
            elif status_code == 200 and (
                payload.get("xray_running") is not True or payload.get("grpc_ok") is not True
            ):
                err = "Агент ответил, но ядро или gRPC не готовы"
            elif status_code == 200:
                raw_status = sanitize_short(str(payload.get("status") or ""), limit=40)
                err = f"Агент ответил со статусом {raw_status or 'неизвестно'}"
        return is_ok, status_code, payload, err

    async def batch_sync_clients(
        self,
        api_url: str,
        api_key: str,
        clients: list[dict[str, Any]],
        *,
        timeout: float = 60.0,
    ) -> tuple[bool, set[str], dict[str, str]]:
        """Batch-sync clients via POST /v1/clients/batch-sync.
        Returns (endpoint_supported, succeeded_uuids, failed_map).
        """
        url = f"{api_url.rstrip('/')}/v1/clients/batch-sync"
        headers = self._get_headers(api_key)
        status_code, data, err = await self._make_request(
            "POST", url, headers, json_data={"clients": clients}, request_timeout=timeout
        )
        if status_code == 404:
            return False, set(), {}
        if status_code == 200 and isinstance(data, dict):
            succeeded = {str(u).lower() for u in (data.get("succeeded") or [])}
            failed = {str(k).lower(): str(v) for k, v in (data.get("failed") or {}).items()}
            return True, succeeded, failed
        logger.warning("Batch sync failed on %s (status=%s): %s", _sanitize_url(url), status_code, err)
        return True, set(), {str(c.get("uuid", "")).lower(): err or f"HTTP {status_code}" for c in clients}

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
        """Synchronize a client with two-phase epoch fencing, durable idempotency, and verified inbounds."""
        url = f"{api_url.rstrip('/')}/v1/clients/sync"
        headers = self._get_headers(api_key)
        payload: dict[str, Any] = {
            "client_id": client_uuid,
            "desired_state": "active" if is_active else "disabled",
        }
        if version is not None:
            payload["version"] = version
        if expected_node_epoch is not None:
            payload["expected_node_epoch"] = expected_node_epoch
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
        if service is not None:
            payload["service"] = service
        if email is not None:
            payload["email"] = email

        status_code, data, err = await self._make_request("POST", url, headers, json_data=payload)
        if status_code in (200, 201) and isinstance(data, dict):
            res_str = data.get("result", "applied")
            epoch = data.get("verified_epoch")
            inbounds = data.get("verified_inbounds") or data.get("inbounds") or []
            all_verified = bool(data.get("all_inbounds_verified", False))
            if res_str == "already_newer":
                return SyncResponse(
                    SyncResult.ALREADY_NEWER,
                    f"state={data.get('state', 'unknown')}",
                    verified_epoch=epoch,
                    verified_inbounds=inbounds,
                    all_inbounds_verified=all_verified,
                    raw_data=data,
                )
            if res_str == "fenced":
                return SyncResponse(
                    SyncResult.FENCED,
                    "Request was fenced by node version",
                    verified_epoch=epoch,
                    verified_inbounds=inbounds,
                    all_inbounds_verified=all_verified,
                    raw_data=data,
                )
            return SyncResponse(
                SyncResult.APPLIED,
                None,
                verified_epoch=epoch,
                verified_inbounds=inbounds,
                all_inbounds_verified=all_verified,
                raw_data=data,
            )
        if status_code in (409, 412):
            return SyncResponse(SyncResult.FENCED, err or "Version fenced")
        return SyncResponse(SyncResult.FAILED, err or f"Sync failed with HTTP {status_code}")

    async def get_inventory(
        self,
        api_url: str,
        api_key: str,
        client_ids: list[str] | None = None,
        service: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
        """Query real observed runtime inventory from Xray memory."""
        url = f"{api_url.rstrip('/')}/v1/clients/inventory"
        headers = self._get_headers(api_key)
        payload: dict[str, Any] = {}
        if client_ids:
            payload["client_ids"] = client_ids
        if service:
            payload["service"] = service
        json_data = payload if payload else None
        status_code, data, err = await self._make_request("POST", url, headers, json_data=json_data)
        if status_code == 200 and isinstance(data, dict):
            return True, data, None
        return False, None, err

    async def get_traffic_snapshot(
        self, api_url: str, api_key: str
    ) -> TrafficSnapshot:
        """Fetch normalized traffic snapshot across all configured inbounds."""
        url = f"{api_url.rstrip('/')}/v1/traffic/snapshot"
        headers = self._get_headers(api_key)
        status_code, data, err = await self._make_request("GET", url, headers)
        if status_code == 200 and isinstance(data, dict):
            node_epoch = data.get("node_epoch")
            node_boot_id = data.get("boot_id")
            node_starttime = data.get("starttime")
            users = data.get("users", {})
            users_by_service = data.get("users_by_service", {})
            host_tx = int(data.get("host_tx_bytes", 0) or 0)
            host_rx = int(data.get("host_rx_bytes", 0) or 0)
            return TrafficSnapshot(
                node_epoch,
                node_boot_id,
                node_starttime,
                users,
                host_tx,
                host_rx,
                users_by_service,
            )
        logger.error("Traffic snapshot fetch failed for %s: %s", _sanitize_url(url), err)
        return TrafficSnapshot(None, None, None, None, 0, 0)

    async def get_node_status(
        self,
        api_url: str,
        api_key: str,
        timeout: float | None = None,
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
        """Fetch v2 auto-discovery node metadata (role, modules, links, errors) via /v1/node/status."""
        url = f"{api_url.rstrip('/')}/v1/node/status"
        headers = self._get_headers(api_key)
        status_code, data, err = await self._make_request(
            "GET", url, headers, request_timeout=timeout
        )
        if status_code == 200 and isinstance(data, dict):
            return True, data, None
        return False, None, err or f"Node status failed with HTTP {status_code}"

    async def update_node_links(
        self,
        api_url: str,
        api_key: str,
        links_payload: dict[str, Any],
        timeout: float = 10.0,
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
        """Push auto-orchestrated v2 topology links.json to a node via PUT /v1/node/links."""
        url = f"{api_url.rstrip('/')}/v1/node/links"
        headers = self._get_headers(api_key)
        status_code, data, err = await self._make_request(
            "PUT",
            url,
            headers,
            json_data=links_payload,
            request_timeout=timeout,
            max_retries=1,
        )
        if status_code == 200 and isinstance(data, dict):
            return True, data, None
        return False, None, err or f"Node links update failed with HTTP {status_code}"


def get_xray_node_client(timeout: float = 10.0, max_retries: int = 2) -> XrayNodeClient:
    """Return a fresh XrayNodeClient instance."""
    return XrayNodeClient(timeout=timeout, max_retries=max_retries)


async def refresh_hub_epoch_if_fenced(
    xray_client: XrayNodeClient,
    srv_id: int,
    api_url: str,
    api_key: str,
    expected_epoch: str | None,
) -> None:
    """Refresh stored server epoch after a FENCED response if DB still holds expected_epoch."""
    try:
        is_h, fresh_ep, h_data = await xray_client.check_health(api_url, api_key)
        if is_h and fresh_ep and fresh_ep != expected_epoch:
            from database.connection import session_scope
            from database.models import Server

            async with session_scope() as ep_sess:
                srv_obj = await ep_sess.get(Server, srv_id, with_for_update=True)
                if srv_obj is not None and srv_obj.xray_instance_epoch == expected_epoch:
                    srv_obj.xray_instance_epoch = fresh_ep
                    if h_data:
                        srv_obj.xray_instance_boot_id = h_data.get("boot_id")
                        srv_obj.xray_instance_starttime = h_data.get("starttime")
                    await ep_sess.flush()
    except Exception as ep_exc:
        logger.debug("Epoch refresh after FENCED failed for hub %s: %s", srv_id, ep_exc)


async def deprovision_stale_uuids_on_server(
    client: Any,
    server_id: int,
    api_url: str,
    api_key: str,
    stale_uuids: list[str],
    inv_versions_by_uuid: dict[str, int],
    *,
    service: str,
    node_epoch: str | None = None,
    semaphore: asyncio.Semaphore | None = None,
    lookup_inventory_on_missing_version: bool = False,
) -> int:
    """Deprovision stale active UUIDs on a single ru_hub with safe monotonic versioning and epoch guards."""
    version_by_uuid: dict[str, int] = {
        u: (inv_versions_by_uuid[u] + 1) if inv_versions_by_uuid.get(u, 0) > 0 else 2
        for u in stale_uuids
    }
    batch_payload: list[dict[str, Any]] = []
    for u in stale_uuids:
        item: dict[str, Any] = {
            "uuid": u,
            "is_active": False,
            "desired_state": "disabled",
            "version": version_by_uuid[u],
            "service": service,
        }
        if node_epoch:
            item["expected_node_epoch"] = node_epoch
        batch_payload.append(item)

    _STALE_BATCH_CHUNK_SIZE = 500
    batch_supported = True
    batch_succeeded: set[str] = set()
    batch_failed: dict[str, str] = {}
    node_wide_aborted = False
    for idx in range(0, len(batch_payload), _STALE_BATCH_CHUNK_SIZE):
        chunk = batch_payload[idx : idx + _STALE_BATCH_CHUNK_SIZE]
        supported, chunk_ok, chunk_fail = await client.batch_sync_clients(
            api_url, api_key, chunk
        )
        if not supported:
            batch_supported = False
            break
        batch_succeeded.update(chunk_ok)
        batch_failed.update(chunk_fail)
        if chunk_fail and (
            has_batch_timeout_failure(chunk_fail)
            or (not chunk_ok and is_node_wide_batch_failure(chunk_fail))
        ):
            node_wide_aborted = True
            break

    healed = 0
    if batch_supported:
        healed += len(batch_succeeded)
        if batch_failed:
            if (
                node_wide_aborted
                or has_batch_timeout_failure(batch_failed)
                or (not batch_succeeded and is_node_wide_batch_failure(batch_failed))
            ):
                logger.warning(
                    "Aborting %s stale UUID cleanup on server %d due to node-wide batch failure: %s",
                    service,
                    server_id,
                    next(iter(batch_failed.values())),
                )
                return healed
        fallback_stale = [u for u in stale_uuids if u in batch_failed]
    else:
        fallback_stale = list(stale_uuids)

    @asynccontextmanager
    async def _guard():
        if semaphore is None:
            yield
        else:
            async with semaphore:
                yield

    for stale_uuid in fallback_stale:
        send_ver = version_by_uuid.get(stale_uuid, 2)
        try:
            async with _guard():
                resp = await client.sync_client(
                    api_url,
                    api_key,
                    stale_uuid,
                    is_active=False,
                    version=send_ver,
                    expected_node_epoch=node_epoch,
                    service=service,
                )
                res = resp.result if hasattr(resp, "result") else resp[0]
                if res == SyncResult.FENCED:
                    break
                if res == SyncResult.ALREADY_NEWER:
                    raw_data = getattr(resp, "raw_data", None) or {}
                    if raw_data.get("state") == "disabled" and raw_data.get("all_inbounds_verified") is True:
                        res = SyncResult.APPLIED
                    else:
                        raw_v = raw_data.get("version")
                        if lookup_inventory_on_missing_version and not isinstance(raw_v, int):
                            inv_ok, inv_data, _ = await client.get_inventory(
                                api_url, api_key, client_ids=[stale_uuid], service=service
                            )
                            inv_entry = (
                                (inv_data or {}).get("inventory", {}).get(stale_uuid)
                                if inv_ok and isinstance(inv_data, dict)
                                else None
                            )
                            if inv_ok and (inv_entry is None or inv_entry.get("observed_state") == "disabled"):
                                res = SyncResult.APPLIED
                            elif isinstance(inv_entry, dict):
                                raw_v = inv_entry.get("version")
                        if res != SyncResult.APPLIED:
                            retry_ver = max(send_ver, int(raw_v) if isinstance(raw_v, int) else send_ver) + 1
                            retry_resp = await client.sync_client(
                                api_url,
                                api_key,
                                stale_uuid,
                                is_active=False,
                                version=retry_ver,
                                expected_node_epoch=node_epoch,
                                service=service,
                            )
                            res = retry_resp.result if hasattr(retry_resp, "result") else retry_resp[0]
                            if res == SyncResult.FENCED:
                                break
                if res == SyncResult.APPLIED:
                    healed += 1
        except Exception as exc:
            logger.warning(
                "Failed disabling stale %s UUID %s*** on server %d: %s",
                service,
                stale_uuid[:8],
                server_id,
                exc,
            )

    return healed

