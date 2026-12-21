from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.errors import AppError
from app.models import MessageCreate, MessageCreated
from conftest import A


@pytest.mark.parametrize("text", ["", " \n", "x" * 4001, "a\x00b", 42])
def test_invalid_text(text):
    with pytest.raises(ValidationError):
        MessageCreate(client_message_id=uuid4(), text=text)


def test_text_is_preserved():
    text = "  Привет 👋\n"
    assert MessageCreate(client_message_id=uuid4(), text=text).text == text


def test_sender_cannot_be_supplied_in_body():
    with pytest.raises(ValidationError):
        MessageCreate(client_message_id=uuid4(), text="hello", sender_id=A)


def test_valid_token_and_permissions(keys):
    assert keys.verifier.verify(keys.tokens["USER_A_TOKEN"]) == A
    assert keys.directory.joinpath("jwt-private.pem").stat().st_mode & 0o777 == 0o600
    assert keys.directory.joinpath("tokens.env").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("changes", [
    {"sub": "not-a-uuid"}, {"iss": "other"}, {"aud": "other"},
    {"exp": 1}, {"iat": 9999999999},
])
def test_invalid_claims_rejected(keys, changes):
    with pytest.raises(AppError) as raised:
        keys.verifier.verify(keys.token(**changes))
    assert raised.value.status == 401


@pytest.mark.parametrize("field", ["event_id", "type", "version", "message", "participant_ids", "occurred_at"])
def test_event_requires_all_fields(event, field):
    payload = event.model_dump(mode="json")
    del payload[field]
    with pytest.raises(ValidationError):
        MessageCreated.model_validate(payload)


@pytest.mark.parametrize("version", [True, "1", 1.0, 2])
def test_event_version_is_exact_integer(event, version):
    payload = event.model_dump(mode="json")
    payload["version"] = version
    with pytest.raises(ValidationError):
        MessageCreated.model_validate(payload)
