from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import jwt
import pytest

from app.auth import TokenVerifier
from app.config import AuthSettings
from app.models import Message, MessageCreated
from tools.issue_dev_tokens import issue

A = UUID("5725a908-8c45-43c5-8f0d-86324c838cf4")
B = UUID("df9b924b-292e-4901-b5a8-8342c78c012e")
C = UUID("a38b07e8-6eac-4b52-9d61-94f3c6e38573")
DIALOG = UUID("02d872d1-64ad-4e68-939a-14de22ccf346")


@pytest.fixture(scope="session")
def keys(tmp_path_factory):
    directory = tmp_path_factory.mktemp("keys")
    issue(directory)
    tokens = dict(line.split("=", 1) for line in (directory / "tokens.env").read_text().splitlines())
    private = (directory / "jwt-private.pem").read_bytes()

    def token(**changes):
        now = int(datetime.now(timezone.utc).timestamp())
        payload = {"sub": str(A), "exp": now + 3600, "iat": now,
                   "iss": "messenger-auth", "aud": "messenger-api"}
        payload.update(changes)
        return jwt.encode(payload, private, algorithm="RS256")

    return SimpleNamespace(
        directory=directory, tokens=tokens, token=token,
        verifier=TokenVerifier(AuthSettings(directory / "jwt-public.pem")),
    )


@pytest.fixture
def event():
    message = Message(
        message_id=uuid4(), dialog_id=DIALOG, sender_id=A, seq=1,
        text="Проверка", created_at=datetime.now(timezone.utc),
    )
    return MessageCreated(
        event_id=uuid4(), type="message.created", version=1,
        occurred_at=message.created_at, participant_ids=(A, B), message=message,
    )
