"""Shared building blocks for request and response bodies."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict


class StrictRequest(BaseModel):
    """Base for request bodies; unknown fields are rejected so raw data cannot slip in."""

    model_config = ConfigDict(extra='forbid')


class LinkedProfile(BaseModel):
    """The person at the other end of a pairing."""

    id: UUID
    display_name: str


class ErrorResponse(BaseModel):
    """The error body used by every endpoint."""

    detail: str


def error_responses(*status_codes: int) -> dict[int | str, dict[str, object]]:
    """Describe the given error statuses for the generated OpenAPI schema."""
    return {status_code: {'model': ErrorResponse} for status_code in status_codes}
