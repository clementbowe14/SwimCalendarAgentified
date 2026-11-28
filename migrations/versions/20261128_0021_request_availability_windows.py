"""Preserve the client availability used to search for a lesson."""

from alembic import op
import sqlalchemy as sa


revision = "20261128_0021"
down_revision = "20261128_0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invite_slot_offers", sa.Column("client_availability_windows", sa.JSON(), nullable=True))
    op.add_column("lesson_requests", sa.Column("client_availability_windows", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("lesson_requests", "client_availability_windows")
    op.drop_column("invite_slot_offers", "client_availability_windows")
