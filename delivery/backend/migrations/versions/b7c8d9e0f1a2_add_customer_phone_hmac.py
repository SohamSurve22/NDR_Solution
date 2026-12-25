"""add stable customer phone identity to encrypted shipment data

Revision ID: b7c8d9e0f1a2
Revises: a1b2c3d4e5f6
"""
from alembic import op
import sqlalchemy as sa


revision = "b7c8d9e0f1a2"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "shipment_private_data",
        sa.Column("customer_phone_hmac", sa.String(length=128), nullable=True),
    )
    op.create_index(
        "ix_shipment_private_data_customer_phone_hmac",
        "shipment_private_data",
        ["customer_phone_hmac"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_shipment_private_data_customer_phone_hmac",
        table_name="shipment_private_data",
    )
    op.drop_column("shipment_private_data", "customer_phone_hmac")
