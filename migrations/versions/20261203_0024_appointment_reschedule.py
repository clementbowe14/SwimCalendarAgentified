"""Persist appointment replacements and provider-issued reschedule options."""

from alembic import op
import sqlalchemy as sa


revision = "20261203_0024"
down_revision = "20261201_0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("appointments", sa.Column("replaces_appointment_id", sa.String(), nullable=True))
    op.create_foreign_key(
        "fk_appointments_replaces", "appointments", "appointments", ["replaces_appointment_id"], ["id"],
    )
    op.create_unique_constraint("uq_appointments_replaces", "appointments", ["replaces_appointment_id"])
    op.drop_constraint("ck_appointments_status", "appointments", type_="check")
    op.create_check_constraint(
        "ck_appointments_status", "appointments",
        "status in ('scheduled', 'hold', 'cancelled', 'completed', 'rescheduled')",
    )
    op.create_table(
        "appointment_reschedule_options",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("appointment_id", sa.String(), sa.ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("appointment_revision", sa.BigInteger(), nullable=False),
        sa.Column("start_time", sa.DateTime(), nullable=False),
        sa.Column("end_time", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_appointment_reschedule_options_appointment", "appointment_reschedule_options", ["appointment_id"])


def downgrade() -> None:
    op.drop_table("appointment_reschedule_options")
    op.execute(
        "UPDATE appointments SET status = 'cancelled', cancelled_at = coalesce(cancelled_at, updated_at) "
        "WHERE status = 'rescheduled'"
    )
    op.drop_constraint("ck_appointments_status", "appointments", type_="check")
    op.create_check_constraint(
        "ck_appointments_status", "appointments", "status in ('scheduled', 'hold', 'cancelled', 'completed')",
    )
    op.drop_constraint("uq_appointments_replaces", "appointments", type_="unique")
    op.drop_constraint("fk_appointments_replaces", "appointments", type_="foreignkey")
    op.drop_column("appointments", "replaces_appointment_id")
