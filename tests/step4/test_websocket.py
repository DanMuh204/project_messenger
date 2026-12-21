import asyncio
import json
import time
from contextlib import asynccontextmanager, suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from delivery_app.auth import Verifier
from delivery_app.config import Settings
from delivery_app.connections import Connections
from delivery_app.events import process
from delivery_app.main import create_app
from delivery_app.models import MessageCreated


@pytest.fixture
def delivery(keys):
    app = create_app()
    app.state.settings = Settings(keys.directory / "jwt-public.pem", auth_timeout=0.5)
    app.state.verifier = Verifier(app.state.settings)
    app.state.connections = Connections(app.state.settings)
    app.state.connections.ready = True
    return app


class Socket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()

    async def frame(self, data):
        await self.incoming.put({"type": "websocket.receive", "text": json.dumps(data)})

    async def next(self):
        return await asyncio.wait_for(self.outgoing.get(), 3)


@asynccontextmanager
async def socket(app, origin="http://127.0.0.1:8000"):
    ws = Socket()
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "path": "/ws",
        "raw_path": b"/ws",
        "scheme": "ws",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"origin", origin.encode())],
        "client": ("127.0.0.1", 10000),
        "server": ("127.0.0.1", 8000),
        "subprotocols": [],
        "state": {},
    }
    await ws.incoming.put({"type": "websocket.connect"})
    task = asyncio.create_task(app(scope, ws.incoming.get, ws.outgoing.put))
    try:
        yield ws
    finally:
        await ws.incoming.put({"type": "websocket.disconnect", "code": 1000})
        try:
            await asyncio.wait_for(task, 3)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def test_auth_first_ready_then_participant_events(delivery, keys, event):
    async with socket(delivery) as ws:
        assert (await ws.next())["type"] == "websocket.accept"
        assert delivery.state.connections.users == {}
        await delivery.state.connections.broadcast(event)
        assert ws.outgoing.empty()
        await ws.frame({"type": "auth", "access_token": keys.token()})
        assert json.loads((await ws.next())["text"])["type"] == "ready"
        await delivery.state.connections.broadcast(event)
        assert json.loads((await ws.next())["text"])["message"]["message_id"] == str(
            event.message.message_id
        )
        await ws.frame({"type": "ping"})
        assert json.loads((await ws.next())["text"]) == {"type": "pong"}
    assert not delivery.state.connections.users
    assert delivery.state.connections.accepted == 0


@pytest.mark.parametrize(
    "frame",
    [
        {"type": "ping"},
        {"type": "auth", "access_token": "invalid"},
        {"type": "auth", "access_token": 42},
        ["not", "object"],
    ],
)
async def test_invalid_auth_frame_closes(delivery, frame):
    async with socket(delivery) as ws:
        await ws.next()
        await ws.frame(frame)
        assert (await ws.next())["code"] == 1008
    assert not delivery.state.connections.users


async def test_auth_timeout(delivery):
    async with socket(delivery) as ws:
        await ws.next()
        assert (await ws.next())["code"] == 1008


async def test_bad_origin_and_broker_unavailable(delivery):
    async with socket(delivery, "https://attacker.example") as ws:
        assert (await ws.next()) == {
            "type": "websocket.close",
            "code": 1008,
            "reason": "",
        }
    delivery.state.connections.ready = False
    async with socket(delivery) as ws:
        assert (await ws.next())["code"] == 1013


async def test_expiration_and_no_message_send_over_ws(delivery, keys):
    async with socket(delivery) as ws:
        await ws.next()
        await ws.frame(
            {"type": "auth", "access_token": keys.token(exp=int(time.time()) - 1)}
        )
        assert (await ws.next())["code"] == 4001
    async with socket(delivery) as ws:
        await ws.next()
        await ws.frame({"type": "auth", "access_token": keys.token()})
        await ws.next()
        await ws.frame({"type": "message", "text": "not supported"})
        assert (await ws.next())["code"] == 1008


async def test_open_connection_expires_and_broker_loss_closes(delivery, keys):
    async with socket(delivery) as ws:
        await ws.next()
        await ws.frame(
            {"type": "auth", "access_token": keys.token(exp=int(time.time()) + 2)}
        )
        assert json.loads((await ws.next())["text"])["type"] == "ready"
        assert (await ws.next())["code"] == 4001
    async with socket(delivery) as ws:
        await ws.next()
        await ws.frame({"type": "auth", "access_token": keys.token()})
        await ws.next()
        await delivery.state.connections.offline()
        assert (await ws.next())["code"] == 1013
    assert not delivery.state.connections.ready
    assert not delivery.state.connections.users


async def test_multiple_tabs_isolation_and_slow_client(delivery, event):
    manager = delivery.state.connections
    a, b = event.participant_ids
    from uuid import uuid4

    connections = [
        manager.add(SimpleNamespace(close=AsyncMock()), user, time.time() + 10)
        for user in (a, a, b, uuid4())
    ]
    for connection in connections:
        connection.queue.get_nowait()  # ready always precedes events
    await manager.broadcast(event)
    assert [c.queue.qsize() for c in connections] == [1, 1, 1, 0]
    slow = connections[0]
    slow.queue = asyncio.Queue(1)
    slow.queue.put_nowait("already full")
    await manager.broadcast(event)
    assert slow.closed
    slow.socket.close.assert_awaited_once_with(code=1013)
    assert slow not in manager.users[a]
    assert not connections[1].closed


async def test_event_validation_ack_and_requeue(delivery, event):
    # Both services parse exactly the same existing v1 event.
    parsed = MessageCreated.model_validate_json(event.model_dump_json())
    assert parsed.model_dump(mode="json") == event.model_dump(mode="json")
    incoming = SimpleNamespace(
        body=event.model_dump_json().encode(), ack=AsyncMock(), reject=AsyncMock()
    )
    await process(incoming, delivery.state.connections)
    incoming.ack.assert_awaited_once()
    incoming.reject.assert_not_awaited()
    invalid = SimpleNamespace(
        body=b'{"version":2}', ack=AsyncMock(), reject=AsyncMock()
    )
    await process(invalid, delivery.state.connections)
    invalid.reject.assert_awaited_once_with(requeue=False)
    invalid.ack.assert_not_awaited()
    failing = SimpleNamespace(
        broadcast=AsyncMock(side_effect=RuntimeError("temporary"))
    )
    with pytest.raises(RuntimeError):
        await process(incoming, failing)
    incoming.reject.assert_awaited_once_with(requeue=True)


async def test_slow_send_is_cancelled_before_socket_close(delivery, event):
    started = asyncio.Event()

    async def blocked(data):
        started.set()
        await asyncio.Event().wait()

    ws = SimpleNamespace(send_json=blocked, close=AsyncMock())
    connection = delivery.state.connections.add(
        ws, event.participant_ids[0], time.time() + 60
    )
    sending = asyncio.create_task(connection.send())
    await asyncio.wait_for(started.wait(), 1)
    await connection.close(1013)
    await asyncio.gather(sending, return_exceptions=True)
    assert sending.cancelled()
    ws.close.assert_awaited_once_with(code=1013)
