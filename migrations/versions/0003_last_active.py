"""Add the last active time of an elder and when a caregiver last asked for it.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the table and the column; both start empty."""
    op.create_table(
        'last_active',
        sa.Column('elder_id', sa.Uuid(), nullable=False),
        sa.Column('last_active_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('reported_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ['elder_id'],
            ['profiles.id'],
            name='fk_last_active_elder_id_profiles',
            ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('elder_id', name='pk_last_active'),
    )
    op.add_column(
        'pairings', sa.Column('last_checked_at', sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    """Remove both; phones report the time again after the next upgrade."""
    op.drop_column('pairings', 'last_checked_at')
    op.drop_table('last_active')
