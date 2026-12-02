"""Build client links from the deployment's public origin."""

import os
from urllib.parse import urlencode, urlsplit, urlunsplit

from app.api_errors import InviteLinkUnavailable


def client_invite_origin() -> str:
    origin = os.getenv("SWIM_CLIENT_INVITE_ORIGIN", "").strip()
    environment = os.getenv("SWIM_ENV", "development").strip().lower()
    allow_loopback = environment not in {"staging", "production"}
    if not origin and allow_loopback:
        origin = "http://127.0.0.1:3001"
    if any(char.isspace() or ord(char) < 32 or char in "\\?#" for char in origin):
        raise InviteLinkUnavailable()
    try:
        parsed = urlsplit(origin)
        port = parsed.port
        safe_scheme = parsed.scheme == "https" or (
            allow_loopback
            and parsed.scheme == "http"
            and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        )
        if (
            safe_scheme
            and parsed.hostname
            and "%" not in parsed.netloc
            and parsed.username is None
            and parsed.password is None
            and parsed.path in {"", "/"}
            and port != 0
        ):
            return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    except ValueError:
        pass
    raise InviteLinkUnavailable()


def client_invite_share_url(origin: str, token: str) -> str:
    return origin + "/?" + urlencode({"invite_token": token})


def client_request_status_url(origin: str, token: str) -> str:
    return origin + "/#" + urlencode({"request_token": token})
