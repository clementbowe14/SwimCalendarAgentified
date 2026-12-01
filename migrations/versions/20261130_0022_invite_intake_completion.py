"""Store invite intake completion and replay preferences."""

from alembic import op
import sqlalchemy as sa


revision = "20261130_0022"
down_revision = "20261128_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invite_intakes", sa.Column("completion", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.execute("LOCK TABLE invite_intakes IN ACCESS EXCLUSIVE MODE NOWAIT")
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM invite_intakes WHERE completion IS NOT NULL)"
    )).scalar_one():
        raise RuntimeError("Cannot downgrade after completing client intake from an invitation.")
    op.drop_column("invite_intakes", "completion")
