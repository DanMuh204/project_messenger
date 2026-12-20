import os
from pathlib import Path
from uuid import uuid4
import asyncpg
import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
async def stores():
    if not os.getenv("TEST_PG_DSN"):
        pytest.skip("TEST_PG_DSN is not configured")
    from auth_app.storage import Storage as AuthStorage
    from app.storage import Storage as ChatStorage

    schemas = ["step4_auth_" + uuid4().hex, "step4_chat_" + uuid4().hex]
    admin = await asyncpg.connect(os.environ["TEST_PG_DSN"])
    pools = []
    try:
        for schema, files in zip(
            schemas, [["auth/001_auth.sql"], ["001_chat_core.sql", "002_dialogs.sql"]]
        ):
            await admin.execute(f'CREATE SCHEMA "{schema}"')
            await admin.execute(f'SET search_path TO "{schema}"')
            for file in files:
                await admin.execute(
                    (ROOT / "infra/postgres/migrations" / file).read_text()
                )
            pools.append(
                await asyncpg.create_pool(
                    os.environ["TEST_PG_DSN"],
                    min_size=1,
                    max_size=5,
                    server_settings={"search_path": schema},
                    command_timeout=5,
                )
            )
        yield AuthStorage(pools[0]), ChatStorage(pools[1])
    finally:
        for pool in pools:
            await pool.close()
        for schema in schemas:
            await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await admin.close()
