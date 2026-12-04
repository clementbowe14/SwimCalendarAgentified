"""Persist email notices for published alternative times."""

from alembic import op
import sqlalchemy as sa


revision = "20261204_0026"
down_revision = "20261203_0025"
branch_labels = None
depends_on = None

_KINDS = "'invite', 'confirmation', 'rescheduled', 'cancelled'"
_SOURCES = (
    "(kind IN ('invite', 'confirmation') AND invite_token IS NOT NULL "
    "AND (kind = 'confirmation') = (request_id IS NOT NULL) "
    "AND appointment_id IS NULL AND appointment_revision IS NULL) "
    "OR (kind IN ('rescheduled', 'cancelled') AND channel = 'email' AND appointment_id IS NOT NULL "
    "AND appointment_revision IS NOT NULL AND appointment_revision >= 2 "
    "AND (request_id IS NULL) = (invite_token IS NULL))"
)


def _replace_checks(kinds: str, sources: str) -> None:
    op.drop_constraint("ck_notifications_kind", "notification_events", type_="check")
    op.create_check_constraint("ck_notifications_kind", "notification_events", f"kind in ({kinds})")
    op.drop_constraint("ck_notifications_request_kind", "notification_events", type_="check")
    op.create_check_constraint("ck_notifications_request_kind", "notification_events", sources)


def upgrade() -> None:
    _replace_checks(
        _KINDS + ", 'alternatives'",
        _SOURCES + " OR (kind = 'alternatives' AND channel = 'email' AND invite_token IS NOT NULL "
        "AND request_id IS NOT NULL AND appointment_id IS NULL AND appointment_revision IS NULL)",
    )


def downgrade() -> None:
    op.execute("LOCK TABLE notification_events IN ACCESS EXCLUSIVE MODE NOWAIT")
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM notification_events WHERE kind = 'alternatives')"
    )).scalar_one():
        raise RuntimeError("Cannot downgrade after saving alternative offer emails.")
    _replace_checks(_KINDS, _SOURCES)
