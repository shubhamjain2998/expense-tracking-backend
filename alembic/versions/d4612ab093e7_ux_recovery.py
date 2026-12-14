"""Add optional month plans, transaction recovery and account recovery state."""

from alembic import op
import sqlalchemy as sa

revision = "d4612ab093e7"
down_revision = "a1c2e3f4b5d6"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "budget_plans", sa.Column("monthly_amounts", sa.JSON(), nullable=True)
    )
    op.add_column(
        "raw_transactions", sa.Column("recovery_state", sa.JSON(), nullable=True)
    )
    op.add_column(
        "category_mappings", sa.Column("txn_type", sa.String(), nullable=True)
    )
    op.add_column(
        "users",
        sa.Column("session_version", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("users", sa.Column("reset_digest", sa.String(64), nullable=True))
    op.add_column(
        "users",
        sa.Column("reset_requested_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_column("users", "reset_requested_at")
    op.drop_column("users", "reset_digest")
    op.drop_column("users", "session_version")
    op.drop_column("category_mappings", "txn_type")
    op.drop_column("raw_transactions", "recovery_state")
    op.drop_column("budget_plans", "monthly_amounts")
