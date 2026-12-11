from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.main import refund_amount


def test_cancellation_exactly_24_hours_before_start_gets_full_refund() -> None:
    cancelled_at = datetime(2026, 12, 1, 10, tzinfo=UTC)
    starts_at = cancelled_at + timedelta(hours=24)
    assert refund_amount(Decimal("42.50"), starts_at, cancelled_at) == Decimal("42.50")


def test_cancellation_inside_24_hours_gets_no_refund() -> None:
    cancelled_at = datetime(2026, 12, 1, 10, tzinfo=UTC)
    starts_at = cancelled_at + timedelta(hours=23, minutes=59)
    assert refund_amount(Decimal("42.50"), starts_at, cancelled_at) == Decimal("0.00")
