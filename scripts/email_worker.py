"""Process queued email notifications."""

import argparse
import os
import sys
from time import sleep
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError

from app.api_errors import InviteLinkUnavailable
from app.client_invite_links import client_invite_origin
from app.config import SUPPORTED_ENVIRONMENTS, _strict_bool_env
from app.resend_email import ResendConfigurationError, ResendEmailProvider

if TYPE_CHECKING:
    from app.notifications import NotificationProvider


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Validate local email configuration.")
    mode.add_argument("--once", action="store_true", help="Process at most one email ledger entry.")
    args = parser.parse_args(argv)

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

    if not os.getenv("SWIM_DATABASE_URL", "").strip():
        print("Set SWIM_DATABASE_URL to the database used by the API.", file=sys.stderr)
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

        from app.notifications import process_one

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


def _validate_send_environment() -> None:
    environment = os.getenv("SWIM_ENV", "").strip().lower()
    if environment not in SUPPORTED_ENVIRONMENTS:
        supported = ", ".join(sorted(SUPPORTED_ENVIRONMENTS))
        raise RuntimeError(f"Set SWIM_ENV to one of {supported}.")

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
