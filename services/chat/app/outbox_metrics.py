"""Snapshot the queue off the HTTP scrape path."""
import asyncio
from prometheus_client import CollectorRegistry, Counter, Gauge, start_http_server

registry = CollectorRegistry()


def metric(kind, key, description):
    return kind("messenger_outbox_" + key, description, registry=registry)


published = metric(Counter, "published_total", "Broker confirmations")
errors = metric(Counter, "publish_errors_total", "Broker connect or publish failures")
state = metric(Gauge, "circuit_breaker_state", "Closed=0, open=1, half-open=2")
pending = metric(Gauge, "pending_events", "Unpublished events")
age = metric(Gauge, "oldest_event_age_seconds", "Age of oldest unpublished event")
pressure = metric(Gauge, "backpressure_active", "Queue reached Chat admission threshold")


def unknown():
    for value in (pending, age, pressure):
        value.set(float("nan"))


async def sample(get_storage):
    while True:
        try:
            storage = get_storage()
            if storage is None:
                unknown()
            else:
                async with asyncio.timeout(2):
                    count, seconds = await storage.pool.fetchrow("""
                        SELECT count(*), coalesce(extract(epoch FROM
                            now() - min(created_at)), 0)::float8
                        FROM outbox_events WHERE published_at IS NULL
                    """)
                pending.set(count)
                age.set(max(seconds, 0))
                pressure.set(int(count >= storage.pending_limit))
        except Exception:
            unknown()
        await asyncio.sleep(10)


def start(get_storage):
    unknown()
    start_http_server(9103, registry=registry)
    return asyncio.create_task(sample(get_storage))
