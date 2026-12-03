"""Resend adapter for the notification ledger."""

from __future__ import annotations

from base64 import b64encode
from hashlib import sha256
import json
import re
from typing import TYPE_CHECKING

import anyio
from email_validator import EmailNotValidError, validate_email
import httpx

if TYPE_CHECKING:
    from app.notifications import NotificationMessage, ProviderResult


_SEND_URL = "https://api.resend.com/emails"
_API_KEY = re.compile(r"re_[A-Za-z0-9_-]+")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_REJECTED_STATUSES = {400, 401, 403, 404, 405, 413, 415, 422}


class ResendConfigurationError(ValueError):
    """A configuration error safe to show to the operator."""


class ResendEmailProvider:
    """Send email through Resend using the synchronous NotificationProvider interface."""

    timeout_seconds = 10.0
    # Resend retains keys for 24 hours. The ledger can recover claims at any age.
    supports_idempotent_send = False

    def __init__(
        self,
        *,
        api_key: str,
        from_email: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not _API_KEY.fullmatch(api_key):
            raise ResendConfigurationError(
                "Set SWIM_RESEND_API_KEY to a Resend API key beginning with re_."
            )

        from_email = from_email.strip(" ")
        sender_error = "Set SWIM_EMAIL_FROM to a valid sender address on a Resend-verified domain."
        if not from_email.isprintable():
            raise ResendConfigurationError(sender_error)
        try:
            validate_email(from_email, allow_display_name=True, check_deliverability=False)
        except EmailNotValidError:
            raise ResendConfigurationError(sender_error) from None

        self._api_key = api_key
        self._from_email = from_email
        self._transport = transport

    def _payload(self, message: NotificationMessage) -> bytes:
        from app.email_templates import render_email

        content = render_email(message)
        payload: dict[str, object] = {
            "from": self._from_email,
            "to": [message.recipient],
            "subject": content.subject,
            "text": content.text,
        }
        if content.ics is not None:
            payload["attachments"] = [
                {
                    "filename": "appointment.ics",
                    "content": b64encode(content.ics.encode("utf-8")).decode("ascii"),
                }
            ]
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def payload_fingerprint(self, message: NotificationMessage) -> str | None:
        try:
            return sha256(self._payload(message)).hexdigest()
        except ValueError:
            return None

    def send(self, message: NotificationMessage, idempotency_key: str) -> ProviderResult:
        from app.notifications import ProviderResult

        if message.channel != "email" or not _UUID.fullmatch(idempotency_key):
            return ProviderResult("permanent_failure")
        try:
            payload = self._payload(message)
        except ValueError:
            return ProviderResult("permanent_failure")

        try:
            response = anyio.run(self._post, payload, idempotency_key)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return ProviderResult("retryable_failure")
        except (httpx.RequestError, TimeoutError):
            return ProviderResult("unknown")

        if response.status_code == 429:
            return ProviderResult("retryable_failure")
        if response.status_code in _REJECTED_STATUSES:
            return ProviderResult("permanent_failure")
        if response.is_success:
            try:
                body = response.json()
            except ValueError:
                return ProviderResult("unknown")
            message_id = body.get("id") if isinstance(body, dict) else None
            if isinstance(message_id, str) and _UUID.fullmatch(message_id):
                return ProviderResult("accepted", message_id)
        # A 409 can refer to another attempt for this event that already sent.
        return ProviderResult("unknown")

    async def _post(self, payload: bytes, idempotency_key: str) -> httpx.Response:
        with anyio.fail_after(self.timeout_seconds):
            async with httpx.AsyncClient(
                transport=self._transport,
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(self.timeout_seconds, connect=self.timeout_seconds / 2),
            ) as client:
                return await client.post(
                    _SEND_URL,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                        "Idempotency-Key": idempotency_key,
                    },
                    content=payload,
                )
