from datetime import UTC, date, datetime, time
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class HoldCreate(BaseModel):
    court_id: int = Field(gt=0)
    starts_at: datetime
    ends_at: datetime
    weekly_occurrences: int = Field(default=1, ge=1, le=8)

    @field_validator("starts_at", "ends_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must include a timezone offset")
        return value

    @model_validator(mode="after")
    def validate_interval(self) -> "HoldCreate":
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        if self.starts_at.astimezone(UTC) <= datetime.now(UTC):
            raise ValueError("starts_at must be in the future")
        if self.starts_at.minute or self.starts_at.second or self.starts_at.microsecond:
            raise ValueError("bookings must start on an hour")
        duration = self.ends_at - self.starts_at
        if duration.total_seconds() % 3600:
            raise ValueError("booking duration must be a whole number of hours")
        return self


class BookingOutput(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    member_id: int
    court_id: int
    starts_at: datetime
    ends_at: datetime
    status: str
    hold_expires_at: datetime | None
    quoted_amount: Decimal
    series_id: int | None


class HoldOutput(BaseModel):
    hold: BookingOutput
    occurrence_ids: list[int]
    expires_at: datetime


class CancelOutput(BaseModel):
    id: int
    status: str
    refund_amount: Decimal


class VenueCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    timezone_name: str = Field(min_length=1, max_length=64)
    off_peak_hourly_rate: Decimal = Field(ge=0)


class CourtCreate(BaseModel):
    venue_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=120)


class MemberCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class OpeningHoursCreate(BaseModel):
    weekday: int = Field(ge=0, le=6)
    opens_at: time
    closes_at: time
    closed: bool = False


class PriceRuleCreate(BaseModel):
    weekday: int = Field(ge=0, le=6)
    starts_at: time
    ends_at: time
    hourly_rate: Decimal = Field(ge=0)
    effective_from: date
    effective_until: date | None = None


class BookingSeriesHold(BaseModel):
    court_id: int = Field(gt=0)
    first_starts_at: datetime
    duration_hours: int = Field(ge=1, le=8)
    occurrence_count: int = Field(ge=2, le=8)


class HealthOutput(BaseModel):
    status: str
