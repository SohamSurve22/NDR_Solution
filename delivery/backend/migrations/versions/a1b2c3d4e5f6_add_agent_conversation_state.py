"""add agent conversation state and takeover metadata

Revision ID: a1b2c3d4e5f6
Revises: 685732aeb95d
"""
from alembic import op
import sqlalchemy as sa

revision = "a1b2c3d4e5f6"
down_revision = "685732aeb95d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The historical migration already created this column. Keep existing
    # values and make the database default match the ORM default for future
    # rows. If an older deployed database predates the historical column, the
    # deployment must reconcile it before applying this revision.
    op.alter_column("conversations", "human_takeover", existing_type=sa.Boolean(), existing_nullable=False, server_default=sa.false())
    op.add_column("conversations", sa.Column("resolution_status", sa.String(30), nullable=False, server_default="unresolved"))
    op.add_column("conversations", sa.Column("pending_action", sa.JSON(), nullable=True))
    op.add_column("conversations", sa.Column("clarification_request", sa.JSON(), nullable=True))
    op.add_column("conversations", sa.Column("clarification_attempts", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("conversations", sa.Column("reminder_sent", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("conversations", sa.Column("reminder_deadline", sa.DateTime(timezone=True), nullable=True))
    op.add_column("conversations", sa.Column("reminder_accepted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("conversations", sa.Column("takeover_reason", sa.String(50), nullable=True))
    op.add_column("conversations", sa.Column("takeover_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("conversations", sa.Column("takeover_operator_id", sa.String(100), nullable=True))
    op.add_column("conversations", sa.Column("handback_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("conversations", sa.Column("handback_operator_id", sa.String(100), nullable=True))
    op.add_column("messages", sa.Column("message_kind", sa.String(30), nullable=True))
    op.add_column("messages", sa.Column("response_deadline", sa.DateTime(timezone=True), nullable=True))
    op.add_column("messages", sa.Column("provider_accepted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("messages", sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("messages", sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("messages", sa.Column("failure_reason", sa.String(100), nullable=True))


def downgrade() -> None:
    op.alter_column("conversations", "human_takeover", existing_type=sa.Boolean(), existing_nullable=False, server_default=None)
    for name in ("failure_reason", "failed_at", "delivered_at", "provider_accepted_at", "response_deadline", "message_kind"):
        op.drop_column("messages", name)
    for name in ("handback_operator_id", "handback_at", "takeover_operator_id", "takeover_at", "takeover_reason", "reminder_accepted_at", "reminder_deadline", "reminder_sent", "clarification_attempts", "clarification_request", "pending_action", "resolution_status"):
        op.drop_column("conversations", name)
