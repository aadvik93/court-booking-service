from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models import Booking, Court, Member, Venue


def test_database_rejects_concurrent_overlapping_bookings(postgres_engine: Any) -> None:
    suffix = uuid4().hex[:10]
    with Session(postgres_engine) as session:
        venue = Venue(
            name=f"Concurrency venue {suffix}", timezone_name="UTC", off_peak_hourly_rate=20
        )
        member = Member(name=f"Concurrency member {suffix}")
        session.add_all([venue, member])
        session.flush()
        court = Court(venue_id=venue.id, name=f"Court {suffix}")
        session.add(court)
        session.commit()
        court_id = court.id
        member_id = member.id

    starts_at = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(days=2)
    ends_at = starts_at + timedelta(hours=1)
    barrier = Barrier(2)

    def attempt_insert() -> str:
        try:
            with Session(postgres_engine) as session:
                barrier.wait(timeout=10)
                session.add(
                    Booking(
                        member_id=member_id,
                        court_id=court_id,
                        starts_at=starts_at,
                        ends_at=ends_at,
                        status="CONFIRMED",
                        quoted_amount=20,
                    )
                )
                session.commit()
            return "inserted"
        except IntegrityError as exc:
            diagnostic = getattr(exc.orig, "diag", None)
            assert diagnostic is not None
            assert diagnostic.constraint_name == "ex_bookings_court_time_active"
            return "conflict"
        except OperationalError as exc:
            assert getattr(exc.orig, "sqlstate", None) == "40P01"
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt_insert(), range(2)))

    assert sorted(results) == ["conflict", "inserted"]
    with Session(postgres_engine) as session:
        active = session.scalars(
            select(Booking).where(Booking.court_id == court_id, Booking.status == "CONFIRMED")
        ).all()
        assert len(active) == 1

        adjacent = Booking(
            member_id=member_id,
            court_id=court_id,
            starts_at=ends_at,
            ends_at=ends_at + timedelta(hours=1),
            status="CONFIRMED",
            quoted_amount=20,
        )
        session.add(adjacent)
        session.commit()

        reservations = session.scalars(
            select(Booking).where(Booking.court_id == court_id, Booking.status == "CONFIRMED")
        ).all()
        assert len(reservations) == 2
