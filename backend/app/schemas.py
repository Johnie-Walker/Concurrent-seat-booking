"""Request bodies. Pydantic validates these before our code runs (422 if invalid)."""

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from .config import settings

_EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class Credentials(BaseModel):
    email: str = Field(pattern=_EMAIL_PATTERN, max_length=254)
    # bcrypt only looks at the first 72 bytes, so longer passwords are rejected.
    password: str = Field(min_length=8, max_length=72)

    @field_validator("email")
    @classmethod
    def normalise_email(cls, v: str) -> str:
        return v.strip().lower()


class RefreshRequest(BaseModel):
    refresh_token: str


class EventCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    starts_at: datetime | None = None
    rows: int = Field(ge=1, le=26)  # rows are lettered A-Z
    seats_per_row: int = Field(ge=1, le=50)


class SeatSelection(BaseModel):
    seat_ids: list[int] = Field(min_length=1, max_length=settings.max_seats_per_request)


class HoldRequest(SeatSelection):
    hold_seconds: int | None = Field(default=None, ge=1, le=900)


class AutoHoldRequest(BaseModel):
    quantity: int = Field(ge=1, le=settings.max_seats_per_request)
    hold_seconds: int | None = Field(default=None, ge=1, le=900)
