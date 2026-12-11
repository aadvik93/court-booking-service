"""HTTP API for court bookings."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from .config import DEV_MEMBER_ID, HOLD_TTL_SECONDS, MAX_ACTIVE_BOOKING_UNITS
from .database import get_session
from .models import (
    Booking,
    BookingSeries,
    Court,
    IdempotencyRecord,
    Member,
    PriceRule,
    Venue,
    VenueHours,
)
from .schemas import (
    BookingOutput,
    CancelOutput,
    CourtCreate,
    HoldCreate,
    HoldOutput,
    MemberCreate,
    OpeningHoursCreate,
    PriceRuleCreate,
    VenueCreate,
)

app = FastAPI(title="Court Booking Service", version="0.1.0")
DbSession = Annotated[Session, Depends(get_session)]
FromTimestamp = Annotated[datetime, Query(alias="from")]
ToTimestamp = Annotated[datetime, Query(alias="to")]


def member_id_from_header(value: int | None) -> int:
    return value if value is not None else DEV_MEMBER_ID


def require_member(session: Session, member_id: int, lock: bool = False) -> Member:
    query = select(Member).where(Member.id == member_id)
    if lock:
        query = query.with_for_update()
    member = session.scalar(query)
    if member is None or not member.active:
        raise HTTPException(status_code=404, detail="Member not found")
    return member


def expire_holds(session: Session, member_id: int | None = None) -> None:
    query = update(Booking).where(
        Booking.status == "HELD",
        Booking.hold_expires_at <= func.transaction_timestamp(),
    )
    if member_id is not None:
        query = query.where(Booking.member_id == member_id)
    session.execute(query.values(status="EXPIRED"))


def booking_units(session: Session, member_id: int) -> int:
    singles = (
        session.scalar(
            select(func.count(Booking.id)).where(
                Booking.member_id == member_id,
                Booking.series_id.is_(None),
                Booking.status.in_(("HELD", "CONFIRMED")),
                Booking.ends_at > func.transaction_timestamp(),
            )
        )
        or 0
    )
    series = (
        session.scalar(
            select(func.count(func.distinct(Booking.series_id))).where(
                Booking.member_id == member_id,
                Booking.series_id.is_not(None),
                Booking.status.in_(("HELD", "CONFIRMED")),
                Booking.ends_at > func.transaction_timestamp(),
            )
        )
        or 0
    )
    return int(singles + series)


def get_court_venue(session: Session, court_id: int) -> tuple[Court, Venue]:
    result = session.execute(
        select(Court, Venue)
        .join(Venue, Venue.id == Court.venue_id)
        .where(Court.id == court_id, Court.active.is_(True), Venue.active.is_(True))
    ).first()
    if result is None:
        raise HTTPException(status_code=404, detail="Court not found")
    return result[0], result[1]


def quote_price(session: Session, venue: Venue, starts: datetime, ends: datetime) -> Decimal:
    try:
        zone = ZoneInfo(venue.timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise HTTPException(status_code=500, detail="Venue timezone is invalid") from exc
    total = Decimal("0.00")
    cursor = starts.astimezone(zone)
    local_end = ends.astimezone(zone)
    while cursor < local_end:
        next_hour = cursor + timedelta(hours=1)
        if next_hour > local_end or next_hour.date() != cursor.date():
            raise HTTPException(
                status_code=422, detail="Bookings must use whole hours within one day"
            )
        opening = session.scalar(
            select(VenueHours).where(
                VenueHours.venue_id == venue.id, VenueHours.weekday == cursor.weekday()
            )
        )
        start_time, end_time = (
            cursor.time().replace(tzinfo=None),
            next_hour.time().replace(tzinfo=None),
        )
        if (
            opening is None
            or opening.closed
            or start_time < opening.opens_at
            or end_time > opening.closes_at
        ):
            raise HTTPException(status_code=422, detail="Requested time is outside opening hours")
        rule = session.scalar(
            select(PriceRule)
            .where(
                PriceRule.venue_id == venue.id,
                PriceRule.weekday == cursor.weekday(),
                PriceRule.starts_at <= start_time,
                PriceRule.ends_at >= end_time,
                PriceRule.effective_from <= cursor.date(),
                (
                    PriceRule.effective_until.is_(None)
                    | (PriceRule.effective_until >= cursor.date())
                ),
            )
            .order_by(PriceRule.id)
        )
        total += rule.hourly_rate if rule is not None else venue.off_peak_hourly_rate
        cursor = next_hour
    return total.quantize(Decimal("0.01"))


def payload_hash(body: dict[str, object]) -> str:
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def idempotent_result(
    session: Session, member_id: int, operation: str, key: str | None, digest: str
) -> dict[str, object] | None:
    if key is None:
        return None
    record = session.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.member_id == member_id,
            IdempotencyRecord.operation == operation,
            IdempotencyRecord.key == key,
        )
    )
    if record is None:
        return None
    if record.request_hash != digest:
        raise HTTPException(status_code=409, detail="Idempotency-Key reused with different input")
    return record.response_body


def save_idempotent_result(
    session: Session,
    member_id: int,
    operation: str,
    key: str | None,
    digest: str,
    body: dict[str, object],
) -> None:
    if key is not None:
        session.add(
            IdempotencyRecord(
                member_id=member_id,
                operation=operation,
                key=key,
                request_hash=digest,
                response_body=body,
            )
        )


def refund_amount(quoted_amount: Decimal, starts_at: datetime, cancelled_at: datetime) -> Decimal:
    if starts_at - cancelled_at >= timedelta(hours=24):
        return quoted_amount
    return Decimal("0.00")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/members", status_code=status.HTTP_201_CREATED)
def create_member(payload: MemberCreate, session: DbSession) -> dict[str, object]:
    with session.begin():
        member = Member(name=payload.name)
        session.add(member)
        session.flush()
        return {"id": member.id, "name": member.name}


@app.post("/venues", status_code=status.HTTP_201_CREATED)
def create_venue(payload: VenueCreate, session: DbSession) -> dict[str, object]:
    try:
        ZoneInfo(payload.timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise HTTPException(status_code=422, detail="Unknown IANA timezone") from exc
    with session.begin():
        venue = Venue(
            name=payload.name,
            timezone_name=payload.timezone_name,
            off_peak_hourly_rate=payload.off_peak_hourly_rate,
        )
        session.add(venue)
        session.flush()
        return {"id": venue.id, "name": venue.name}


@app.post("/venues/{venue_id}/hours", status_code=status.HTTP_201_CREATED)
def set_venue_hours(
    venue_id: int, payload: OpeningHoursCreate, session: DbSession
) -> dict[str, object]:
    opens, closes = payload.opens_at, payload.closes_at
    if not payload.closed and closes <= opens:
        raise HTTPException(status_code=422, detail="Closing time must be later than opening time")
    with session.begin():
        if session.get(Venue, venue_id) is None:
            raise HTTPException(status_code=404, detail="Venue not found")
        hours = session.scalar(
            select(VenueHours).where(
                VenueHours.venue_id == venue_id, VenueHours.weekday == payload.weekday
            )
        )
        if hours is None:
            hours = VenueHours(venue_id=venue_id, weekday=payload.weekday)
            session.add(hours)
        hours.opens_at, hours.closes_at, hours.closed = opens, closes, payload.closed
        session.flush()
        return {"id": hours.id, "weekday": hours.weekday, "closed": hours.closed}


@app.post("/venues/{venue_id}/price-rules", status_code=status.HTTP_201_CREATED)
def add_price_rule(
    venue_id: int, payload: PriceRuleCreate, session: DbSession
) -> dict[str, object]:
    starts, ends = payload.starts_at, payload.ends_at
    if ends <= starts:
        raise HTTPException(status_code=422, detail="Price period must have positive duration")
    if payload.effective_until and payload.effective_until < payload.effective_from:
        raise HTTPException(status_code=422, detail="Effective date range is invalid")
    with session.begin():
        if session.get(Venue, venue_id) is None:
            raise HTTPException(status_code=404, detail="Venue not found")
        rule = PriceRule(
            venue_id=venue_id,
            weekday=payload.weekday,
            starts_at=starts,
            ends_at=ends,
            hourly_rate=payload.hourly_rate,
            effective_from=payload.effective_from,
            effective_until=payload.effective_until,
        )
        session.add(rule)
        session.flush()
        return {"id": rule.id, "hourly_rate": str(rule.hourly_rate)}


@app.post("/courts", status_code=status.HTTP_201_CREATED)
def create_court(payload: CourtCreate, session: DbSession) -> dict[str, object]:
    with session.begin():
        if session.get(Venue, payload.venue_id) is None:
            raise HTTPException(status_code=404, detail="Venue not found")
        court = Court(venue_id=payload.venue_id, name=payload.name)
        session.add(court)
        session.flush()
        return {"id": court.id, "venue_id": court.venue_id, "name": court.name}


@app.post("/holds", response_model=HoldOutput, status_code=status.HTTP_201_CREATED)
def create_hold(
    payload: HoldCreate,
    session: DbSession,
    member_header: Annotated[int | None, Header(alias="X-Member-ID")] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> HoldOutput | dict[str, object]:
    member_id = member_id_from_header(member_header)
    digest = payload_hash(payload.model_dump(mode="json"))
    try:
        with session.begin():
            require_member(session, member_id, lock=True)
            replay = idempotent_result(session, member_id, "hold", idempotency_key, digest)
            if replay is not None:
                return replay
            expire_holds(session, member_id)
            if booking_units(session, member_id) >= MAX_ACTIVE_BOOKING_UNITS:
                raise HTTPException(status_code=409, detail="Member has reached the booking limit")
            court, venue = get_court_venue(session, payload.court_id)
            database_now = session.scalar(select(func.transaction_timestamp()))
            if database_now is None:
                raise HTTPException(status_code=500, detail="Database time unavailable")
            expiry = database_now + timedelta(seconds=HOLD_TTL_SECONDS)
            duration = payload.ends_at - payload.starts_at
            local_start = payload.starts_at.astimezone(ZoneInfo(venue.timezone_name))
            starts = [
                datetime.combine(
                    local_start.date() + timedelta(days=7 * index),
                    local_start.time().replace(tzinfo=None),
                    tzinfo=ZoneInfo(venue.timezone_name),
                ).astimezone(UTC)
                for index in range(payload.weekly_occurrences)
            ]
            series: BookingSeries | None = None
            if payload.weekly_occurrences > 1:
                series = BookingSeries(
                    member_id=member_id,
                    court_id=court.id,
                    first_date=local_start.date(),
                    local_start_time=local_start.time().replace(tzinfo=None),
                    duration_minutes=int(duration.total_seconds() / 60),
                    occurrence_count=payload.weekly_occurrences,
                )
                session.add(series)
                session.flush()
            rows: list[Booking] = []
            for starts_at in starts:
                ends_at = starts_at + duration
                session.execute(
                    update(Booking)
                    .where(
                        Booking.court_id == court.id,
                        Booking.status == "HELD",
                        Booking.hold_expires_at <= func.transaction_timestamp(),
                        Booking.starts_at < ends_at,
                        Booking.ends_at > starts_at,
                    )
                    .values(status="EXPIRED")
                )
                price = quote_price(session, venue, starts_at, ends_at)
                row = Booking(
                    member_id=member_id,
                    court_id=court.id,
                    series_id=series.id if series else None,
                    starts_at=starts_at,
                    ends_at=ends_at,
                    status="HELD",
                    hold_expires_at=expiry,
                    quoted_amount=price,
                )
                session.add(row)
                rows.append(row)
            session.flush()
            body = HoldOutput(
                hold=BookingOutput.model_validate(rows[0]),
                occurrence_ids=[row.id for row in rows],
                expires_at=expiry,
            ).model_dump(mode="json")
            save_idempotent_result(session, member_id, "hold", idempotency_key, digest, body)
            return body
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Requested court time is unavailable") from exc
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) != "40P01":
            raise
        raise HTTPException(
            status_code=409, detail="Concurrent booking conflict; please retry"
        ) from exc


@app.post("/holds/{hold_id}/confirm", response_model=BookingOutput)
def confirm_hold(
    hold_id: int,
    session: DbSession,
    member_header: Annotated[int | None, Header(alias="X-Member-ID")] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> BookingOutput | dict[str, object]:
    member_id = member_id_from_header(member_header)
    operation = f"confirm:{hold_id}"
    digest = payload_hash({"hold_id": hold_id})
    expired = False
    body: dict[str, object] | None = None
    with session.begin():
        require_member(session, member_id, lock=True)
        replay = idempotent_result(session, member_id, operation, idempotency_key, digest)
        if replay is not None:
            return replay
        hold = session.scalar(select(Booking).where(Booking.id == hold_id).with_for_update())
        if hold is None or hold.member_id != member_id:
            raise HTTPException(status_code=404, detail="Hold not found")
        if hold.status == "CONFIRMED":
            body = BookingOutput.model_validate(hold).model_dump(mode="json")
            save_idempotent_result(session, member_id, operation, idempotency_key, digest, body)
            return body
        if hold.status != "HELD":
            raise HTTPException(status_code=409, detail="Hold is no longer confirmable")
        now = session.scalar(select(func.transaction_timestamp()))
        if now is None:
            raise HTTPException(status_code=500, detail="Database time unavailable")
        rows = [hold]
        if hold.series_id is not None:
            rows = list(
                session.scalars(
                    select(Booking)
                    .where(Booking.series_id == hold.series_id)
                    .order_by(Booking.starts_at)
                    .with_for_update()
                ).all()
            )
        expired = any(
            row.status != "HELD" or row.hold_expires_at is None or row.hold_expires_at <= now
            for row in rows
        )
        if expired:
            for row in rows:
                if row.status == "HELD":
                    row.status = "EXPIRED"
        else:
            for row in rows:
                row.status, row.hold_expires_at = "CONFIRMED", None
            body = BookingOutput.model_validate(hold).model_dump(mode="json")
            save_idempotent_result(session, member_id, operation, idempotency_key, digest, body)
    if expired:
        raise HTTPException(status_code=409, detail="Hold or series occurrence has expired")
    if body is None:
        raise HTTPException(status_code=500, detail="Confirmation response unavailable")
    return body


@app.post("/bookings/{booking_id}/cancel", response_model=CancelOutput)
def cancel_booking(
    booking_id: int,
    session: DbSession,
    member_header: Annotated[int | None, Header(alias="X-Member-ID")] = None,
) -> CancelOutput:
    member_id = member_id_from_header(member_header)
    with session.begin():
        require_member(session, member_id)
        booking = session.scalar(select(Booking).where(Booking.id == booking_id).with_for_update())
        if booking is None or booking.member_id != member_id:
            raise HTTPException(status_code=404, detail="Booking not found")
        if booking.status == "CANCELLED":
            return CancelOutput(
                id=booking.id, status=booking.status, refund_amount=booking.refund_amount
            )
        if booking.status != "CONFIRMED":
            raise HTTPException(status_code=409, detail="Only confirmed bookings can be cancelled")
        now = session.scalar(select(func.transaction_timestamp()))
        if now is None:
            raise HTTPException(status_code=500, detail="Database time unavailable")
        booking.refund_amount = refund_amount(booking.quoted_amount, booking.starts_at, now)
        booking.status, booking.cancelled_at = "CANCELLED", now
        return CancelOutput(
            id=booking.id, status=booking.status, refund_amount=booking.refund_amount
        )


@app.get("/courts/{court_id}/availability")
def court_availability(
    court_id: int,
    session: DbSession,
    starts_at: FromTimestamp,
    ends_at: ToTimestamp,
) -> dict[str, object]:
    if (
        starts_at.tzinfo is None
        or ends_at.tzinfo is None
        or ends_at <= starts_at
        or ends_at - starts_at > timedelta(days=31)
    ):
        raise HTTPException(
            status_code=422, detail="Provide an ordered offset-aware range up to 31 days"
        )
    with session.begin():
        court, venue = get_court_venue(session, court_id)
        expire_holds(session)
        zone = ZoneInfo(venue.timezone_name)
        first_day, last_day = starts_at.astimezone(zone).date(), ends_at.astimezone(zone).date()
        slots: list[dict[str, object]] = []
        day = first_day
        while day <= last_day:
            opening = session.scalar(
                select(VenueHours).where(
                    VenueHours.venue_id == venue.id, VenueHours.weekday == day.weekday()
                )
            )
            if opening is not None and not opening.closed:
                cursor = datetime.combine(day, opening.opens_at, tzinfo=zone)
                closing = datetime.combine(day, opening.closes_at, tzinfo=zone)
                while cursor + timedelta(hours=1) <= closing:
                    end = cursor + timedelta(hours=1)
                    start_utc, end_utc = cursor.astimezone(UTC), end.astimezone(UTC)
                    if start_utc >= starts_at.astimezone(UTC) and end_utc <= ends_at.astimezone(
                        UTC
                    ):
                        occupied = session.scalar(
                            select(Booking.id)
                            .where(
                                Booking.court_id == court.id,
                                Booking.status.in_(("HELD", "CONFIRMED")),
                                Booking.starts_at < end_utc,
                                Booking.ends_at > start_utc,
                            )
                            .limit(1)
                        )
                        slots.append(
                            {
                                "starts_at": cursor.isoformat(),
                                "ends_at": end.isoformat(),
                                "available": occupied is None,
                            }
                        )
                    cursor = end
            day += timedelta(days=1)
        return {"court_id": court.id, "timezone": venue.timezone_name, "slots": slots}


@app.get("/courts/{court_id}/utilization")
def court_utilization(
    court_id: int,
    session: DbSession,
    week_of: Annotated[date, Query()],
) -> dict[str, object]:
    with session.begin():
        court, venue = get_court_venue(session, court_id)
        zone = ZoneInfo(venue.timezone_name)
        local_monday = week_of - timedelta(days=week_of.weekday())
        start = datetime.combine(local_monday, time.min, tzinfo=zone)
        end = start + timedelta(days=7)
        booked_minutes = session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        func.extract(
                            "epoch",
                            func.least(Booking.ends_at, end.astimezone(UTC))
                            - func.greatest(Booking.starts_at, start.astimezone(UTC)),
                        )
                    ),
                    0,
                )
            ).where(
                Booking.court_id == court_id,
                Booking.status == "CONFIRMED",
                Booking.starts_at < end.astimezone(UTC),
                Booking.ends_at > start.astimezone(UTC),
            )
        )
        opening_minutes = 0
        for weekday in range(7):
            hours = session.scalar(
                select(VenueHours).where(
                    VenueHours.venue_id == venue.id, VenueHours.weekday == weekday
                )
            )
            if hours is not None and not hours.closed:
                opening_minutes += int(
                    (
                        datetime.combine(date.min, hours.closes_at)
                        - datetime.combine(date.min, hours.opens_at)
                    ).total_seconds()
                    / 60
                )
        booked = Decimal(str(booked_minutes or 0)) / Decimal(60)
        available = Decimal(opening_minutes) / Decimal(60)
        return {
            "court_id": court_id,
            "week_start": local_monday.isoformat(),
            "booked_hours": str(booked),
            "bookable_hours": str(available),
            "utilization": str((booked / available).quantize(Decimal("0.0001")))
            if available
            else "0",
        }
