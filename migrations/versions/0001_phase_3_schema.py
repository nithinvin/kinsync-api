"""Phase-3 schema: profiles, devices, pairing, check-ins and alerts.

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def _timestamp(name: str, nullable: bool = False) -> sa.Column:
    """Return a timestamp column with time zone."""
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _profile_reference(table: str, name: str, ondelete: str = 'CASCADE') -> sa.ForeignKeyConstraint:
    """Return a named foreign key from the given column to the profiles table."""
    return sa.ForeignKeyConstraint(
        [name], ['profiles.id'], name=f'fk_{table}_{name}_profiles', ondelete=ondelete
    )


def _create_profile_tables() -> None:
    """Create the tables for profiles and their devices."""
    op.create_table(
        'profiles',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('role', sa.String(20), nullable=False),
        sa.Column('display_name', sa.String(50), nullable=False),
        _timestamp('created_at'),
        sa.PrimaryKeyConstraint('id', name='pk_profiles'),
    )
    op.create_table(
        'devices',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('profile_id', sa.Uuid(), nullable=False),
        sa.Column('token_hash', sa.String(64), nullable=False),
        sa.Column('fcm_token', sa.Text(), nullable=True),
        _timestamp('created_at'),
        _profile_reference('devices', 'profile_id'),
        sa.PrimaryKeyConstraint('id', name='pk_devices'),
        sa.UniqueConstraint('profile_id', name='uq_devices_profile_id'),
        sa.UniqueConstraint('token_hash', name='uq_devices_token_hash'),
    )


def _create_pairing_tables() -> None:
    """Create the tables for pairing codes and pairings."""
    op.create_table(
        'pairing_codes',
        sa.Column('elder_id', sa.Uuid(), nullable=False),
        sa.Column('code', sa.String(6), nullable=False),
        _timestamp('expires_at'),
        _profile_reference('pairing_codes', 'elder_id'),
        sa.PrimaryKeyConstraint('elder_id', name='pk_pairing_codes'),
        sa.UniqueConstraint('code', name='uq_pairing_codes_code'),
    )
    op.create_table(
        'pairings',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('elder_id', sa.Uuid(), nullable=False),
        sa.Column('caregiver_id', sa.Uuid(), nullable=False),
        _timestamp('paired_at'),
        _profile_reference('pairings', 'elder_id'),
        _profile_reference('pairings', 'caregiver_id'),
        sa.PrimaryKeyConstraint('id', name='pk_pairings'),
        sa.UniqueConstraint('elder_id', 'caregiver_id', name='uq_pairings_elder_id_caregiver_id'),
    )
    op.create_index('ix_pairings_caregiver_id', 'pairings', ['caregiver_id'])


def _create_alert_tables() -> None:
    """Create the tables for check-in deadlines, alerts and their pushes."""
    op.create_table(
        'check_ins',
        sa.Column('elder_id', sa.Uuid(), nullable=False),
        sa.Column('sequence', sa.BigInteger(), nullable=False),
        _timestamp('next_deadline_at'),
        _timestamp('received_at'),
        _profile_reference('check_ins', 'elder_id'),
        sa.PrimaryKeyConstraint('elder_id', name='pk_check_ins'),
    )
    op.create_index('ix_check_ins_next_deadline_at', 'check_ins', ['next_deadline_at'])
    op.create_table(
        'alerts',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('elder_id', sa.Uuid(), nullable=False),
        sa.Column('alert_type', sa.String(20), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        _timestamp('missed_deadline_at'),
        _timestamp('created_at'),
        _timestamp('activity_resumed_at', nullable=True),
        _timestamp('resolved_at', nullable=True),
        sa.Column('resolved_by', sa.Uuid(), nullable=True),
        _profile_reference('alerts', 'elder_id'),
        _profile_reference('alerts', 'resolved_by', ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id', name='pk_alerts'),
        sa.UniqueConstraint(
            'elder_id', 'missed_deadline_at', name='uq_alerts_elder_id_missed_deadline_at'
        ),
    )
    op.create_index('ix_alerts_resolved_by', 'alerts', ['resolved_by'])
    op.create_table(
        'alert_deliveries',
        sa.Column('alert_id', sa.Uuid(), nullable=False),
        sa.Column('caregiver_id', sa.Uuid(), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        _timestamp('sent_at', nullable=True),
        sa.ForeignKeyConstraint(
            ['alert_id'],
            ['alerts.id'],
            name='fk_alert_deliveries_alert_id_alerts',
            ondelete='CASCADE',
        ),
        _profile_reference('alert_deliveries', 'caregiver_id'),
        sa.PrimaryKeyConstraint('alert_id', 'caregiver_id', name='pk_alert_deliveries'),
    )
    op.create_index('ix_alert_deliveries_caregiver_id', 'alert_deliveries', ['caregiver_id'])


def upgrade() -> None:
    """Create all Phase-3 tables."""
    _create_profile_tables()
    _create_pairing_tables()
    _create_alert_tables()


def downgrade() -> None:
    """Drop all Phase-3 tables; everything stored in them is lost."""
    op.drop_table('alert_deliveries')
    op.drop_table('alerts')
    op.drop_table('check_ins')
    op.drop_table('pairings')
    op.drop_table('pairing_codes')
    op.drop_table('devices')
    op.drop_table('profiles')
