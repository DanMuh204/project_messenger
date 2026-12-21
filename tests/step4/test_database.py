import asyncio
from uuid import uuid4
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from auth_app.config import Settings
from auth_app.security import Security, digest
from auth_app.main import create_app
from app.main import create_app as chat_app
from app.models import MessageCreate
from app.errors import AppError
from app.dialog_routes import cursor_encode, cursor_decode

pytestmark = pytest.mark.integration


async def test_username_and_dialog_creation_races(stores):
    auth, chat = stores
    rows = await asyncio.gather(*(auth.register("alice", "hash") for _ in range(2)))
    assert sum(r is not None for r in rows) == 1
    a, b = uuid4(), uuid4()
    created = await asyncio.gather(chat.create_dialog(a, b), chat.create_dialog(b, a))
    assert sum(flag for _, flag in created) == 1
    assert created[0][0]["dialog_id"] == created[1][0]["dialog_id"]
    with pytest.raises(AppError):
        await chat.get_dialog(created[0][0]["dialog_id"], uuid4())


async def test_rotation_replay_commits_family_revocation(stores):
    auth, _ = stores
    user = (await auth.register("alice", "hash"))["user_id"]
    await auth.login(user, digest("old"), 600)
    first = await auth.rotate(digest("old"), digest("new"))
    assert first[0] == user
    assert await auth.rotate(digest("old"), digest("attacker")) is None
    assert await auth.rotate(digest("new"), digest("third")) is None


async def test_concurrent_refresh_and_logout(stores):
    auth, _ = stores
    user = (await auth.register("alice", "hash"))["user_id"]
    await auth.login(user, digest("old"), 600)
    results = await asyncio.gather(
        auth.rotate(digest("old"), digest("new1")),
        auth.rotate(digest("old"), digest("new2")),
    )
    assert sum(r is not None for r in results) == 1
    assert await auth.rotate(digest("new1"), digest("third")) is None
    assert await auth.rotate(digest("new2"), digest("third")) is None
    await auth.login(user, digest("login2"), 600)
    await auth.logout(digest("login2"))
    assert await auth.rotate(digest("login2"), digest("new")) is None


async def test_expired_refresh(stores):
    auth, _ = stores
    user = (await auth.register("alice", "hash"))["user_id"]
    await auth.login(user, digest("expired"), -5)
    assert await auth.rotate(digest("expired"), digest("new")) is None


async def test_auth_http_lifecycle_and_cookie(stores, keys):
    auth, _ = stores
    settings = Settings(
        keys.directory / "jwt-private.pem", keys.directory / "jwt-public.pem", "x" * 48
    )
    app = create_app()
    app.state.storage = auth
    app.state.settings = settings
    app.state.security = Security(settings)
    headers = {"Origin": settings.origin, "X-CSRF-Protection": "1"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    ) as c:
        credentials = {"username": "Alice", "password": "correct password for testing"}
        registered = await c.post("/auth/register", json=credentials)
        assert registered.status_code == 201
        assert (await c.post("/auth/register", json=credentials)).status_code == 409
        r = await c.post("/auth/login", json=credentials)
        assert r.status_code == 200
        assert (
            "HttpOnly" in r.headers["set-cookie"]
            and "SameSite=strict" in r.headers["set-cookie"]
        )
        token = r.json()["access_token"]
        bearer = {"Authorization": "Bearer " + token}
        assert (await c.get("/auth/me", headers=bearer)).json()["username"] == "alice"
        old = c.cookies.get("messenger_refresh")
        assert (await c.post("/auth/refresh", json={})).status_code == 200
        assert c.cookies.get("messenger_refresh") != old
        assert (await c.post("/auth/logout", json={})).status_code == 204
        assert (await c.post("/auth/refresh", json={})).status_code == 401
        assert (await c.post("/auth/logout", json={})).status_code == 204
        assert (
            await c.post(
                "/auth/login",
                json={**credentials, "password": "wrong password for testing"},
            )
        ).status_code == 401


async def test_dialog_http_access_and_auth_outage(stores, keys):
    _, chat = stores
    from conftest import A, B, C

    app = chat_app()
    app.state.storage = chat
    app.state.verifier = keys.verifier
    app.state.auth_client = SimpleNamespace(resolve=AsyncMock(return_value={B: "bob"}))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer " + keys.token()},
    ) as c:
        r = await c.post("/dialogs", json={"peer_user_id": str(B)})
        assert r.status_code == 201
        ident = r.json()["dialog_id"]
        app.state.auth_client.resolve.return_value = {}
        assert (
            await c.post("/dialogs", json={"peer_user_id": str(B)})
        ).status_code == 200
        assert (await c.get("/dialogs")).json()["items"][0]["peer_username"] is None
        assert (
            await c.post("/dialogs", json={"peer_user_id": str(uuid4())})
        ).status_code == 404
        assert (
            await c.post("/dialogs", json={"peer_user_id": str(A)})
        ).status_code == 422
        assert (
            await c.get(
                "/dialogs/" + ident,
                headers={"Authorization": "Bearer " + keys.token(sub=str(C))},
            )
        ).status_code == 404
        assert (await c.get("/dialogs?cursor=invalid")).status_code == 422


async def test_dialog_pagination_and_history_250(stores):
    _, chat = stores
    a, b = uuid4(), uuid4()
    first, _ = await chat.create_dialog(a, b)
    for _ in range(4):
        await chat.create_dialog(a, uuid4())
    p1 = await chat.list_dialogs(a, 3, None)
    p2 = await chat.list_dialogs(a, 3, cursor_decode(cursor_encode(p1[-1])))
    assert len(p1) + len(p2) == 5
    assert not {r["dialog_id"] for r in p1} & {r["dialog_id"] for r in p2}
    ident = first["dialog_id"]
    for i in range(250):
        await chat.create_message(
            ident, a, MessageCreate(client_message_id=uuid4(), text=str(i))
        )
    collected = []
    seq = 0
    while seq < 250:
        page = await chat.history(ident, 250, 100, after_seq=seq)
        collected += page.items
        seq = page.items[-1].seq
    assert [m.seq for m in collected] == list(range(1, 251))
    assert len({m.message_id for m in collected}) == 250
