"""MCP Events subscriptions, delivery and HTTP integration without Telegram access."""

import asyncio
import base64
import hmac
import json
import os
import socket
import time
from collections import deque
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from starlette.testclient import TestClient
from telethon.tl.types import User

from telegram_mcp import event_webhooks as hooks, runtime as rt
from telegram_mcp.tools import events
from telegram_mcp.transport.http import create_streamable_http_app

SECRET = "whsec_" + base64.b64encode(b"s" * 32).decode()


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in ("TELEGRAM_ALLOWED_CHAT_IDS", "TELEGRAM_BLOCKED_CHAT_IDS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(rt, "clients", {"default": object()})
    monkeypatch.setattr(events, "_event_log", deque(maxlen=2000))
    monkeypatch.setattr(events, "_event_seq", 0)
    monkeypatch.setattr(events, "_event_signal", None)
    monkeypatch.setattr(rt, "resolve_entity", AsyncMock(return_value=User(id=123)))
    monkeypatch.setattr(rt, "get_client", lambda account: object())


@pytest.fixture
def manager(tmp_path):
    return hooks.MessageSubscriptions(tmp_path / "private" / "subscriptions.json")


def params(**args):
    return {
        "name": hooks.EVENT_NAME,
        "arguments": {"chat_id": 123, **args},
        "delivery": {
            "mode": "webhook",
            "url": "https://receiver.example/callback",
            "secret": SECRET,
        },
    }


@pytest.fixture
def receiver(monkeypatch):
    received = []

    async def post(url, sub_id, event_id, body, secrets):
        data = json.loads(body)
        if data.get("type") == "verification":
            return 200, json.dumps({"challenge": data["challenge"]}).encode()
        if data.get("type") not in ("gap", "terminated"):
            received.append((sub_id, data, secrets))
        return 200, b"{}"

    monkeypatch.setattr(hooks, "post_webhook", post)
    return received


def record(message_id=1, **kwargs):
    return {
        "account": "default",
        "chat_id": 123,
        "message_id": message_id,
        "out": False,
        "date": "2026-11-25T10:00:00Z",
        **kwargs,
    }


async def eventually(predicate):
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0.005)
    assert predicate()


@pytest.mark.asyncio
async def test_defaults_identity_persistence_rotation_and_unsubscribe(manager, receiver):
    p = params()
    first = await manager.subscribe(p, "owner")
    second = await manager.subscribe(params(include_outgoing=False), "owner")
    assert first["id"] != second["id"]
    row = manager.store.rows[first["id"]]
    assert not row["arguments"]["include_outgoing"]
    assert not row["arguments"]["all_chats"]
    assert isinstance(first["cursor"], str) and not first["truncated"]
    assert hooks.SubscriptionStore(manager.store.path).rows == manager.store.rows
    if os.name != "nt":
        assert manager.store.path.stat().st_mode & 0o777 == 0o600
    p["delivery"]["secret"] = "whsec_" + base64.b64encode(b"n" * 32).decode()
    assert (await manager.subscribe(p, "owner"))["id"] == first["id"]
    assert manager.store.rows[first["id"]]["previous_secret"] == SECRET
    p["delivery"].pop("secret")
    await manager.unsubscribe(p, "owner")
    with pytest.raises(hooks.EventError) as missing:
        await manager.unsubscribe(p, "owner")
    assert missing.value.code == -32023
    other = params(include_outgoing=False)
    other["delivery"].pop("secret")
    await manager.unsubscribe(other, "owner")
    assert not manager.store.rows


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "refresh", "unsubscribe"])
async def test_failed_subscription_write_restores_state(manager, receiver, monkeypatch, operation):
    p = params()
    await manager.start()
    try:
        if operation != "create":
            await manager.subscribe(p, "owner")
        previous_rows = manager.store.rows.copy()
        previous_tasks = manager.tasks.copy()

        def fail_save():
            raise OSError("write failed")

        monkeypatch.setattr(manager.store, "save", fail_save)
        with pytest.raises(OSError, match="write failed"):
            if operation == "unsubscribe":
                p["delivery"].pop("secret")
                await manager.unsubscribe(p, "owner")
            else:
                p["delivery"]["secret"] = "whsec_" + base64.b64encode(b"n" * 32).decode()
                await manager.subscribe(p, "owner")

        assert manager.store.rows == previous_rows
        assert hooks.SubscriptionStore(manager.store.path).rows == previous_rows
        assert manager.tasks == previous_tasks
        assert all(not task.done() and not task.cancelling() for task in previous_tasks.values())
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {},
        {"all_chats": False},
        {"all_chats": True, "chat_id": 123},
        {"chat_id": True},
        {"chat_id": 123, "include_outgoing": "false"},
        {"all_chats": True, "account": "missing"},
    ],
)
async def test_invalid_scope(manager, args):
    with pytest.raises(hooks.EventError):
        await hooks.normalize_arguments(args)


@pytest.mark.asyncio
async def test_explicit_account_wide_and_multi_account(manager, receiver, monkeypatch):
    p = params()
    p["arguments"] = {"all_chats": True}
    result = await manager.subscribe(p, "owner")
    row = manager.store.rows[result["id"]]
    assert manager.allowed(row, record(chat_id=999))
    assert not manager.allowed(row, record(out=True))
    assert not manager.allowed(row, record(account="other"))
    row["arguments"]["include_outgoing"] = True
    assert manager.allowed(row, record(out=True))
    monkeypatch.setattr(rt, "clients", {"default": object(), "other": object()})
    with pytest.raises(hooks.EventError):
        await hooks.normalize_arguments({"all_chats": True})


@pytest.mark.asyncio
async def test_rechecks_chat_topic_and_expiration(manager, receiver, monkeypatch):
    result = await manager.subscribe(params(), "owner")
    row = manager.store.rows[result["id"]]
    assert manager.allowed(row, record())
    assert not manager.allowed(row, record(chat_id=124))
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "123")
    assert not manager.allowed(row, record())
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "123:7")
    assert manager.allowed(row, record(topic=7))
    assert not manager.allowed(row, record(topic=8))
    row["expires"] = time.time() - 1
    assert not manager.allowed(row, record(topic=7))


@pytest.mark.asyncio
async def test_blocked_subscribe_and_bad_callback(manager, receiver, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "123")
    with pytest.raises(hooks.EventError, match="access denied"):
        await manager.subscribe(params(), "owner")
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS")

    async def bad(*args):
        return 200, b'{"challenge":"wrong"}'

    monkeypatch.setattr(hooks, "post_webhook", bad)
    with pytest.raises(hooks.EventError) as error:
        await manager.subscribe(params(), "owner")
    assert error.value.code == -32027
    assert not manager.store.rows


@pytest.mark.asyncio
async def test_independent_subscribers_and_arrivals_during_delivery(
    manager, receiver, monkeypatch
):
    first = await manager.subscribe(params(), "owner")
    second_params = params()
    second_params["delivery"]["url"] += "-second"
    second = await manager.subscribe(second_params, "owner")
    original = hooks.post_webhook
    appended = False

    async def post(*args):
        nonlocal appended
        if not appended:
            appended = True
            events._append_event(record(2))
        await asyncio.sleep(0)
        return await original(*args)

    monkeypatch.setattr(hooks, "post_webhook", post)
    await manager.start()
    try:
        events._append_event(record(1))
        events._append_event(record(3, out=True))
        events._append_event(record(4, chat_id=999))
        await eventually(lambda: len(receiver) == 4)
        for sub_id in (first["id"], second["id"]):
            assert [d["data"]["message_id"] for s, d, _ in receiver if s == sub_id] == [1, 2]
        assert set(receiver[0][1]["data"]) == {"account", "chat_id", "message_id", "timestamp"}
        assert len(events._event_log) == 4  # Webhooks do not consume the polling log.
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_restart_expiration_and_refresh(manager, receiver):
    p = params()
    p["ttlMs"] = 1000
    result = await manager.subscribe(p, "owner")
    manager.store.rows[result["id"]]["expires"] = time.time() - 1
    manager.store.save()
    restored = hooks.MessageSubscriptions(manager.store.path)
    await restored.start()
    try:
        await asyncio.sleep(0.05)
        events._append_event(record())
        await asyncio.sleep(0.02)
        assert not receiver
        p["ttlMs"] = 1000
        assert (await restored.subscribe(p, "owner"))["id"] == result["id"]
        events._append_event(record(2))
        await eventually(lambda: len(receiver) == 1)
        assert receiver[0][1]["data"]["message_id"] == 2
    finally:
        await restored.close()


@pytest.mark.asyncio
async def test_restored_webhook_reports_gap_and_delivers_retained_events(
    manager, receiver, monkeypatch
):
    await manager.subscribe(params(), "owner")
    monkeypatch.setattr(events, "_event_log", deque(maxlen=2))
    for message_id in (1, 2, 3):
        events._append_event(record(message_id))

    post_webhook = hooks.post_webhook
    gaps = []

    async def post(url, sub_id, delivery_id, body, secrets):
        data = json.loads(body)
        if data.get("type") == "gap":
            gaps.append(data["cursor"])
        return await post_webhook(url, sub_id, delivery_id, body, secrets)

    monkeypatch.setattr(hooks, "post_webhook", post)
    restored = hooks.MessageSubscriptions(manager.store.path)
    await restored.start()
    try:
        await eventually(lambda: len(receiver) == 2)
        assert gaps == [hooks.cursor(1)]
        assert sorted(data["data"]["message_id"] for _, data, _ in receiver) == [2, 3]
    finally:
        await restored.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,attempts", [(500, 4), (429, 4), (425, 4), (410, 1), (413, 1), (302, 1), (400, 1)]
)
async def test_retry_policy(manager, receiver, monkeypatch, status, attempts):
    result = await manager.subscribe(params(), "owner")
    calls = []

    async def post(*args):
        calls.append(args)
        return status, b"{}"

    monkeypatch.setattr(hooks, "post_webhook", post)
    monkeypatch.setattr(hooks.asyncio, "sleep", AsyncMock())
    await manager._deliver(result["id"], record())
    assert len(calls) == attempts
    assert len({call[2] for call in calls}) == 1
    assert len({call[3] for call in calls}) == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://user:pass@example.com",
        "https://example.com/#x",
        "https://example.com:8443/",
        None,
        "https://example.com/\r\nx",
    ],
)
def test_callback_syntax(url):
    with pytest.raises(hooks.EventError):
        hooks.callback_url(url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ip", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "224.0.0.1", "::ffff:8.8.8.8"]
)
async def test_non_public_destinations_are_blocked(monkeypatch, ip):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop,
        "getaddrinfo",
        AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, 443))]),
    )
    with pytest.raises(hooks.EventError, match="not public"):
        await hooks.post_webhook("https://example.com/", "sub", "evt", b"{}", [SECRET])


def test_private_callback_requires_opt_in(monkeypatch):
    with pytest.raises(hooks.EventError):
        hooks.callback_url("http://mymessages.home.arpa/v1/webhook/telegram")
    monkeypatch.setenv("TELEGRAM_ALLOW_PRIVATE_WEBHOOKS", "1")
    target = hooks.callback_url("http://mymessages.home.arpa/v1/webhook/telegram")
    assert target.scheme == "http"
    assert target.hostname == "mymessages.home.arpa"


@pytest.mark.asyncio
async def test_private_webhook_delivery_when_allowed(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOW_PRIVATE_WEBHOOKS", "true")
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop,
        "getaddrinfo",
        AsyncMock(
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.15.18", 80))]
        ),
    )
    seen = []

    def handler(request):
        seen.append(request)
        assert request.url.host == "192.168.15.18"
        assert request.headers["host"] == "mymessages.home.arpa"
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    monkeypatch.setattr(
        hooks.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(handler)
    )
    assert await hooks.post_webhook(
        "http://mymessages.home.arpa/v1/webhook/telegram", "sub", "evt", b"{}", [SECRET]
    ) == (200, b"")
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_private_webhook_keeps_non_default_port_in_host(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOW_PRIVATE_WEBHOOKS", "1")
    loop = asyncio.get_running_loop()
    resolved = []

    async def fake_getaddrinfo(host, port, **kwargs):
        resolved.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.15.18", port))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    seen = []

    def handler(request):
        seen.append(request)
        assert request.headers["host"] == "mymessages.home.arpa:8080"
        assert request.url.host == "192.168.15.18"
        assert request.url.port == 8080
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    monkeypatch.setattr(
        hooks.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(handler)
    )
    assert await hooks.post_webhook(
        "http://mymessages.home.arpa:8080/v1/webhook/telegram",
        "sub",
        "evt",
        b"{}",
        [SECRET],
    ) == (200, b"")
    assert resolved == [("mymessages.home.arpa", 8080)]
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_private_webhook_brackets_ipv6_host(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOW_PRIVATE_WEBHOOKS", "1")
    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host, port, **kwargs):
        assert host == "fd00::1"
        return [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("fd00::1", port, 0, 0))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)

    def handler(request):
        assert request.headers["host"] == "[fd00::1]:8080"
        assert request.url.host == "fd00::1"
        assert request.url.port == 8080
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    monkeypatch.setattr(
        hooks.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(handler)
    )
    assert await hooks.post_webhook(
        "http://[fd00::1]:8080/hook", "sub", "evt", b"{}", [SECRET]
    ) == (200, b"")


@pytest.mark.asyncio
async def test_pinned_tls_and_standard_webhooks_signature(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop,
        "getaddrinfo",
        AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", 443))]),
    )
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.host == "8.8.8.8"
        assert request.headers["host"] == "receiver.example"
        assert request.extensions["sni_hostname"] == "receiver.example"
        stamp = request.headers["webhook-timestamp"]
        expected = base64.b64encode(
            hmac.digest(b"s" * 32, f"evt.{stamp}.".encode() + request.content, "sha256")
        ).decode()
        assert request.headers["webhook-signature"] == "v1," + expected
        return httpx.Response(200, stream=httpx.ByteStream(b"{}"))

    def transport(**kwargs):
        assert kwargs["trust_env"] is False
        return httpx.MockTransport(handler)

    monkeypatch.setattr(hooks.httpx, "AsyncHTTPTransport", transport)
    assert await hooks.post_webhook(
        "https://receiver.example/callback?q=1", "sub", "evt", b'{"value":1}', [SECRET]
    ) == (200, b"")
    assert len(requests) == 1


def response_json(response):
    text = response.text
    if text.startswith("event:") or text.startswith("data:"):
        text = next(line[6:] for line in text.splitlines() if line.startswith("data: "))
    return json.loads(text)


def http_headers():
    return {
        "Accept": "application/json, text/event-stream",
        **(
            {"Authorization": "Bearer " + os.environ["TELEGRAM_MCP_HTTP_TOKEN"]}
            if os.environ.get("TELEGRAM_MCP_HTTP_TOKEN")
            else {}
        ),
    }


def enabled_app(monkeypatch, authenticated=True):
    if authenticated:
        monkeypatch.setenv("TELEGRAM_MCP_HTTP_TOKEN", "t" * 32)
    server = FastMCP("events-test", stateless_http=True)

    @server.tool()
    async def ping():
        return "pong"

    return create_streamable_http_app(server)


def test_http_discovery_initialize_and_tools_with_configured_auth(monkeypatch, tmp_path):
    app = enabled_app(monkeypatch)
    headers = http_headers()
    with TestClient(app, base_url="http://localhost:8765") as client:
        body = {"jsonrpc": "2.0", "id": 1, "method": "events/list"}
        response = client.post("/mcp", headers=headers, json=body)
        assert response_json(response)["result"]["events"][0] == hooks.event_definition(
            ("poll", "push", "webhook")
        )
        discovery = client.post(
            "/mcp", headers=headers, json={**body, "method": "server/discover"}
        )
        assert (
            response_json(discovery)["result"]["capabilities"]["extensions"][
                "io.modelcontextprotocol/events"
            ]
            == {}
        )
        initialize = client.post(
            "/mcp",
            headers=headers,
            json={
                **body,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert (
            response_json(initialize)["result"]["capabilities"]["extensions"][
                "io.modelcontextprotocol/events"
            ]
            == {}
        )
        tool = client.post(
            "/mcp",
            headers=headers,
            json={**body, "method": "tools/call", "params": {"name": "ping"}},
        )
        assert "pong" in tool.text
        assert (
            client.post("/mcp", headers=headers, json={**body, "method": "tools/list"}).status_code
            == 200
        )
        denied = client.post(
            "/mcp", headers={**headers, "Origin": "https://evil.example"}, json=body
        )
        assert denied.status_code == 403


@pytest.mark.asyncio
async def test_unsubscribe_after_access_revoked_and_alias_changes(manager, receiver, monkeypatch):
    p = params(chat_id="@original")
    result = await manager.subscribe(p, "owner")
    monkeypatch.setattr(rt, "resolve_entity", AsyncMock(return_value=User(id=999)))
    renewed = await manager.subscribe(p, "owner")
    assert renewed["id"] == result["id"]
    # Refresh retains the resolved identity without following a reassigned username.
    rt.resolve_entity.assert_not_called()
    assert manager.store.rows[result["id"]]["arguments"]["chat_id"] == 123
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "123")
    monkeypatch.setattr(
        rt,
        "resolve_entity",
        AsyncMock(side_effect=AssertionError("No Telegram lookup during unsubscribe")),
    )
    p["delivery"].pop("secret")
    await manager.unsubscribe(p, "owner")
    assert not manager.store.rows


@pytest.mark.asyncio
async def test_store_rejects_concurrent_processes(manager):
    from telegram_mcp.singleton import SessionLockError

    await manager.start()
    other = hooks.MessageSubscriptions(manager.store.path)
    try:
        with pytest.raises(SessionLockError):
            await other.start()
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_expired_rows_release_quota_and_rotation_survives_refresh(
    manager, receiver, monkeypatch
):
    monkeypatch.setattr(hooks, "MAX_SUBSCRIPTIONS", 1)
    result = await manager.subscribe(params(), "owner")
    manager.store.rows[result["id"]]["expires"] = time.time() - 1
    p = params()
    p["delivery"]["url"] += "new"
    result = await manager.subscribe(p, "owner")
    p["delivery"]["secret"] = "whsec_" + base64.b64encode(b"n" * 32).decode()
    await manager.subscribe(p, "owner")
    await manager.subscribe(p, "owner")
    assert manager.store.rows[result["id"]]["previous_secret"] == SECRET
    assert len(manager.store.rows) == 1


@pytest.mark.asyncio
async def test_unknown_entity_fails_closed_for_username_blocklist(manager, receiver, monkeypatch):
    result = await manager.subscribe(params(), "owner")
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@blocked")
    assert not manager.allowed(manager.store.rows[result["id"]], record())


def test_mounted_host_checks_and_meta(monkeypatch, tmp_path):
    from starlette.applications import Starlette
    from starlette.routing import Mount

    app = enabled_app(monkeypatch)
    mounted = Starlette(routes=[Mount("/telegram", app)])
    headers = http_headers()
    with (
        TestClient(app, base_url="http://localhost:8765"),
        TestClient(mounted, base_url="http://localhost:8765") as client,
    ):
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "events/list",
            "params": {"_meta": {"progressToken": "test"}},
        }
        assert response_json(client.post("/telegram/mcp", headers=headers, json=body))["result"][
            "events"
        ]
        assert (
            client.post(
                "/telegram/mcp", headers={**headers, "Host": "evil.example"}, json=body
            ).status_code
            == 421
        )
        assert (
            client.post(
                "/telegram/mcp", headers=headers, json={**body, "method": "tools/list"}
            ).status_code
            == 200
        )


@pytest.mark.asyncio
async def test_subscription_does_not_block_normal_tool_request(monkeypatch, tmp_path):
    app = enabled_app(monkeypatch)
    service = app.app.state.telegram_webhooks
    entered = asyncio.Event()
    release = asyncio.Event()

    async def verification(*args):
        entered.set()
        await release.wait()

    monkeypatch.setattr(service, "_verify", verification)
    async with (
        app.app.router.lifespan_context(app.app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765"
        ) as client,
    ):
        headers = http_headers()
        subscribe = asyncio.create_task(
            client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "events/subscribe", "params": params()},
            )
        )
        await asyncio.wait_for(entered.wait(), 1)
        response = await asyncio.wait_for(
            client.post(
                "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "events/list"}
            ),
            1,
        )
        assert response_json(response)["result"]["events"]
        release.set()
        assert response_json(await subscribe)["result"]["id"]
    await service.close()


@pytest.mark.asyncio
async def test_http_refuses_unstarted_subscription_service(monkeypatch, tmp_path):
    app = enabled_app(monkeypatch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765"
    ) as client:
        with pytest.raises(RuntimeError, match="Task group is not initialized"):
            await client.post(
                "/mcp",
                headers=http_headers(),
                json={"jsonrpc": "2.0", "id": 1, "method": "events/subscribe", "params": params()},
            )
    assert not (tmp_path / "state" / "telegram-mcp" / "subscriptions.json").exists()


@pytest.mark.asyncio
async def test_lifespan_startup_failure_is_explicit(monkeypatch, tmp_path):
    app = enabled_app(monkeypatch)
    path = app.app.state.telegram_webhooks.store.path
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    monkeypatch.setattr(
        app.app.state.telegram_webhooks, "start", AsyncMock(side_effect=OSError("locked"))
    )
    output = []
    with pytest.raises(OSError, match="locked"):
        await app(
            {"type": "lifespan"},
            AsyncMock(return_value={"type": "lifespan.startup"}),
            AsyncMock(side_effect=output.append),
        )
    assert output[0]["type"] == "lifespan.startup.failed"


@pytest.mark.asyncio
async def test_expiration_during_refresh_replaces_pending_worker(manager, receiver, monkeypatch):
    p = params()
    result = await manager.subscribe(p, "owner")
    await manager.start()
    try:
        original_worker = manager.tasks[result["id"]]
        original_worker.cancel()
        await asyncio.gather(original_worker, return_exceptions=True)
        pending = asyncio.create_task(asyncio.sleep(100))
        manager.tasks[result["id"]] = pending
        manager.store.rows[result["id"]]["expires"] = time.time() + 0.005
        p["delivery"]["secret"] = "whsec_" + base64.b64encode(b"n" * 32).decode()

        async def verify(*args):
            await asyncio.sleep(0.02)

        monkeypatch.setattr(manager, "_verify", verify)
        manager.verified.clear()
        await manager.subscribe(p, "owner")
        assert manager.tasks[result["id"]] is not pending
        await asyncio.sleep(0)
        assert pending.cancelled()
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_max_age_does_not_change_non_replay_subscription(manager, receiver):
    p = params()
    first = await manager.subscribe(p, "owner")
    p["maxAgeMs"] = 1000
    assert (await manager.subscribe(p, "owner"))["id"] == first["id"]
    p["maxAgeMs"] = True
    with pytest.raises(hooks.EventError):
        await manager.subscribe(p, "owner")


def test_webhooks_belong_to_the_current_http_application(monkeypatch, tmp_path, receiver):
    from telegram_mcp.event_protocol import install_events

    monkeypatch.setenv("TELEGRAM_MCP_HTTP_TOKEN", "t" * 32)
    server = FastMCP("separate-apps", stateless_http=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "one"))
    first = create_streamable_http_app(server)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "two"))
    second = create_streamable_http_app(server)
    assert first.app.state.telegram_webhooks is not second.app.state.telegram_webhooks
    assert install_events(server).catalog()["events"][0]["delivery"] == ["poll", "push"]
    with TestClient(first, base_url="http://localhost:8765") as client:
        response = client.post(
            "/mcp",
            headers=http_headers(),
            json={"jsonrpc": "2.0", "id": 1, "method": "events/list"},
        )
        assert response_json(response)["result"]["events"][0]["delivery"] == [
            "poll",
            "push",
            "webhook",
        ]
        assert not first.app.state.telegram_webhooks.running
        assert not (tmp_path / "one" / "telegram-mcp" / "subscriptions.json").exists()
        subscribed = client.post(
            "/mcp",
            headers=http_headers(),
            json={"jsonrpc": "2.0", "id": 2, "method": "events/subscribe", "params": params()},
        )
        assert "result" in response_json(subscribed)
        assert first.app.state.telegram_webhooks.running
        assert not second.app.state.telegram_webhooks.running
    assert install_events(server).catalog()["events"][0]["delivery"] == ["poll", "push"]


def test_disabled_log_keeps_http_tools_working(monkeypatch, tmp_path):
    monkeypatch.setattr(events, "_EVENT_LOG_SIZE", 0)
    app = enabled_app(monkeypatch)
    headers = http_headers()
    with TestClient(app, base_url="http://localhost:8765") as client:
        response = client.post(
            "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "events/list"}
        )
        assert response_json(response)["result"] == {"resultType": "complete", "events": []}
        tool = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ping"}},
        )
        assert "pong" in tool.text
    assert not (tmp_path / "state" / "telegram-mcp" / "subscriptions.json").exists()


@pytest.mark.asyncio
async def test_failed_start_releases_store_and_workers(manager, receiver, monkeypatch):
    await manager.subscribe(params(), "owner")
    save = hooks.SubscriptionStore.save
    failed = False

    def fail_once(store):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("write failed")
        save(store)

    monkeypatch.setattr(hooks.SubscriptionStore, "save", fail_once)
    with pytest.raises(OSError, match="write failed"):
        await manager.start()
    assert not manager.running
    assert not manager.tasks
    assert manager.store_lock is None
    replacement = hooks.MessageSubscriptions(manager.store.path)
    await replacement.start()
    await replacement.close()


@pytest.mark.asyncio
async def test_webhook_principals_and_raw_arguments_are_distinct(manager, receiver):
    first = await manager.subscribe(params(), "alice")
    other = await manager.subscribe(params(), "bob")
    explicit = await manager.subscribe(params(include_outgoing=False), "alice")
    assert len({first["id"], other["id"], explicit["id"]}) == 3
    p = params()
    p["delivery"] = {"url": p["delivery"]["url"]}
    with pytest.raises(hooks.EventError) as missing:
        await manager.unsubscribe(p, "unknown-owner")
    assert missing.value.code == -32023
    await manager.unsubscribe(p, "alice")
    assert other["id"] in manager.store.rows and explicit["id"] in manager.store.rows


@pytest.mark.asyncio
async def test_anonymous_webhook_rejected_before_validation_or_io(manager, monkeypatch):
    verify = AsyncMock()
    monkeypatch.setattr(manager, "_verify", verify)
    with pytest.raises(hooks.EventError) as denied:
        await manager.subscribe({}, None)
    assert denied.value.code == -32024
    verify.assert_not_called()
    assert not manager.store.path.exists()


@pytest.mark.asyncio
async def test_verification_cache_is_owner_and_url_not_secret_or_arguments(
    manager, receiver, monkeypatch
):
    original = manager._verify
    verify = AsyncMock(side_effect=original)
    monkeypatch.setattr(manager, "_verify", verify)
    await manager.subscribe(params(), "owner")
    p = params(include_outgoing=True)
    p["delivery"]["secret"] = "whsec_" + base64.b64encode(b"r" * 32).decode()
    await manager.subscribe(p, "owner")
    assert verify.await_count == 1
    await manager.subscribe(p, "another-owner")
    assert verify.await_count == 2


@pytest.mark.asyncio
async def test_expiry_reclaims_registration_worker_and_secret(manager, receiver):
    await manager.start()
    result = await manager.subscribe(params(), "owner")
    manager.store.rows[result["id"]]["expires"] = time.time() - 1
    events._current_event_signal().set()
    try:
        await eventually(lambda: result["id"] not in manager.store.rows)
        assert result["id"] not in manager.tasks
        assert result["id"] not in manager.readers
        assert hooks.SubscriptionStore(manager.store.path).rows == {}
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, -5, None])
async def test_ttl_suggestions_are_clamped_not_rejected(manager, receiver, ttl):
    p = params()
    p["ttlMs"] = ttl
    result = await manager.subscribe(p, "owner")
    grant = manager.store.rows[result["id"]]["expires"] - time.time()
    assert 0 < grant <= hooks.MAX_TTL_MS / 1000


@pytest.mark.asyncio
async def test_restart_without_matching_owner_drops_old_callbacks(manager, receiver):
    await manager.subscribe(params(), "old-owner")
    restored = hooks.MessageSubscriptions(manager.store.path, principals={"new-owner"})
    await restored.start()
    try:
        assert not restored.store.rows and not restored.tasks
    finally:
        await restored.close()


@pytest.mark.asyncio
async def test_pending_delivery_watermark_and_independent_acknowledgement(manager, monkeypatch):
    entered = set()
    releases = {1: asyncio.Event(), 2: asyncio.Event()}
    delivery_ids = []
    bodies = []

    async def post(url, sub_id, delivery_id, body, secrets):
        data = json.loads(body)
        if data.get("type") == "verification":
            assert delivery_id.startswith("msg_verification_")
            return 200, json.dumps({"challenge": data["challenge"]}).encode()
        if data.get("type"):
            return 200, b""
        message_id = data["data"]["message_id"]
        assert delivery_id != data["eventId"]
        delivery_ids.append(delivery_id)
        bodies.append(data)
        entered.add(message_id)
        await releases[message_id].wait()
        return 200, b""

    monkeypatch.setattr(hooks, "post_webhook", post)
    await manager.start()
    p = params()
    subscription = await manager.subscribe(p, "owner")
    try:
        events._append_event(record(1))
        events._append_event(record(2))
        await eventually(lambda: entered == {1, 2})
        assert len(set(delivery_ids)) == 2
        assert all(hooks.position(b["cursor"])[0] == 0 for b in bodies)
        releases[2].set()
        await eventually(lambda: len(manager.readers[subscription["id"]]["pending"]) == 1)
        refreshed = await manager.subscribe(p, "owner")
        assert hooks.position(refreshed["cursor"])[0] == 0
        releases[1].set()
        await eventually(lambda: not manager.readers[subscription["id"]]["pending"])
        assert hooks.position((await manager.subscribe(p, "owner"))["cursor"])[0] == 2
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_410_abandons_only_one_event_and_retry_id_is_stable(manager, monkeypatch):
    attempts = []

    async def post(url, sub_id, delivery_id, body, secrets):
        data = json.loads(body)
        if data.get("type") == "verification":
            return 200, json.dumps({"challenge": data["challenge"]}).encode()
        attempts.append((delivery_id, data["data"]["message_id"]))
        return 410, b""

    monkeypatch.setattr(hooks, "post_webhook", post)
    await manager.start()
    result = await manager.subscribe(params(), "owner")
    try:
        events._append_event(record(1))
        await eventually(lambda: len(attempts) == 1)
        assert manager.store.rows[result["id"]]["expires"] > time.time()
        events._append_event(record(2))
        await eventually(lambda: len(attempts) == 2)
        assert attempts[0][0] != attempts[1][0]
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["gap", "terminated"])
async def test_control_messages_retry_stable_id_body_and_signature(
    manager, receiver, monkeypatch, kind
):
    subscribed = await manager.subscribe(params(), "owner")
    received = []

    async def post(url, sub_id, delivery_id, body, secrets):
        received.append((delivery_id, body))
        return (503 if len(received) == 1 else 204), b""

    async def sleep(delay):
        assert delay == 1

    monkeypatch.setattr(hooks, "post_webhook", post)
    monkeypatch.setattr(hooks.asyncio, "sleep", sleep)
    await manager._control(subscribed["id"], {"type": kind})
    assert len(received) == 2 and received[0] == received[1]
    assert received[0][0].startswith("msg_" + kind + "_")


@pytest.mark.asyncio
async def test_webhook_age_clipping_reports_fresh_subscribe_cursor(manager, receiver, monkeypatch):
    before = hooks.cursor(0)
    events._append_event(record(1, date="2000-01-01T00:00:00Z"))
    p = {**params(), "cursor": before, "maxAgeMs": 1}
    result = await manager.subscribe(p, "owner")
    assert result["truncated"] and result["cursor"] == hooks.cursor(events._event_seq)


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
async def test_live_event_during_verification_ignores_replay_age(
    manager, receiver, monkeypatch, resume
):
    await manager.start()

    async def verify(sub_id, delivery):
        events._append_event(record(71, date="2000-01-01T00:00:00Z"))

    monkeypatch.setattr(manager, "_verify", verify)
    p = {**params(), "maxAgeMs": 1, "cursor": hooks.cursor(events._event_seq) if resume else None}
    await manager.subscribe(p, "owner")
    for _ in range(100):
        if receiver:
            break
        await asyncio.sleep(0.001)
    assert [item[1]["data"]["message_id"] for item in receiver] == [71]


@pytest.mark.asyncio
async def test_resubscribe_during_termination_keeps_new_registration(
    manager, receiver, monkeypatch
):
    await manager.start()
    first = await manager.subscribe(params(), "owner")
    started = asyncio.Event()

    async def blocked_control(sub_id, envelope, **kwargs):
        assert envelope["type"] == "terminated"
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(manager, "_control", blocked_control)
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "123")
    events._append_event(record(1))
    await asyncio.wait_for(started.wait(), 2)
    assert manager.store.rows[first["id"]]["expires"] == 0
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS")
    renewed = await manager.subscribe(params(), "owner")
    assert renewed["id"] == first["id"]
    events._append_event(record(2))
    for _ in range(100):
        if receiver:
            break
        await asyncio.sleep(0.001)
    assert manager.store.rows[first["id"]]["expires"] > time.time()
    assert any(item[1]["data"]["message_id"] == 2 for item in receiver)


@pytest.mark.asyncio
async def test_terminal_registration_rebinds_alias_as_fresh_subscribe(
    manager, receiver, monkeypatch
):
    await manager.start()
    p = params(chat_id="@moving")
    first = await manager.subscribe(p, "owner")
    started = asyncio.Event()

    async def blocked_control(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(manager, "_control", blocked_control)
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "123")
    events._append_event(record(1))
    await asyncio.wait_for(started.wait(), 2)
    monkeypatch.setattr(rt, "resolve_entity", AsyncMock(return_value=User(id=999)))
    renewed = await manager.subscribe(p, "owner")
    assert first["id"] == renewed["id"]
    assert manager.store.rows[first["id"]]["arguments"]["chat_id"] == 999


@pytest.mark.asyncio
@pytest.mark.parametrize("modern", [False, True])
async def test_chatgpt_events_webhook_lifecycle(monkeypatch, tmp_path, modern):
    monkeypatch.setenv("TELEGRAM_MCP_CHATGPT_EVENTS", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    app = enabled_app(monkeypatch)
    deliveries = []

    async def callback(url, sub_id, delivery_id, body, secrets):
        event = json.loads(body)
        if event.get("type") == "verification":
            return 200, json.dumps({"challenge": event["challenge"]}).encode()
        deliveries.append((sub_id, delivery_id, event))
        return 204, b""

    monkeypatch.setattr(hooks, "post_webhook", callback)
    async with (
        app.app.router.lifespan_context(app.app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765"
        ) as client,
    ):

        async def call(method, arguments=None):
            headers = http_headers()
            if modern:
                headers["MCP-Protocol-Version"] = "2026-07-28"
                headers["Mcp-Method"] = method
                if arguments and "name" in arguments:
                    headers["Mcp-Name"] = arguments["name"]
            return response_json(
                await client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": method,
                        "params": arguments or {},
                    },
                )
            )["result"]

        initialization = (
            await call("server/discover")
            if modern
            else await call(
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            )
        )
        assert initialization["capabilities"]["events"] == {}
        assert (await call("events/list"))["events"][0]["delivery"] == ["webhook"]

        arguments = params()
        sub_id = (await call("events/subscribe", arguments))["id"]
        service = app.app.state.telegram_webhooks
        await service._control(sub_id, {"type": "gap", "cursor": None})
        await service._control(sub_id, {"type": "terminated", "error": {"code": -32024}})
        events._append_event(record(1, out=True))
        events._append_event(record(2, chat_id=456))
        events._append_event(record(3))
        await eventually(lambda: len(deliveries) == 1)
        received_sub, header_id, event = deliveries[0]
        assert received_sub == sub_id
        assert header_id == event["eventId"]
        assert event["data"]["message_id"] == 3
        assert set(event["data"]) == {"account", "chat_id", "message_id", "timestamp"}
        assert not event.get("type")

        arguments["delivery"].pop("secret")
        for _ in range(2):
            result = await call("events/unsubscribe", arguments)
            assert not (set(result) - {"resultType"})
        assert sub_id not in service.store.rows


def test_chatgpt_events_not_advertised_without_http_auth(monkeypatch):
    monkeypatch.setenv("TELEGRAM_MCP_CHATGPT_EVENTS", "1")
    monkeypatch.delenv("TELEGRAM_MCP_HTTP_TOKEN", raising=False)
    with TestClient(
        enabled_app(monkeypatch, authenticated=False), base_url="http://localhost:8765"
    ) as client:
        response = client.post(
            "/mcp",
            headers=http_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert "events" not in response_json(response)["result"]["capabilities"]


@pytest.mark.asyncio
async def test_every_delivery_outcome_is_logged(manager, receiver, monkeypatch, caplog):
    sub = await manager.subscribe(params(), "owner")
    statuses = iter([429, 202])

    async def post(*args):
        return next(statuses), b""

    async def no_sleep(_):
        return None

    monkeypatch.setattr(hooks, "post_webhook", post)
    monkeypatch.setattr(hooks.asyncio, "sleep", no_sleep)
    caplog.set_level("INFO", logger=hooks.__name__)
    await manager._send_delivery(sub["id"], "evt_1", b"{}", record(1))
    lines = [r.getMessage() for r in caplog.records if "delivery" in r.getMessage()]
    assert any("evt_1" in m and "status=429" in m and "retry" in m for m in lines)
    assert any("evt_1" in m and "status=202" in m and "delivered" in m for m in lines)
    assert all(SECRET not in m and "receiver.example/callback" not in m for m in lines)

    caplog.clear()
    await manager._send_delivery(sub["id"], "evt_2", b"{}", record(2, chat_id=999))
    assert any("evt_2" in r.getMessage() and "skipped" in r.getMessage() for r in caplog.records)


@pytest.fixture
def chatgpt_manager(tmp_path):
    return hooks.MessageSubscriptions(
        tmp_path / "private" / "subscriptions.json", chatgpt_compat=True
    )


@pytest.mark.asyncio
async def test_chatgpt_refresh_reports_restart_gap(chatgpt_manager, receiver):
    first = await chatgpt_manager.subscribe(params(), "owner")
    assert not first["truncated"]
    restored = hooks.MessageSubscriptions(chatgpt_manager.store.path, chatgpt_compat=True)
    await restored.start()
    try:
        # An event sent after the restart gives the client a current cursor,
        # so the cursor alone no longer reveals the gap.
        events._append_event(record())
        await eventually(lambda: len(receiver) == 1)
        refresh = {**params(), "cursor": receiver[0][1]["cursor"]}
        result = await restored.subscribe(refresh, "owner")
        assert result["id"] == first["id"]
        assert result["truncated"]
        # The report must not rewind the live worker or repeat its deliveries.
        events._append_event(record(2))
        await eventually(lambda: len(receiver) == 2)
        assert [data["data"]["message_id"] for _, data, _ in receiver] == [1, 2]
    finally:
        await restored.close()


@pytest.mark.asyncio
async def test_chatgpt_refresh_reports_overflow_during_slow_delivery(chatgpt_manager, monkeypatch):
    monkeypatch.setattr(events, "_event_log", deque(maxlen=2))
    release = asyncio.Event()
    started = asyncio.Event()
    delivered = []
    controls = []

    async def post(url, sub_id, delivery_id, body, secrets):
        data = json.loads(body)
        if data.get("type") == "verification":
            return 200, json.dumps({"challenge": data["challenge"]}).encode()
        if "type" in data:
            controls.append(data)
            return 200, b""
        started.set()
        await release.wait()
        delivered.append(data)
        return 200, b""

    monkeypatch.setattr(hooks, "post_webhook", post)
    await chatgpt_manager.start()
    try:
        await chatgpt_manager.subscribe(params(), "owner")
        events._append_event(record(1))
        await asyncio.wait_for(started.wait(), 2)
        for message_id in (2, 3, 4):
            events._append_event(record(message_id))
        release.set()
        await eventually(lambda: len(delivered) == 3)
        assert sorted(event["data"]["message_id"] for event in delivered) == [1, 3, 4]
        refresh = {**params(), "cursor": hooks.cursor(events._event_seq)}
        assert (await chatgpt_manager.subscribe(refresh, "owner"))["truncated"]
        assert controls == []
    finally:
        release.set()
        await chatgpt_manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_cursor", [False, True])
async def test_chatgpt_resubscribe_reports_termination(
    chatgpt_manager, receiver, monkeypatch, with_cursor
):
    await chatgpt_manager.start()
    try:
        first = await chatgpt_manager.subscribe(params(), "owner")
        monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "123")
        events._append_event(record(1))
        await eventually(lambda: first["id"] not in chatgpt_manager.store.rows)
        refresh = {**params(), **({"cursor": first["cursor"]} if with_cursor else {})}
        with pytest.raises(hooks.EventError) as denied:
            await chatgpt_manager.subscribe(refresh, "owner")
        assert denied.value.code == -32024

        monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS")
        result = await chatgpt_manager.subscribe(refresh, "owner")
        assert result["id"] == first["id"]
        assert result["truncated"]
        events._append_event(record(2))
        expected = [1, 2] if with_cursor else [2]
        await eventually(lambda: len(receiver) == len(expected))
        assert sorted(data["data"]["message_id"] for _, data, _ in receiver) == expected
    finally:
        await chatgpt_manager.close()


@pytest.mark.asyncio
async def test_chatgpt_gap_report_survives_a_lost_response_then_clears(
    chatgpt_manager, receiver, monkeypatch
):
    await chatgpt_manager.subscribe(params(), "owner")
    restored = hooks.MessageSubscriptions(chatgpt_manager.store.path, chatgpt_compat=True)
    await restored.start()
    try:
        assert (await restored.subscribe(params(), "owner"))["truncated"]
        # The client may never have received that response and retries.
        assert (await restored.subscribe(params(), "owner"))["truncated"]
        now = time.time()
        monkeypatch.setattr(hooks.time, "time", lambda: now + 300)
        assert not (await restored.subscribe(params(), "owner"))["truncated"]
    finally:
        await restored.close()


@pytest.mark.asyncio
async def test_chatgpt_failed_refresh_keeps_the_gap_report(chatgpt_manager, receiver, monkeypatch):
    await chatgpt_manager.subscribe(params(), "owner")
    restored = hooks.MessageSubscriptions(chatgpt_manager.store.path, chatgpt_compat=True)
    await restored.start()
    try:
        save = restored.store.save

        def fail_save():
            raise OSError("write failed")

        monkeypatch.setattr(restored.store, "save", fail_save)
        with pytest.raises(OSError, match="write failed"):
            await restored.subscribe(params(), "owner")
        now = time.time()
        monkeypatch.setattr(hooks.time, "time", lambda: now + 300)
        monkeypatch.setattr(restored.store, "save", save)
        assert (await restored.subscribe(params(), "owner"))["truncated"]
    finally:
        await restored.close()


@pytest.mark.asyncio
async def test_chatgpt_unsubscribe_discards_the_gap_report(chatgpt_manager, receiver):
    await chatgpt_manager.subscribe(params(), "owner")
    restored = hooks.MessageSubscriptions(chatgpt_manager.store.path, chatgpt_compat=True)
    await restored.start()
    try:
        p = params()
        p["delivery"].pop("secret")
        await restored.unsubscribe(p, "owner")
        assert not (await restored.subscribe(params(), "owner"))["truncated"]
    finally:
        await restored.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [None, 86_400_000])
async def test_chatgpt_lifetime_bounds_time_to_detect_a_gap(chatgpt_manager, receiver, ttl):
    result = await chatgpt_manager.subscribe({**params(), "ttlMs": ttl}, "owner")
    remaining = chatgpt_manager.store.rows[result["id"]]["expires"] - time.time()
    assert 0 < remaining <= 900
