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
    op.execute("LOCK TABLE lesson_requests, invite_slot_offers IN ACCESS EXCLUSIVE MODE NOWAIT")
    if op.get_bind().execute(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM lesson_requests
            WHERE json_typeof(client_availability_windows) = 'array'
        ) OR EXISTS (
            SELECT 1 FROM invite_slot_offers
            WHERE json_typeof(client_availability_windows) = 'array'
        )
    """)).scalar_one():
        raise RuntimeError("Cannot downgrade after saving client availability for a request or offer.")
    op.drop_column("lesson_requests", "client_availability_windows")
    op.drop_column("invite_slot_offers", "client_availability_windows")
