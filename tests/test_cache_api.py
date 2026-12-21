from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fakeredis.aioredis import FakeRedis
import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.cache import HistoryCache, history_key
from app.errors import AppError
from app.main import create_app
from app.models import HistoryPage
from conftest import DIALOG


@pytest.fixture
async def client(keys, event):
    redis = FakeRedis(decode_responses=True)
    cache = HistoryCache(redis)
    page = HistoryPage(items=[event.message], has_more=False)
    storage = SimpleNamespace(
        get_dialog=AsyncMock(return_value={"last_seq": 1}),
        history=AsyncMock(return_value=page),
        ping=AsyncMock(),
        create_message=AsyncMock(return_value=(event.message, True)),
    )
    application = create_app()
    application.state.storage = storage
    application.state.cache = cache
    application.state.verifier = keys.verifier
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        http.headers["Authorization"] = "Bearer " + keys.tokens["USER_A_TOKEN"]
        yield SimpleNamespace(http=http, storage=storage, cache=cache, event=event)
    await cache.close()


async def test_cache_miss_hit_and_ttl(client):
    first = await client.http.get(f"/dialogs/{DIALOG}/messages")
    second = await client.http.get(f"/dialogs/{DIALOG}/messages")
    assert first.status_code == second.status_code == 200
    assert first.headers["X-Cache"] == "MISS"
    assert second.headers["X-Cache"] == "HIT"
    assert first.json() == second.json()
    assert client.storage.history.await_count == 1
    assert client.storage.get_dialog.await_count == 2
    assert 0 < await client.cache.client.ttl(history_key(DIALOG, 1)) <= 60


async def test_unauthorized_cannot_read_warm_cache(client):
    await client.http.get(f"/dialogs/{DIALOG}/messages")
    client.storage.get_dialog.side_effect = AppError(404, "dialog_not_found", "Dialog not found")
    client.cache.get = AsyncMock(side_effect=AssertionError("Cache must not be accessed"))
    response = await client.http.get(f"/dialogs/{DIALOG}/messages")
    assert response.status_code == 404
    client.cache.get.assert_not_awaited()


async def test_cache_failure_returns_history(client):
    client.cache.client.hget = AsyncMock(side_effect=RedisConnectionError("offline"))
    response = await client.http.get(f"/dialogs/{DIALOG}/messages")
    assert response.status_code == 200 and response.headers["X-Cache"] == "BYPASS"


async def test_delayed_old_cache_refill_cannot_hide_new_message(client):
    old_page = HistoryPage(items=[client.event.message], has_more=False)
    new_message = client.event.message.model_copy(update={"message_id": uuid4(), "seq": 2})
    new_page = HistoryPage(items=[new_message, client.event.message], has_more=False)
    await client.cache.invalidate_previous(DIALOG, 2)
    # Simulate a stale request finishing after invalidation.
    await client.cache.put(DIALOG, 1, 20, old_page)
    client.storage.get_dialog.return_value = {"last_seq": 2}
    client.storage.history.return_value = new_page
    response = await client.http.get(f"/dialogs/{DIALOG}/messages")
    assert response.headers["X-Cache"] == "MISS"
    assert response.json()["items"][0]["seq"] == 2


async def test_invalidation_removes_all_limits(client):
    page = HistoryPage(items=[client.event.message], has_more=False)
    await client.cache.put(DIALOG, 1, 20, page)
    await client.cache.put(DIALOG, 1, 100, page)
    await client.cache.invalidate_previous(DIALOG, 2)
    assert not await client.cache.client.exists(history_key(DIALOG, 1))


async def test_cursor_bypasses_cache(client):
    client.cache.get = AsyncMock(side_effect=AssertionError("Cursor must bypass cache"))
    response = await client.http.get(f"/dialogs/{DIALOG}/messages?after_seq=0&limit=7")
    assert response.status_code == 200 and response.headers["X-Cache"] == "BYPASS"
    client.storage.history.assert_awaited_once_with(DIALOG, 1, 7, None, 0)


@pytest.mark.parametrize("query", ["?limit=0", "?limit=101", "?before_seq=1&after_seq=0", "?after_seq=-1"])
async def test_query_errors_are_uniform(client, query):
    response = await client.http.get(f"/dialogs/{DIALOG}/messages{query}")
    assert response.status_code == 422
    assert set(response.json()) == {"code", "message"}


async def test_post_status_and_body(client):
    body = {"client_message_id": str(uuid4()), "text": "hi"}
    response = await client.http.post(f"/dialogs/{DIALOG}/messages", json=body)
    assert response.status_code == 201
    assert response.json()["message_id"] == str(client.event.message.message_id)
    client.storage.create_message.return_value = (client.event.message, False)
    assert (await client.http.post(f"/dialogs/{DIALOG}/messages", json=body)).status_code == 200


async def test_missing_token(client):
    client.http.headers.pop("Authorization")
    response = await client.http.get(f"/dialogs/{DIALOG}/messages")
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    client.storage.get_dialog.assert_not_awaited()


async def test_database_outage_reports_503(client):
    client.storage.ping.side_effect = TimeoutError()
    response = await client.http.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["code"] == "database_unavailable"


async def test_liveness_and_hello_unchanged(client):
    assert (await client.http.get("/health/live")).json() == {"status": "ok"}
    assert (await client.http.get("/hello")).json() == {"service": "chat", "message": "Hello, world!"}
