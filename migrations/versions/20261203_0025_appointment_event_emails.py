"""Add email events for committed appointment changes."""

from alembic import op
import sqlalchemy as sa


revision = "20261203_0025"
down_revision = "20261203_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint("uq_appointments_id_instructor_id", "appointments", ["id", "instructor_id"])
    op.add_column("notification_events", sa.Column("appointment_id", sa.String()))
    op.add_column("notification_events", sa.Column("appointment_revision", sa.BigInteger()))
    op.alter_column("notification_events", "invite_token", nullable=True)
    op.create_foreign_key(
        "fk_notifications_appointment_tenant", "notification_events", "appointments",
        ["appointment_id", "instructor_id"], ["id", "instructor_id"],
    )
    op.drop_constraint("ck_notifications_kind", "notification_events", type_="check")
    op.create_check_constraint(
        "ck_notifications_kind", "notification_events",
        "kind in ('invite', 'confirmation', 'rescheduled', 'cancelled')",
    )
    op.drop_constraint("ck_notifications_request_kind", "notification_events", type_="check")
    op.create_check_constraint(
        "ck_notifications_request_kind", "notification_events",
        "(kind IN ('invite', 'confirmation') AND invite_token IS NOT NULL "
        "AND (kind = 'confirmation') = (request_id IS NOT NULL) "
        "AND appointment_id IS NULL AND appointment_revision IS NULL) "
        "OR (kind IN ('rescheduled', 'cancelled') AND channel = 'email' AND appointment_id IS NOT NULL "
        "AND appointment_revision IS NOT NULL AND appointment_revision >= 2 "
        "AND (request_id IS NULL) = (invite_token IS NULL))",
    )


def downgrade() -> None:
    op.execute("DELETE FROM notification_events WHERE kind IN ('rescheduled', 'cancelled')")
    op.drop_constraint("ck_notifications_kind", "notification_events", type_="check")
    op.create_check_constraint(
        "ck_notifications_kind", "notification_events", "kind in ('invite', 'confirmation')",
    )
    op.drop_constraint("ck_notifications_request_kind", "notification_events", type_="check")
    op.create_check_constraint(
        "ck_notifications_request_kind", "notification_events",
        "(kind = 'confirmation' AND request_id IS NOT NULL) OR (kind = 'invite' AND request_id IS NULL)",
    )
    op.alter_column("notification_events", "invite_token", nullable=False)
    op.drop_constraint("fk_notifications_appointment_tenant", "notification_events", type_="foreignkey")
    op.drop_column("notification_events", "appointment_revision")
    op.drop_column("notification_events", "appointment_id")
    op.drop_constraint("uq_appointments_id_instructor_id", "appointments", type_="unique")
