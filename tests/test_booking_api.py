from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from threading import Barrier
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.database import get_session
from app.main import app
from app.models import Booking, BookingSeries, Court, Member, Venue, VenueHours


def seed_court(postgres_engine: Any) -> tuple[int, int, datetime]:
    suffix = uuid4().hex[:12]
    with Session(postgres_engine) as session:
        member = Member(name=f"API member {suffix}")
        venue = Venue(
            name=f"API venue {suffix}",
            timezone_name="UTC",
            off_peak_hourly_rate=20,
        )
        session.add_all([member, venue])
        session.flush()
        session.add_all(
            [
                VenueHours(
                    venue_id=venue.id,
                    weekday=weekday,
                    opens_at=time(8),
                    closes_at=time(22),
                    closed=False,
                )
                for weekday in range(7)
            ]
        )
        court = Court(venue_id=venue.id, name=f"API court {suffix}")
        session.add(court)
        session.commit()
        member_id, court_id = member.id, court.id

    booking_day = date.today() + timedelta(days=14)
    starts_at = datetime.combine(booking_day, time(10), tzinfo=UTC)
    return member_id, court_id, starts_at


def test_keyless_confirmation_retry_returns_same_booking(postgres_engine: Any) -> None:
    member_id, court_id, starts_at = seed_court(postgres_engine)

    def session_override() -> Iterator[Session]:
        with Session(postgres_engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    try:
        with TestClient(app) as client:
            hold_response = client.post(
                "/holds",
                headers={"X-Member-ID": str(member_id)},
                json={
                    "court_id": court_id,
                    "starts_at": starts_at.isoformat(),
                    "ends_at": (starts_at + timedelta(hours=1)).isoformat(),
                },
            )
            assert hold_response.status_code == 201, hold_response.text
            hold_id = hold_response.json()["hold"]["id"]

        barrier = Barrier(2)

        def confirm_same_hold() -> tuple[int, int]:
            barrier.wait(timeout=10)
            with TestClient(app) as client:
                response = client.post(
                    f"/holds/{hold_id}/confirm", headers={"X-Member-ID": str(member_id)}
                )
                return response.status_code, response.json()["id"]

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: confirm_same_hold(), range(2)))
        assert results == [(200, hold_id), (200, hold_id)]
    finally:
        app.dependency_overrides.clear()

    with Session(postgres_engine) as session:
        confirmed = session.scalars(
            select(Booking).where(Booking.id == hold_id, Booking.status == "CONFIRMED")
        ).all()
        assert len(confirmed) == 1


def test_two_requests_on_same_expired_hold_both_observe_expiry(postgres_engine: Any) -> None:
    member_id, court_id, starts_at = seed_court(postgres_engine)

    def session_override() -> Iterator[Session]:
        with Session(postgres_engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    try:
        with TestClient(app) as client:
            response = client.post(
                "/holds",
                headers={"X-Member-ID": str(member_id)},
                json={
                    "court_id": court_id,
                    "starts_at": starts_at.isoformat(),
                    "ends_at": (starts_at + timedelta(hours=1)).isoformat(),
                },
            )
            assert response.status_code == 201, response.text
            hold_id = response.json()["hold"]["id"]

        with Session(postgres_engine) as session:
            session.execute(
                update(Booking)
                .where(Booking.id == hold_id)
                .values(hold_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            session.commit()

        barrier = Barrier(2)

        def confirm_expired() -> int:
            barrier.wait(timeout=10)
            with TestClient(app) as client:
                return client.post(
                    f"/holds/{hold_id}/confirm", headers={"X-Member-ID": str(member_id)}
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: confirm_expired(), range(2)))
        assert results == [409, 409]
    finally:
        app.dependency_overrides.clear()

    with Session(postgres_engine) as session:
        hold = session.get(Booking, hold_id)
        assert hold is not None
        assert hold.status == "EXPIRED"


def test_optional_idempotency_key_replays_hold(postgres_engine: Any) -> None:
    member_id, court_id, starts_at = seed_court(postgres_engine)

    def session_override() -> Iterator[Session]:
        with Session(postgres_engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    try:
        with TestClient(app) as client:
            payload = {
                "court_id": court_id,
                "starts_at": starts_at.isoformat(),
                "ends_at": (starts_at + timedelta(hours=1)).isoformat(),
            }
            headers = {"X-Member-ID": str(member_id), "Idempotency-Key": "same-hold-request"}
            first = client.post("/holds", headers=headers, json=payload)
            replay = client.post("/holds", headers=headers, json=payload)
            assert first.status_code == replay.status_code == 201
            assert first.json()["hold"]["id"] == replay.json()["hold"]["id"]
    finally:
        app.dependency_overrides.clear()


def test_conflicting_weekly_series_leaves_no_partial_rows(postgres_engine: Any) -> None:
    member_id, court_id, first_week = seed_court(postgres_engine)

    def session_override() -> Iterator[Session]:
        with Session(postgres_engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    try:
        with TestClient(app) as client:
            existing_start = first_week + timedelta(days=7)
            existing = client.post(
                "/holds",
                headers={"X-Member-ID": str(member_id)},
                json={
                    "court_id": court_id,
                    "starts_at": existing_start.isoformat(),
                    "ends_at": (existing_start + timedelta(hours=1)).isoformat(),
                },
            )
            assert existing.status_code == 201, existing.text
            existing_id = existing.json()["hold"]["id"]
            confirmed = client.post(
                f"/holds/{existing_id}/confirm", headers={"X-Member-ID": str(member_id)}
            )
            assert confirmed.status_code == 200

            series = client.post(
                "/holds",
                headers={"X-Member-ID": str(member_id)},
                json={
                    "court_id": court_id,
                    "starts_at": first_week.isoformat(),
                    "ends_at": (first_week + timedelta(hours=1)).isoformat(),
                    "weekly_occurrences": 2,
                },
            )
            assert series.status_code == 409
    finally:
        app.dependency_overrides.clear()

    with Session(postgres_engine) as session:
        assert (
            session.scalar(
                select(func.count(BookingSeries.id)).where(BookingSeries.member_id == member_id)
            )
            == 0
        )
        partial = session.scalar(
            select(func.count(Booking.id)).where(
                Booking.member_id == member_id,
                Booking.starts_at == first_week,
                Booking.status == "HELD",
            )
        )
        assert partial == 0


def test_member_cannot_exceed_three_active_booking_units(postgres_engine: Any) -> None:
    member_id, court_id, first_start = seed_court(postgres_engine)

    def session_override() -> Iterator[Session]:
        with Session(postgres_engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    try:
        with TestClient(app) as client:
            for week in range(3):
                starts_at = first_start + timedelta(days=7 * week)
                response = client.post(
                    "/holds",
                    headers={"X-Member-ID": str(member_id)},
                    json={
                        "court_id": court_id,
                        "starts_at": starts_at.isoformat(),
                        "ends_at": (starts_at + timedelta(hours=1)).isoformat(),
                    },
                )
                assert response.status_code == 201, response.text
            fourth_start = first_start + timedelta(days=21)
            rejected = client.post(
                "/holds",
                headers={"X-Member-ID": str(member_id)},
                json={
                    "court_id": court_id,
                    "starts_at": fourth_start.isoformat(),
                    "ends_at": (fourth_start + timedelta(hours=1)).isoformat(),
                },
            )
            assert rejected.status_code == 409
    finally:
        app.dependency_overrides.clear()


def test_eight_occurrence_series_counts_as_one_booking_unit(postgres_engine: Any) -> None:
    member_id, court_id, first_start = seed_court(postgres_engine)

    def session_override() -> Iterator[Session]:
        with Session(postgres_engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    try:
        with TestClient(app) as client:
            series = client.post(
                "/holds",
                headers={"X-Member-ID": str(member_id)},
                json={
                    "court_id": court_id,
                    "starts_at": first_start.isoformat(),
                    "ends_at": (first_start + timedelta(hours=1)).isoformat(),
                    "weekly_occurrences": 8,
                },
            )
            assert series.status_code == 201, series.text
            assert len(series.json()["occurrence_ids"]) == 8

            for offset in (1, 2):
                starts_at = first_start + timedelta(days=offset)
                other = client.post(
                    "/holds",
                    headers={"X-Member-ID": str(member_id)},
                    json={
                        "court_id": court_id,
                        "starts_at": starts_at.isoformat(),
                        "ends_at": (starts_at + timedelta(hours=1)).isoformat(),
                    },
                )
                assert other.status_code == 201, other.text

            starts_at = first_start + timedelta(days=3)
            rejected = client.post(
                "/holds",
                headers={"X-Member-ID": str(member_id)},
                json={
                    "court_id": court_id,
                    "starts_at": starts_at.isoformat(),
                    "ends_at": (starts_at + timedelta(hours=1)).isoformat(),
                },
            )
            assert rejected.status_code == 409
    finally:
        app.dependency_overrides.clear()


def test_peak_price_availability_and_cancellation_flow(postgres_engine: Any) -> None:
    member_id, court_id, starts_at = seed_court(postgres_engine)

    with Session(postgres_engine) as session:
        court = session.get(Court, court_id)
        assert court is not None
        venue_id = court.venue_id

    def session_override() -> Iterator[Session]:
        with Session(postgres_engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    try:
        with TestClient(app) as client:
            rule = client.post(
                f"/venues/{venue_id}/price-rules",
                json={
                    "weekday": starts_at.weekday(),
                    "starts_at": "10:00",
                    "ends_at": "11:00",
                    "hourly_rate": "55.00",
                    "effective_from": date.today().isoformat(),
                },
            )
            assert rule.status_code == 201, rule.text

            hold = client.post(
                "/holds",
                headers={"X-Member-ID": str(member_id)},
                json={
                    "court_id": court_id,
                    "starts_at": starts_at.isoformat(),
                    "ends_at": (starts_at + timedelta(hours=1)).isoformat(),
                },
            )
            assert hold.status_code == 201, hold.text
            hold_id = hold.json()["hold"]["id"]
            assert hold.json()["hold"]["quoted_amount"] == "55.00"

            params = {
                "from": starts_at.isoformat(),
                "to": (starts_at + timedelta(hours=1)).isoformat(),
            }
            occupied = client.get(f"/courts/{court_id}/availability", params=params)
            assert occupied.status_code == 200
            assert occupied.json()["slots"][0]["available"] is False

            confirmed = client.post(
                f"/holds/{hold_id}/confirm", headers={"X-Member-ID": str(member_id)}
            )
            assert confirmed.status_code == 200
            cancelled = client.post(
                f"/bookings/{hold_id}/cancel", headers={"X-Member-ID": str(member_id)}
            )
            assert cancelled.status_code == 200
            assert cancelled.json()["refund_amount"] == "55.00"

            available_again = client.get(f"/courts/{court_id}/availability", params=params)
            assert available_again.status_code == 200
            assert available_again.json()["slots"][0]["available"] is True
    finally:
        app.dependency_overrides.clear()
