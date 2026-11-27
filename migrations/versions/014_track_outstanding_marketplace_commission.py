"""Track marketplace commission owed on seller-direct payments.

Revision ID: 014
Revises: 013
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "014"
down_revision = "013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    if "online_orders" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("online_orders")}
    if "commission_status" in columns:
        return

    op.add_column(
        "online_orders",
        sa.Column(
            "commission_status",
            sa.String(length=20),
            nullable=True,
            server_default="NOT_DUE",
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE online_orders
            SET commission_status = CASE
                WHEN payment_status = 'PAID' AND commission_amount > 0 THEN 'OWED'
                ELSE 'NOT_DUE'
            END,
            business_payout = total_amount
            """
        )
    )
    op.alter_column(
        "online_orders",
        "commission_status",
        existing_type=sa.String(length=20),
        nullable=False,
    )


def downgrade() -> None:
    inspector = inspect(op.get_bind())
    if "online_orders" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("online_orders")}
    if "commission_status" not in columns:
        return

    op.execute(
        sa.text(
            """
            UPDATE online_orders
            SET business_payout = total_amount - commission_amount
            """
        )
    )
    op.drop_column("online_orders", "commission_status")
