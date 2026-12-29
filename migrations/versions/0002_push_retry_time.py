"""Add the time of the next push attempt to alert deliveries.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column and its index; no version before this one stored any delivery."""
    op.add_column(
        'alert_deliveries',
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_alert_deliveries_next_attempt_at', 'alert_deliveries', ['next_attempt_at'])


def downgrade() -> None:
    """Remove the column; pushes that are still waiting are no longer sent."""
    op.drop_index('ix_alert_deliveries_next_attempt_at', 'alert_deliveries')
    op.drop_column('alert_deliveries', 'next_attempt_at')
