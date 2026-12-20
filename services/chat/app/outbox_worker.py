"""One publisher, ordered batches. No SQL transaction spans an AMQP operation."""
import asyncio
import os
from . import outbox_metrics as metrics

from .broker import Broker
from .cache import CACHE_UNAVAILABLE, HistoryCache
from .config import BrokerSettings, CacheSettings, DatabaseSettings, integer
from .models import MessageCreated
from .runtime import close_resource, log, run_worker
from .storage import Storage


class Breaker:
    def __init__(self):
        self.failures = 0

    @property
    def probing(self):
        return self.failures >= 3

    def failed(self):
        self.failures += 1
        if not self.probing:
            return 2
        return min(30, 5 * 2 ** min(3, self.failures - 3))

    def confirmed(self):
        self.failures = 0


async def publish_batch(storage, cache, broker, rows, breaker):
    confirmed = []
    try:
        for row in rows:
            # Do not overtake a deferred event. Retry only after its deadline.
            if not row["due"]:
                break
            event = MessageCreated.model_validate_json(row["payload"])
            try:
                async with asyncio.timeout(0.5):
                    await cache.invalidate_previous(event.message.dialog_id, event.message.seq)
            except CACHE_UNAVAILABLE as exc:
                log("cache_invalidation_deferred", error_type=type(exc).__name__)
            try:
                await broker.publish(row["payload"], event)
            except Exception as exc:
                metrics.errors.inc()
                await storage.defer_event(row["id"], row["attempts"], type(exc).__name__)
                log("outbox_retry", event_id=event.event_id, error_type=type(exc).__name__)
                raise
            confirmed.append(row["id"])
            metrics.published.inc()
            breaker.confirmed()
            metrics.state.set(0)
            log("event_published", event_id=event.event_id, message_id=event.message.message_id,
                dialog_id=event.message.dialog_id, seq=event.message.seq)
    finally:
        # If this write fails, redelivery uses the same event IDs.
        await storage.mark_batch(confirmed)


async def main():
    database = DatabaseSettings.from_env(worker=True)
    settings = BrokerSettings.from_env()
    cache = HistoryCache.connect(CacheSettings.from_env())
    size = integer("OUTBOX_BATCH_SIZE", 50, 500)
    breaker = Breaker()
    storage = broker = None
    monitor = metrics.start(lambda: storage) if os.getenv("OUTBOX_METRICS") == "1" else None
    try:
        while True:
            try:
                if storage is None:
                    storage = await Storage.connect(database)
                rows = await storage.pending_batch(1 if breaker.probing else size)
                if not rows or not rows[0]["due"]:
                    await asyncio.sleep(0.5)
                    continue
            except Exception as exc:
                log("outbox_storage_wait", error_type=type(exc).__name__)
                await close_resource(storage)
                storage = None
                await asyncio.sleep(2)
                continue
            try:
                if breaker.probing:
                    metrics.state.set(2)
                if broker is None:
                    broker = await Broker.connect(settings, "outbox")
                    log("outbox_started")
                await publish_batch(storage, cache, broker, rows, breaker)
            except Exception as exc:
                if broker is None:
                    metrics.errors.inc()
                delay = breaker.failed()
                metrics.state.set(int(breaker.probing))
                log("outbox_waiting", error_type=type(exc).__name__,
                    state="open" if breaker.probing else "closed", retry_in=delay)
                await close_resource(broker)
                broker = None
                await asyncio.sleep(delay)
    finally:
        if monitor:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        await close_resource(broker)
        await close_resource(cache)
        await close_resource(storage)


if __name__ == "__main__":
    run_worker(main)
