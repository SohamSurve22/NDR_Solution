"""add tms_poll_state checkpoint table and resolution action tms response columns

Revision ID: e0f1a2b3c4d5
Revises: d9e0f1a2b3c4
"""

from alembic import op
import sqlalchemy as sa


revision = "e0f1a2b3c4d5"
down_revision = "d9e0f1a2b3c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("resolution_actions", sa.Column("tms_http_status", sa.Integer(), nullable=True))
    op.add_column("resolution_actions", sa.Column("tms_response_summary", sa.JSON(), nullable=True))
    op.add_column("resolution_actions", sa.Column("trace_id", sa.String(length=200), nullable=True))

    op.create_table(
        "tms_poll_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("last_page", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_seen_ndr_id", sa.String(length=100), nullable=True),
        sa.Column("is_running", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_poll_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_poll_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=100), nullable=True),
        sa.Column("events_ingested_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("conversations_initiated_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_tms_poll_state_name"), "tms_poll_state", ["name"], unique=True)


def downgrade() -> None:
    op.drop_index(op.f("ix_tms_poll_state_name"), table_name="tms_poll_state")
    op.drop_table("tms_poll_state")
    op.drop_column("resolution_actions", "trace_id")
    op.drop_column("resolution_actions", "tms_response_summary")
    op.drop_column("resolution_actions", "tms_http_status")
