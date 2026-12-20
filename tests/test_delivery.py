from types import SimpleNamespace
from unittest.mock import AsyncMock

from pamqp.commands import Basic
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.broker import Broker
from app.config import BrokerSettings
from app.consumer import process_message
from app.outbox_worker import publish_batch, Breaker


async def test_invalidation_publish_mark_order(event):
    calls = []

    async def invalidate(*args):
        calls.append("invalidate")

    async def publish(*args):
        calls.append("publish")

    async def mark(*args):
        calls.append("mark")

    row = {"due": True, "id": 5, "payload": event.model_dump_json()}
    await publish_batch(
        SimpleNamespace(mark_batch=mark),
        SimpleNamespace(invalidate_previous=invalidate),
        SimpleNamespace(publish=publish),
        [row],
        Breaker(),
    )
    assert calls == ["invalidate", "publish", "mark"]


async def test_cache_failure_does_not_block_publication(event):
    storage = SimpleNamespace(mark_batch=AsyncMock(), defer_event=AsyncMock())
    cache = SimpleNamespace(
        invalidate_previous=AsyncMock(side_effect=RedisConnectionError())
    )
    broker = SimpleNamespace(publish=AsyncMock())
    await publish_batch(
        storage,
        cache,
        broker,
        [{"id": 1, "attempts": 0, "due": True, "payload": event.model_dump_json()}],
        Breaker(),
    )
    broker.publish.assert_awaited_once()
    storage.mark_batch.assert_awaited_once_with([1])


async def test_broker_failure_does_not_mark_publication(event):
    storage = SimpleNamespace(mark_batch=AsyncMock(), defer_event=AsyncMock())
    cache = SimpleNamespace(invalidate_previous=AsyncMock())
    broker = SimpleNamespace(publish=AsyncMock(side_effect=TimeoutError()))
    with pytest.raises(TimeoutError):
        await publish_batch(
            storage,
            cache,
            broker,
            [{"id": 1, "attempts": 0, "due": True, "payload": event.model_dump_json()}],
            Breaker(),
        )
    storage.mark_batch.assert_awaited_once_with([])
    storage.defer_event.assert_awaited_once()


@pytest.mark.parametrize("confirmation", [None, False])
async def test_broker_rejects_missing_confirm(event, confirmation):
    exchange = SimpleNamespace(publish=AsyncMock(return_value=confirmation))
    channel = SimpleNamespace(ready=AsyncMock())
    broker = Broker(
        None, channel, exchange, None, BrokerSettings("host", 5672, "user", "test")
    )
    with pytest.raises(RuntimeError):
        await broker.publish(event.model_dump_json(), event)
    assert exchange.publish.call_args.kwargs["mandatory"] is True


async def test_confirmed_publication_keeps_event_identity(event):
    exchange = SimpleNamespace(
        publish=AsyncMock(return_value=Basic.Ack(delivery_tag=1))
    )
    broker = Broker(
        None,
        SimpleNamespace(ready=AsyncMock()),
        exchange,
        None,
        BrokerSettings("host", 5672, "user", "test"),
    )
    payload = event.model_dump_json()
    await broker.publish(payload, event)
    message = exchange.publish.call_args.args[0]
    assert message.body == payload.encode()
    assert message.message_id == str(event.event_id)
    assert message.delivery_mode == 2


async def test_consumer_ack_after_processing(event, monkeypatch):
    calls = []
    incoming = SimpleNamespace(
        body=event.model_dump_json().encode(),
        redelivered=False,
        ack=AsyncMock(),
        reject=AsyncMock(),
    )
    monkeypatch.setattr("app.consumer.log", lambda *args, **kwargs: calls.append("log"))

    async def ack():
        calls.append("ack")

    incoming.ack.side_effect = ack
    await process_message(incoming)
    assert calls == ["log", "ack"]
    incoming.reject.assert_not_awaited()


@pytest.mark.parametrize("payload", [b"not json", b"{}", b'{"version":2}'])
async def test_poison_event_rejected_without_requeue(payload):
    incoming = SimpleNamespace(
        body=payload, redelivered=False, ack=AsyncMock(), reject=AsyncMock()
    )
    await process_message(incoming)
    incoming.reject.assert_awaited_once_with(requeue=False)
    incoming.ack.assert_not_awaited()


async def test_processing_failure_does_not_ack(event, monkeypatch):
    incoming = SimpleNamespace(
        body=event.model_dump_json().encode(),
        redelivered=False,
        ack=AsyncMock(),
        reject=AsyncMock(),
    )

    def fail(*args, **kwargs):
        raise RuntimeError("processing failed")

    monkeypatch.setattr("app.consumer.log", fail)
    with pytest.raises(RuntimeError):
        await process_message(incoming)
    incoming.ack.assert_not_awaited()
