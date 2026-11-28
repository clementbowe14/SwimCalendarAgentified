"""Distinguish a client selection from a provider selecting during confirmation."""

from alembic import op
import sqlalchemy as sa


revision = "20261128_0020"
down_revision = "20261114_0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "lesson_requests",
        sa.Column("alternative_selected_by_client", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    # Before confirmation, only the client selection route could set this choice.
    op.execute("""
        UPDATE lesson_requests AS request
        SET alternative_selected_by_client = true
        FROM invite_slot_offers AS offer
        WHERE request.status IN ('pending', 'alternatives_sent')
          AND offer.id = request.original_slot_offer_id
          AND offer.lesson_request_id = request.id
          AND offer.invite_token = request.invite_token
          AND offer.instructor_id = request.instructor_id
          AND offer.offer_kind = 'alternative'
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE lesson_requests IN ACCESS EXCLUSIVE MODE NOWAIT")
    if op.get_bind().execute(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM lesson_requests
            WHERE status = 'confirmed' AND alternative_selected_by_client
        )
    """)).scalar_one():
        raise RuntimeError("Cannot downgrade after confirming a client-selected alternative.")
    op.drop_column("lesson_requests", "alternative_selected_by_client")
