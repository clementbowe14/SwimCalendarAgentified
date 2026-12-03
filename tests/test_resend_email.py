from base64 import b64decode
from dataclasses import replace
import json
from unittest.mock import Mock

import anyio
import httpx
import pytest

from app import email_templates
from app.email_templates import EmailContent
from app.notifications import NotificationMessage, ProviderResult
from app.resend_email import ResendEmailProvider


API_KEY = "re_synthetic_worker"
FROM_EMAIL = "Dayweave <swim@example.com>"
EVENT_ID = "cbd42474-de92-4518-8aca-9a408ab1034c"
MESSAGE_ID = "3149fbec-6f37-4cb4-8693-dfe08a762da3"


@pytest.fixture()
def message():
    return NotificationMessage(
        kind="invite",
        channel="email",
        recipient="guardian@example.com",
        template_version="1",
        context={"invite_url": "https://schedule.example.com/?invite_token=synthetic"},
    )


def _provider(handler):
    return ResendEmailProvider(
        api_key=API_KEY, from_email=FROM_EMAIL, transport=httpx.MockTransport(handler)
    )


@pytest.mark.parametrize("ics", [None, "BEGIN:VCALENDAR\r\nSUMMARY:Café\r\nEND:VCALENDAR\r\n"])
def test_sends_rendered_email_and_returns_acceptance(monkeypatch, message, ics):
    content = EmailContent(subject="Appointment invitation", text="Open your invitation", ics=ics)
    renderer = Mock(return_value=content)
    monkeypatch.setattr(email_templates, "render_email", renderer)
    async_client = Mock(wraps=httpx.AsyncClient)
    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(202, json={"id": MESSAGE_ID})

    provider = _provider(handle)
    assert provider.supports_idempotent_send is False
    assert provider.send(message, EVENT_ID) == ProviderResult("accepted", MESSAGE_ID)

    renderer.assert_called_once_with(message)
    assert async_client.call_args.kwargs["trust_env"] is False
    request, = requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.resend.com/emails"
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert request.headers["Idempotency-Key"] == EVENT_ID
    payload = json.loads(request.content)
    if ics is not None:
        attachment, = payload.pop("attachments")
        assert attachment["filename"] == "appointment.ics"
        assert b64decode(attachment["content"], validate=True) == ics.encode()
    assert payload == {
        "from": FROM_EMAIL,
        "to": [message.recipient],
        "subject": content.subject,
        "text": content.text,
    }


@pytest.mark.parametrize(
    ("status", "name", "outcome"),
    [
        (400, "validation_error", "permanent_failure"),
        (401, "missing_api_key", "permanent_failure"),
        (403, "validation_error", "permanent_failure"),
        (408, "request_timeout", "unknown"),
        (409, "concurrent_idempotent_requests", "unknown"),
        (409, "invalid_idempotent_request", "unknown"),
        (422, "invalid_attachment", "permanent_failure"),
        (429, "rate_limit_exceeded", "retryable_failure"),
        (500, "application_error", "unknown"),
        (503, "service_unavailable", "unknown"),
    ],
)
def test_maps_rejections_and_uncertain_responses(message, status, name, outcome, caplog):
    private_value = f"{message.recipient} {API_KEY}"
    handler = Mock(
        return_value=httpx.Response(status, json={"name": name, "message": private_value})
    )
    assert _provider(handler).send(message, EVENT_ID) == ProviderResult(outcome)
    handler.assert_called_once()
    assert message.recipient not in caplog.text
    assert API_KEY not in caplog.text


@pytest.mark.parametrize(
    "body",
    [b"", b"malformed JSON", b"[]", b"{}", b'{"id": 12}', b'{"id":"guardian@example.com"}'],
)
def test_success_requires_a_valid_resend_id(message, body):
    provider = _provider(lambda _: httpx.Response(200, content=body))
    assert provider.send(message, EVENT_ID) == ProviderResult("unknown")


def test_does_not_follow_a_redirect(message):
    handler = Mock(
        return_value=httpx.Response(307, headers={"Location": "https://elsewhere.example.com/"})
    )
    assert _provider(handler).send(message, EVENT_ID) == ProviderResult("unknown")
    handler.assert_called_once()


@pytest.mark.parametrize(
    ("error_type", "outcome"),
    [
        (httpx.ConnectError, "retryable_failure"),
        (httpx.ConnectTimeout, "retryable_failure"),
        (httpx.PoolTimeout, "retryable_failure"),
        (httpx.ReadTimeout, "unknown"),
        (httpx.WriteTimeout, "unknown"),
        (httpx.RemoteProtocolError, "unknown"),
    ],
)
def test_transport_failure_outcome(message, error_type, outcome):
    handler = Mock(side_effect=error_type("Synthetic transport failure with private details"))
    assert _provider(handler).send(message, EVENT_ID) == ProviderResult(outcome)
    handler.assert_called_once()


def test_total_deadline_covers_reading_the_response_body(monkeypatch, message):
    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"id":'
            await anyio.sleep(0.5)
            yield json.dumps(MESSAGE_ID).encode() + b"}"

    handler = Mock(return_value=httpx.Response(200, stream=SlowBody()))
    provider = _provider(handler)
    monkeypatch.setattr(provider, "timeout_seconds", 0.1)
    assert provider.send(message, EVENT_ID) == ProviderResult("unknown")
    handler.assert_called_once()


def test_rejects_non_email_invalid_event_ids_and_unsupported_templates(message):
    handler = Mock()
    provider = _provider(handler)
    permanent_failure = ProviderResult("permanent_failure")
    assert provider.send(replace(message, channel="sms"), EVENT_ID) == permanent_failure
    assert provider.send(message, message.recipient) == permanent_failure
    assert provider.send(replace(message, kind="unsupported"), EVENT_ID) == permanent_failure
    handler.assert_not_called()
