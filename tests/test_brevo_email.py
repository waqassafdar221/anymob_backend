from unittest.mock import MagicMock, patch

import pytest

from anymob import worker
from anymob.config import settings


@pytest.fixture(autouse=True)
def clean_database():
    """These tests touch no database or Redis, so skip the suite-wide reset."""
    yield


def _cfg(**overrides):
    cfg = settings().model_copy(update=overrides)
    return patch("anymob.worker.settings", return_value=cfg)


PAYLOAD = {"to": "buyer@example.com", "subject": "Hello", "body": "Body text"}


def test_send_email_uses_brevo_api_when_key_set():
    response = MagicMock()
    with _cfg(brevo_api_key="test-key"), patch("anymob.worker.httpx.post", return_value=response) as post:
        worker.send_email(PAYLOAD, "event-1")
    args, kwargs = post.call_args
    assert args[0] == "https://api.brevo.com/v3/smtp/email"
    assert kwargs["headers"]["api-key"] == "test-key"
    assert kwargs["json"] == {
        "sender": {"name": "AnyMob", "email": "noreply@anymob.pk"},
        "to": [{"email": "buyer@example.com"}],
        "replyTo": {"email": "anymob.pk@gmail.com"},
        "subject": "Hello",
        "textContent": "Body text",
    }
    response.raise_for_status.assert_called_once()


def test_send_email_refuses_smtp_fallback_in_production():
    with _cfg(brevo_api_key="", environment="production"), patch("anymob.worker.smtplib.SMTP") as smtp:
        with pytest.raises(RuntimeError):
            worker.send_email(PAYLOAD, "event-2")
    smtp.assert_not_called()
