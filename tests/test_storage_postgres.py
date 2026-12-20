"""Optional real-PostgreSQL checks. Each test owns an isolated temporary schema.

Set TEST_PG_DSN to a disposable test database where the role can create schemas.
The regular Compose acceptance script needs no TEST_PG_DSN.
"""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from app.errors import AppError
from app.models import MessageCreate, MessageCreated
from app.storage import Storage
from conftest import A, B, C, DIALOG

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not os.getenv("TEST_PG_DSN"), reason="TEST_PG_DSN is not configured")


@pytest.fixture
async def storage():
    schema = "test_step3_" + uuid4().hex
    admin = await asyncpg.connect(os.environ["TEST_PG_DSN"])
    pool = None
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        await admin.execute(f'SET search_path TO "{schema}"')
        await admin.execute((ROOT / "infra/postgres/migrations/001_chat_core.sql").read_text())
        await admin.execute((ROOT / "infra/postgres/fixtures/step3_dialog.sql").read_text())
        pool = await asyncpg.create_pool(
            os.environ["TEST_PG_DSN"], min_size=1, max_size=5,
            server_settings={"search_path": schema}, command_timeout=5,
        )
        yield Storage(pool, timeout=5)
    finally:
        if pool is not None:
            await pool.close()
        await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await admin.close()


async def test_duplicate_race_creates_one_message_and_event(storage):
    data = MessageCreate(client_message_id=uuid4(), text="same request")
    results = await asyncio.gather(*(storage.create_message(DIALOG, A, data) for _ in range(2)))
    assert sorted(created for _, created in results) == [False, True]
    assert len({message.message_id for message, _ in results}) == 1
    async with storage.pool.acquire() as connection:
        assert await connection.fetchval("SELECT count(*) FROM messages") == 1
        assert await connection.fetchval("SELECT count(*) FROM outbox_events") == 1
        event = MessageCreated.model_validate_json(await connection.fetchval("SELECT payload FROM outbox_events"))
        assert event.message == results[0][0]


async def test_twenty_concurrent_messages_get_contiguous_sequence(storage):
    results = await asyncio.gather(*(
        storage.create_message(DIALOG, A, MessageCreate(client_message_id=uuid4(), text=str(i)))
        for i in range(20)
    ))
    assert all(created for _, created in results)
    assert sorted(message.seq for message, _ in results) == list(range(1, 21))
    first = await storage.history(DIALOG, 20, 7)
    second = await storage.history(DIALOG, 20, 7, before_seq=first.next_cursor)
    assert [m.seq for m in first.items] == list(range(20, 13, -1))
    assert [m.seq for m in second.items] == list(range(13, 6, -1))
    newest = await storage.history(DIALOG, 20, 7, after_seq=17)
    assert [m.seq for m in newest.items] == [18, 19, 20]
    assert newest.next_cursor is None and not newest.has_more


async def test_outbox_failure_rolls_back_message_and_sequence(storage):
    async with storage.pool.acquire() as connection:
        await connection.execute("ALTER TABLE outbox_events ADD CONSTRAINT force_error CHECK (false)")
    with pytest.raises(asyncpg.CheckViolationError):
        await storage.create_message(DIALOG, A, MessageCreate(client_message_id=uuid4(), text="rollback"))
    async with storage.pool.acquire() as connection:
        assert await connection.fetchval("SELECT count(*) FROM messages") == 0
        assert await connection.fetchval("SELECT last_seq FROM dialogs WHERE dialog_id=$1", DIALOG) == 0


async def test_unauthorized_and_reused_key(storage):
    data = MessageCreate(client_message_id=uuid4(), text="original")
    with pytest.raises(AppError) as denied:
        await storage.create_message(DIALOG, C, data)
    assert denied.value.status == 404
    await storage.create_message(DIALOG, A, data)
    with pytest.raises(AppError) as conflict:
        await storage.create_message(DIALOG, A, data.model_copy(update={"text": "changed"}))
    assert conflict.value.status == 409


async def test_same_key_in_two_dialogs_rolls_back_losing_dialog(storage):
    other = uuid4()
    pair = sorted([A, C])
    async with storage.pool.acquire() as connection:
        await connection.execute(
            "INSERT INTO dialogs (dialog_id, participant_a, participant_b) VALUES ($1,$2,$3)",
            other, *pair,
        )
    data = MessageCreate(client_message_id=uuid4(), text="race across dialogs")
    results = await asyncio.gather(
        storage.create_message(DIALOG, A, data), storage.create_message(other, A, data),
        return_exceptions=True,
    )
    failures = [result for result in results if isinstance(result, AppError)]
    assert len(failures) == 1 and failures[0].status == 409
    async with storage.pool.acquire() as connection:
        assert await connection.fetchval("SELECT count(*) FROM messages") == 1
        assert await connection.fetchval("SELECT sum(last_seq) FROM dialogs") == 1
