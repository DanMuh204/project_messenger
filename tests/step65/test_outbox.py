import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'services/chat'))
import asyncpg
from app.errors import AppError
from app.models import MessageCreate
from app.storage import Storage
from app.outbox_worker import Breaker, publish_batch


class Circuit(unittest.TestCase):
    def test_probe(self):
        b = Breaker()
        self.assertEqual([b.failed() for _ in range(7)], [2, 2, 5, 10, 20, 30, 30])
        self.assertTrue(b.probing)
        b.confirmed()
        self.assertFalse(b.probing)


@unittest.skipUnless(os.getenv('TEST_POSTGRES_DSN'), 'set TEST_POSTGRES_DSN for disposable schema')
class Transactions(unittest.IsolatedAsyncioTestCase):
    async def test_admission_and_partial_confirms(self):
        dsn = os.environ['TEST_POSTGRES_DSN']
        schema = 'test_' + uuid4().hex
        db = await asyncpg.connect(dsn)
        self.addAsyncCleanup(db.close)
        await db.execute('CREATE SCHEMA ' + schema)
        self.addAsyncCleanup(db.execute, 'DROP SCHEMA ' + schema + ' CASCADE')
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4,
                                         server_settings={'search_path': schema})
        self.addAsyncCleanup(pool.close)
        await pool.execute((ROOT/'infra/postgres/migrations/001_chat_core.sql').read_text())
        s = Storage(pool)
        s.pending_limit = 2
        user = uuid4()
        dialogs = [(await s.create_dialog(user, uuid4()))[0]['dialog_id'] for _ in range(3)]
        data = [MessageCreate(client_message_id=uuid4(), text='test') for _ in dialogs]
        async def send(i):
            return await s.create_message(dialogs[i], user, data[i])
        results = await asyncio.gather(*(send(i) for i in range(3)), return_exceptions=True)
        denied, = [i for i, r in enumerate(results) if isinstance(r, AppError)]
        self.assertEqual(results[denied].status, 503)
        self.assertEqual(await pool.fetchval('SELECT sum(last_seq) FROM dialogs'), 2)
        self.assertFalse((await send((denied+1)%3))[1])
        rows = await s.pending_batch(50)
        self.assertEqual(len(rows), 2)
        broker = AsyncMock()
        broker.publish.side_effect = [None, OSError()]
        with self.assertRaises(OSError):
            await publish_batch(s, AsyncMock(), broker, rows, Breaker())
        left, = await s.pending_batch(50)
        self.assertEqual(left['event_id'], rows[1]['event_id'])
        self.assertEqual(left['attempts'], 1)
        self.assertTrue((await send(denied))[1])
        await pool.execute('UPDATE outbox_events SET next_attempt_at=now()')
        await publish_batch(s, AsyncMock(), AsyncMock(), await s.pending_batch(50), Breaker())
        self.assertFalse(await s.pending_batch(50))
