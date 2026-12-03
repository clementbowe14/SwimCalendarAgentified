"""Process queued email notifications."""

import argparse
import os
import sys
from time import sleep
from typing import NoReturn, TYPE_CHECKING
from uuid import UUID

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from app.api_errors import InviteLinkUnavailable
from app.client_invite_links import client_invite_origin
from app.config import SUPPORTED_ENVIRONMENTS, _strict_bool_env
from app.resend_email import ResendConfigurationError, ResendEmailProvider

if TYPE_CHECKING:
    from app.notifications import NotificationProvider


class _WorkerArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> NoReturn:
        super().error("Invalid email worker arguments.")


def main(argv: list[str] | None = None) -> int:
    parser = _WorkerArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Validate local email configuration.")
    mode.add_argument("--once", action="store_true", help="Process at most one email ledger entry.")
    mode.add_argument(
        "--restore-verified-unsent", metavar="DELIVERY_ID",
        help="Queue a held legacy email after independent verification that it was never submitted.",
    )
    args = parser.parse_args(argv)
    restoration_id = None
    if args.restore_verified_unsent is not None:
        try:
            restoration_id = str(UUID(args.restore_verified_unsent))
        except ValueError:
            print("Enter a valid email delivery ID.", file=sys.stderr)
            return 1

    try:
        provider: NotificationProvider = ResendEmailProvider(
            api_key=os.getenv("SWIM_RESEND_API_KEY", ""),
            from_email=os.getenv("SWIM_EMAIL_FROM", ""),
        )
        client_invite_origin()
    except ResendConfigurationError as error:
        print(error, file=sys.stderr)
        return 1
    except InviteLinkUnavailable:
        print(
            "Set SWIM_CLIENT_INVITE_ORIGIN to the trusted HTTPS origin of the client app.",
            file=sys.stderr,
        )
        return 1

    if not _database_url_is_valid(os.getenv("SWIM_DATABASE_URL", "")):
        print("Set SWIM_DATABASE_URL to the PostgreSQL database used by the API.", file=sys.stderr)
        return 1

    environment = os.getenv("SWIM_ENV", "").strip().lower()
    if environment not in SUPPORTED_ENVIRONMENTS:
        supported = ", ".join(sorted(SUPPORTED_ENVIRONMENTS))
        print(f"Set SWIM_ENV to one of {supported}.", file=sys.stderr)
        return 1

    if args.check:
        print("Email worker configuration syntax is valid.")
        return 0

    try:
        try:
            _validate_send_environment()
        except RuntimeError as error:
            print(error, file=sys.stderr)
            return 1

        from app.notifications import process_one, restore_verified_unsent_email

        if restoration_id is not None:
            if not restore_verified_unsent_email(restoration_id):
                print("The email is unavailable for verified first-send recovery.", file=sys.stderr)
                return 1
            print("Verified legacy email queued.")
            return 0

        while True:
            processed = process_one(provider, channel="email")
            if args.once:
                return 0
            sleep(1 if processed else 5)
    except KeyboardInterrupt:
        return 130
    except (SQLAlchemyError, ValueError):
        print(
            "Email worker could not process the notification ledger. "
            "Check SWIM_DATABASE_URL and apply the database migrations.",
            file=sys.stderr,
        )
        return 1


def _database_url_is_valid(value: str) -> bool:
    if not value or value != value.strip():
        return False
    try:
        url = make_url(value)
        if url.get_backend_name() != "postgresql" or not url.database:
            return False
        if url.port is not None and not 1 <= url.port <= 65535:
            return False
        host_values = url.normalized_query.get("host", ())
        embedded_ports = (
            endpoint.rsplit(":", 1)[1]
            for hosts in host_values
            for endpoint in hosts.split(",")
            if (endpoint.count(":") == 1 and (len(host_values) > 1 or not endpoint.startswith("/")))
            or (endpoint.startswith("[") and "]:" in endpoint)
        )
        # Check explicit query ports before SQLAlchemy converts zero to a blank entry.
        if not all(_ports_are_valid(ports) for ports in (*url.normalized_query.get("port", ()), *embedded_ports)):
            return False
        dialect = url.get_dialect()
        if dialect.is_async:
            return False
        dialect.import_dbapi()
        _, parameters = dialect().create_connect_args(url)
        port = parameters.get("port")
        return port is None or _ports_are_valid(str(port))
    except (ArgumentError, ImportError, ValueError):
        return False


def _ports_are_valid(ports: str) -> bool:
    # Libpq allows blank entries to use the default port for individual hosts.
    return all(
        not port or (port.isascii() and port.isdecimal() and 1 <= int(port) <= 65535)
        for port in ports.split(",")
    )


def _validate_send_environment() -> None:
    demo_auth = _strict_bool_env("SWIM_ENABLE_DEMO_AUTH", False)
    demo_data = _strict_bool_env("SWIM_ENABLE_DEMO_DATA", False)
    if demo_auth or demo_data:
        raise RuntimeError(
            "Set SWIM_ENABLE_DEMO_AUTH and SWIM_ENABLE_DEMO_DATA to false before running the email worker."
        )

    from app import db

    # Sending email requires a clean database in every environment.
    try:
        db._reject_deployed_demo_artifacts()
    except RuntimeError:
        raise RuntimeError(
            "Point SWIM_DATABASE_URL at a database free of demo authentication and invite artifacts."
        ) from None


if __name__ == "__main__":
    raise SystemExit(main())
