"""Build client links from the deployment's public origin."""

from ipaddress import IPv6Address
import os
import re
from urllib.parse import SplitResult, urlencode, urlsplit, urlunsplit

from app.api_errors import InviteLinkUnavailable


_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def valid_client_hostname(value: str | None) -> bool:
    if not value:
        return False
    if ":" in value:
        try:
            IPv6Address(value)
        except ValueError:
            return False
        return True
    try:
        host = value.removesuffix(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return False
    return len(host) <= 253 and all(_DNS_LABEL.fullmatch(label) for label in host.split("."))


def email_link_parts(value: object) -> SplitResult | None:
    if not isinstance(value, str) or any(
        not char.isprintable() or char.isspace() or char in '\\<>"' for char in value
    ):
        return None
    try:
        parts = urlsplit(value)
        if not valid_client_hostname(parts.hostname) or parts.username is not None or "%" in parts.netloc or parts.port == 0:
            return None
    except ValueError:
        return None
    return parts


def client_email_link(value: object, *, token_field: str) -> str | None:
    parts = email_link_parts(value)
    if parts is None or parts.path != "/":
        return None
    if parts.scheme != "https" and not (
        parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        return None
    token_query, unused = (
        (parts.query, parts.fragment) if token_field == "invite_token" else (parts.fragment, parts.query)
    )
    key, _, token = token_query.partition("=")
    if unused or key != token_field or not token or "&" in token:
        return None
    return parts.geturl()


def client_invite_origin() -> str:
    origin = os.getenv("SWIM_CLIENT_INVITE_ORIGIN", "").strip()
    environment = os.getenv("SWIM_ENV", "development").strip().lower()
    allow_loopback = environment not in {"staging", "production"}
    if not origin and allow_loopback:
        origin = "http://127.0.0.1:3001"
    if any(char.isspace() or not char.isprintable() or char in '\\?#<>"' for char in origin):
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
            and valid_client_hostname(parsed.hostname)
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
