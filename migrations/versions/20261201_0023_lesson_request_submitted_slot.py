"""Preserve the submitted slot ID for lesson request replay."""

from alembic import op
import sqlalchemy as sa


revision = "20261201_0023"
down_revision = "20261130_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("lesson_requests", sa.Column("submitted_slot_offer_id", sa.String(), nullable=True))
    # Only an invite search offer identifies the original submission. The
    # current selection may already point to a replacement for older requests.
    op.execute("""
        UPDATE lesson_requests AS request
        SET submitted_slot_offer_id = offer.id
        FROM invite_slot_offers AS offer
        WHERE request.idempotency_key IS NOT NULL
          AND offer.id = request.original_slot_offer_id
          AND offer.invite_token = request.invite_token
          AND offer.instructor_id = request.instructor_id
          AND offer.offer_kind = 'search'
          AND offer.lesson_request_id IS NULL
    """)

    # Older API workers can still insert while the new release rolls out.
    op.execute("""
        CREATE FUNCTION capture_lesson_request_submitted_slot() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            SELECT offer.id INTO NEW.submitted_slot_offer_id
            FROM invite_slot_offers AS offer
            WHERE offer.id = NEW.original_slot_offer_id
              AND offer.invite_token = NEW.invite_token
              AND offer.instructor_id = NEW.instructor_id
              AND offer.offer_kind = 'search'
              AND offer.lesson_request_id IS NULL;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER capture_lesson_request_submitted_slot
        BEFORE INSERT ON lesson_requests
        FOR EACH ROW WHEN (
            NEW.idempotency_key IS NOT NULL
            AND NEW.original_slot_offer_id IS NOT NULL
            AND NEW.submitted_slot_offer_id IS NULL
        )
        EXECUTE FUNCTION capture_lesson_request_submitted_slot()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER capture_lesson_request_submitted_slot ON lesson_requests")
    op.execute("DROP FUNCTION capture_lesson_request_submitted_slot()")
    op.drop_column("lesson_requests", "submitted_slot_offer_id")
