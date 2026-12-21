"""Smoke tests for the locally served browser chat UI."""

from pathlib import Path

import httpx
import pytest

from app.main import create_app


@pytest.mark.asyncio
async def test_home_serves_chat_without_auth():
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Войти в Messenger" in response.text
    assert "/static/chat.js" in response.text
    assert "default-src 'self'" in response.headers["content-security-policy"]


@pytest.mark.asyncio
async def test_static_assets_available():
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        js = await client.get("/static/chat.js")
        css = await client.get("/static/chat.css")
    assert js.status_code == 200
    assert css.status_code == 200
    assert "after_seq=" in js.text
    assert "client_message_id" in js.text
    assert ".message" in css.text


def test_static_files_do_not_contain_development_credentials():
    assets = Path(__file__).resolve().parents[1] / "services/chat/app/static"
    source = "\n".join(item.read_text() for item in assets.glob("*") if item.is_file())
    assert "jwt-private.pem" not in source
    assert "USER_A_TOKEN=" not in source
    assert "localStorage" not in source
