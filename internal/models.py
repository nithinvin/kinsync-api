"""Database tables for profiles, pairing, check-ins and alerts.

The schema is specified in kinsync-docs ``design/data-model.md``. It deliberately has no table or
column that could hold raw activity data. Every change here needs an Alembic migration.
"""

# Table classes only describe columns, so they have no methods of their own.
# pylint: disable=too-few-public-methods

from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    DateTime,
    Dialect,
    ForeignKey,
    MetaData,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ROLE_MAX_LENGTH = 20
DISPLAY_NAME_MAX_LENGTH = 50
TOKEN_HASH_LENGTH = 64
PAIRING_CODE_LENGTH = 6
ALERT_FIELD_MAX_LENGTH = 20

PROFILE_ID_COLUMN = 'profiles.id'


class Role(StrEnum):
    """What a profile is used for; one app install has exactly one role."""

    ELDER = 'elder'
    CAREGIVER = 'caregiver'


class AlertType(StrEnum):
    """Why an alert was opened."""

    NO_ACTIVITY = 'no_activity'


class AlertStatus(StrEnum):
    """An alert stays open until a caregiver resolves it."""

    OPEN = 'open'
    RESOLVED = 'resolved'


class UtcDateTime(TypeDecorator[datetime]):  # pylint: disable=too-many-ancestors
    """A timestamp that is always timezone-aware and in UTC.

    PostgreSQL keeps the time zone, but SQLite (used in tests) drops it, so it is added again when
    a value is read.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Convert a value to UTC before it is stored.

        Raises:
            ValueError: if the value has no time zone.
        """
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError('Timestamps must have a time zone')
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Return a stored value as a timezone-aware UTC time."""
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


def utc_now() -> datetime:
    """Return the current UTC time in whole seconds, the precision used in the API."""
    return datetime.now(UTC).replace(microsecond=0)


class Base(DeclarativeBase):
    """Base class of all tables; names every constraint so that migrations can refer to it."""

    metadata = MetaData(
        naming_convention={
            'ix': 'ix_%(table_name)s_%(column_0_N_name)s',
            'uq': 'uq_%(table_name)s_%(column_0_N_name)s',
            'fk': 'fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s',
            'pk': 'pk_%(table_name)s',
        }
    )


class Profile(Base):
    """One person using the app, either an elder or a caregiver."""

    __tablename__ = 'profiles'

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    role: Mapped[str] = mapped_column(String(ROLE_MAX_LENGTH))
    display_name: Mapped[str] = mapped_column(String(DISPLAY_NAME_MAX_LENGTH))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)


class Device(Base):
    """The phone that signs in as a profile. Only the hash of its token is stored."""

    __tablename__ = 'devices'

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    profile_id: Mapped[UUID] = mapped_column(
        ForeignKey(PROFILE_ID_COLUMN, ondelete='CASCADE'), unique=True
    )
    token_hash: Mapped[str] = mapped_column(String(TOKEN_HASH_LENGTH), unique=True)
    fcm_token: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)


class PairingCode(Base):
    """The code an elder currently shows; the row is deleted when the code is used."""

    __tablename__ = 'pairing_codes'

    elder_id: Mapped[UUID] = mapped_column(
        ForeignKey(PROFILE_ID_COLUMN, ondelete='CASCADE'), primary_key=True
    )
    code: Mapped[str] = mapped_column(String(PAIRING_CODE_LENGTH), unique=True)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime)


class Pairing(Base):
    """A link between an elder and one caregiver."""

    __tablename__ = 'pairings'
    __table_args__ = (UniqueConstraint('elder_id', 'caregiver_id'),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    elder_id: Mapped[UUID] = mapped_column(ForeignKey(PROFILE_ID_COLUMN, ondelete='CASCADE'))
    caregiver_id: Mapped[UUID] = mapped_column(
        ForeignKey(PROFILE_ID_COLUMN, ondelete='CASCADE'), index=True
    )
    paired_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    last_checked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class CheckIn(Base):
    """The latest check-in deadline of an elder. Earlier deadlines are not kept."""

    __tablename__ = 'check_ins'

    elder_id: Mapped[UUID] = mapped_column(
        ForeignKey(PROFILE_ID_COLUMN, ondelete='CASCADE'), primary_key=True
    )
    sequence: Mapped[int] = mapped_column(BigInteger)
    next_deadline_at: Mapped[datetime] = mapped_column(UtcDateTime, index=True)
    received_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)


class LastActive(Base):
    """When an elder last used the phone; no row means that nothing is shared (ADR-0008)."""

    __tablename__ = 'last_active'

    elder_id: Mapped[UUID] = mapped_column(
        ForeignKey(PROFILE_ID_COLUMN, ondelete='CASCADE'), primary_key=True
    )
    last_active_at: Mapped[datetime] = mapped_column(UtcDateTime)
    reported_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)


class Alert(Base):
    """A missed check-in deadline that caregivers are told about."""

    __tablename__ = 'alerts'
    __table_args__ = (UniqueConstraint('elder_id', 'missed_deadline_at'),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    elder_id: Mapped[UUID] = mapped_column(ForeignKey(PROFILE_ID_COLUMN, ondelete='CASCADE'))
    alert_type: Mapped[str] = mapped_column(String(ALERT_FIELD_MAX_LENGTH))
    status: Mapped[str] = mapped_column(String(ALERT_FIELD_MAX_LENGTH))
    missed_deadline_at: Mapped[datetime] = mapped_column(UtcDateTime)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    activity_resumed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    resolved_by: Mapped[UUID | None] = mapped_column(
        ForeignKey(PROFILE_ID_COLUMN, ondelete='SET NULL'), index=True
    )


class AlertDelivery(Base):
    """The push of one alert to one caregiver, kept so that a failed push is tried again."""

    __tablename__ = 'alert_deliveries'

    alert_id: Mapped[UUID] = mapped_column(
        ForeignKey('alerts.id', ondelete='CASCADE'), primary_key=True
    )
    caregiver_id: Mapped[UUID] = mapped_column(
        ForeignKey(PROFILE_ID_COLUMN, ondelete='CASCADE'), primary_key=True, index=True
    )
    attempts: Mapped[int] = mapped_column(default=0)
    # Empty once the push was sent or given up.
    next_attempt_at: Mapped[datetime | None] = mapped_column(UtcDateTime, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
