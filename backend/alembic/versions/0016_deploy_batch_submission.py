"""Persist atomic batch submission identity without changing historical batches."""
from alembic import op
import sqlalchemy as sa

revision = "0016_deploy_batch_submission"
down_revision = "0015_browser_sessions"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "deploy_batch_submission",
        sa.Column("operator_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True),
        sa.Column("idempotency_key", sa.String(64), primary_key=True),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("authorization_scope", sa.String(64), nullable=False),
        sa.Column("batch_id", sa.Integer(), sa.ForeignKey("deploy_batch.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("deploy_batch_submission")
