import time
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock
import httpx
import jwt
import pytest
from fastapi import HTTPException
from auth_app.config import Settings
from auth_app.security import Security
from auth_app.main import create_app
from delivery_app.auth import Verifier
from delivery_app.config import Settings as DeliverySettings
from tools.prepare_step4 import prepare


@pytest.fixture
def settings(keys):
    return Settings(
        keys.directory / "jwt-private.pem", keys.directory / "jwt-public.pem", "x" * 48
    )


@pytest.fixture
def security(settings):
    return Security(settings)


async def test_password_hashes_unique_and_not_reversible(security):
    password = "correct password longer than fifteen"
    a, b = (
        await security.hash_password(password),
        await security.hash_password(password),
    )
    assert a != b and a.startswith("$argon2id$")
    assert password not in a
    assert await security.check_password(a, password)
    assert not await security.check_password(a, "wrong password")
    assert not await security.check_password(None, "unknown user password")


@pytest.mark.parametrize(
    "change",
    [
        {"exp": 1},
        {"iss": "other"},
        {"aud": "other"},
        {"sub": "not-uuid"},
        {"iat": int(time.time()) + 1000},
    ],
)
def test_all_verifiers_reject_invalid_claims(keys, security, change):
    token = keys.token(**change)
    with pytest.raises(HTTPException):
        security.verify(token)
    from app.errors import AppError

    with pytest.raises(AppError):
        keys.verifier.verify(token)
    v = Verifier(DeliverySettings(keys.directory / "jwt-public.pem"))
    with pytest.raises((jwt.InvalidTokenError, ValueError)):
        v.verify(token)


def test_auth_tokens_accepted_by_both_services(keys, security):
    user = uuid4()
    token = security.access(user, uuid4())
    assert keys.verifier.verify(token) == user
    assert (
        Verifier(DeliverySettings(keys.directory / "jwt-public.pem")).verify(token)[0]
        == user
    )
    assert security.verify(token) == user


def test_prepare_retains_keys_and_rejects_mismatched_public(tmp_path):
    prepare(tmp_path)
    before = (tmp_path / "auth-private.pem").read_bytes()
    prepare(tmp_path)
    assert (tmp_path / "auth-private.pem").read_bytes() == before
    (tmp_path / "auth-public.pem").write_text("invalid")
    with pytest.raises(ValueError):
        prepare(tmp_path)


@pytest.mark.parametrize("route", ["register", "login", "refresh", "logout"])
@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.test", "X-CSRF-Protection": "1"},
        {"Origin": "http://127.0.0.1:8000"},
        {"X-CSRF-Protection": "1"},
    ],
)
async def test_auth_rejects_csrf_before_storage(settings, route, headers):
    app = create_app()
    app.state.settings = settings
    app.state.storage = SimpleNamespace()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        r = await c.post(
            "/auth/" + route,
            headers=headers,
            json={"username": "valid_name", "password": "a" * 20}
            if route in ("login", "register")
            else {},
        )
    assert r.status_code == 403


async def test_internal_api_not_accessible_with_user_token(settings, keys):
    app = create_app()
    app.state.settings = settings
    app.state.storage = SimpleNamespace(profiles=AsyncMock(return_value=[]))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        r = await c.post(
            "/internal/users/resolve",
            json={"user_ids": [str(uuid4())]},
            headers={"Authorization": "Bearer " + keys.token()},
        )
    assert r.status_code == 401
    app.state.storage.profiles.assert_not_awaited()


async def test_validation_does_not_echo_password(settings):
    app = create_app()
    app.state.settings = settings
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        r = await c.post(
            "/auth/register",
            json={"username": "a", "password": "secret"},
            headers={"Origin": settings.origin, "X-CSRF-Protection": "1"},
        )
    assert r.status_code == 422 and "secret" not in r.text
