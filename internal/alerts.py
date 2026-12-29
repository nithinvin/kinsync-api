"""Alerts as seen by caregivers: list, detail and resolving."""

import logging
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import Row, Select, and_, select, update
from sqlalchemy.orm import aliased

from internal.auth import CurrentCaregiver
from internal.database import SessionDependency
from internal.models import Alert, AlertStatus, Pairing, Profile, utc_now
from internal.schemas import LinkedProfile, error_responses

MAX_LISTED_ALERTS = 50

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix='/alerts',
    tags=['alerts'],
    responses=error_responses(status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
)


class AlertFilter(StrEnum):
    """Which alerts to list."""

    OPEN = 'open'
    RESOLVED = 'resolved'
    ALL = 'all'


class AlertItem(BaseModel):
    """One alert; it says nothing about what the elder did or when."""

    id: UUID
    elder: LinkedProfile
    alert_type: str
    status: str
    created_at: datetime
    activity_resumed_at: datetime | None
    resolved_at: datetime | None
    resolved_by: str | None


class AlertsResponse(BaseModel):
    """Alerts of all elders linked to the caller, newest first."""

    alerts: list[AlertItem]


def _select_alerts(caregiver_id: UUID) -> Select[Any]:
    """Select the alerts that the caregiver may see, with the names of the people involved."""
    elder, resolver = aliased(Profile), aliased(Profile)
    return (
        select(
            Alert,
            elder.display_name.label('elder_name'),
            resolver.display_name.label('resolver_name'),
        )
        .join(
            Pairing,
            and_(Pairing.elder_id == Alert.elder_id, Pairing.caregiver_id == caregiver_id),
        )
        .join(elder, elder.id == Alert.elder_id)
        .outerjoin(resolver, resolver.id == Alert.resolved_by)
    )


def _to_item(row: Row[Any]) -> AlertItem:
    """Convert a row of _select_alerts to its response body."""
    alert: Alert = row.Alert
    return AlertItem(
        id=alert.id,
        elder=LinkedProfile(id=alert.elder_id, display_name=row.elder_name),
        alert_type=alert.alert_type,
        status=alert.status,
        created_at=alert.created_at,
        activity_resumed_at=alert.activity_resumed_at,
        resolved_at=alert.resolved_at,
        resolved_by=row.resolver_name,
    )


async def _get_item(session: SessionDependency, caregiver_id: UUID, alert_id: UUID) -> AlertItem:
    """Return one alert that the caregiver may see.

    Raises:
        HTTPException: with status 404 if there is no such alert for this caregiver.
    """
    result = await session.execute(_select_alerts(caregiver_id).where(Alert.id == alert_id))
    row = result.one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Alert not found')
    return _to_item(row)


@router.get('')
async def list_alerts(
    caregiver: CurrentCaregiver,
    session: SessionDependency,
    alert_filter: Annotated[AlertFilter, Query(alias='status')] = AlertFilter.OPEN,
) -> AlertsResponse:
    """List the newest alerts of the elders linked to the caregiver."""
    query = _select_alerts(caregiver.id)
    if alert_filter != AlertFilter.ALL:
        query = query.where(Alert.status == alert_filter.value)
    rows = await session.execute(
        query.order_by(Alert.created_at.desc(), Alert.id).limit(MAX_LISTED_ALERTS)
    )
    return AlertsResponse(alerts=[_to_item(row) for row in rows])


@router.get('/{alert_id}', responses=error_responses(status.HTTP_404_NOT_FOUND))
async def get_alert(
    alert_id: UUID, caregiver: CurrentCaregiver, session: SessionDependency
) -> AlertItem:
    """Return one alert.

    Raises:
        HTTPException: with status 404 if there is no such alert for this caregiver.
    """
    return await _get_item(session, caregiver.id, alert_id)


@router.post('/{alert_id}/acknowledge', responses=error_responses(status.HTTP_404_NOT_FOUND))
async def acknowledge_alert(
    alert_id: UUID, caregiver: CurrentCaregiver, session: SessionDependency
) -> AlertItem:
    """Resolve the alert for all caregivers (FR-6.3); a resolved alert is returned unchanged.

    Raises:
        HTTPException: with status 404 if there is no such alert for this caregiver.
    """
    linked_elder_ids = select(Pairing.elder_id).where(Pairing.caregiver_id == caregiver.id)
    # The condition on the status makes the first of several simultaneous calls win.
    resolved_id = await session.scalar(
        update(Alert)
        .where(
            Alert.id == alert_id,
            Alert.status == AlertStatus.OPEN,
            Alert.elder_id.in_(linked_elder_ids),
        )
        .values(status=AlertStatus.RESOLVED, resolved_at=utc_now(), resolved_by=caregiver.id)
        .returning(Alert.id)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    if resolved_id is not None:
        logger.info('Caregiver %s resolved alert %s', caregiver.id, alert_id)
    return await _get_item(session, caregiver.id, alert_id)
