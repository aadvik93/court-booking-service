"""Initial court booking schema and database overlap invariant."""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.create_table(
        "venues",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False, unique=True),
        sa.Column("timezone_name", sa.String(64), nullable=False),
        sa.Column("off_peak_hourly_rate", sa.Numeric(10, 2), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.true(), nullable=False),
    )
    op.create_table(
        "members",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.true(), nullable=False),
    )
    op.create_table(
        "venue_hours",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "venue_id", sa.Integer(), sa.ForeignKey("venues.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("weekday", sa.Integer(), nullable=False),
        sa.Column("opens_at", sa.Time(), nullable=False),
        sa.Column("closes_at", sa.Time(), nullable=False),
        sa.Column("closed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_venue_hours_weekday"),
        sa.CheckConstraint("closes_at > opens_at", name="ck_venue_hours_order"),
        sa.UniqueConstraint("venue_id", "weekday", name="uq_venue_hours_venue_weekday"),
    )
    op.create_index("ix_venue_hours_venue_id", "venue_hours", ["venue_id"])
    op.create_table(
        "courts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "venue_id",
            sa.Integer(),
            sa.ForeignKey("venues.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.UniqueConstraint("venue_id", "name", name="uq_courts_venue_name"),
    )
    op.create_index("ix_courts_venue_id", "courts", ["venue_id"])
    op.create_table(
        "price_rules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "venue_id", sa.Integer(), sa.ForeignKey("venues.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("weekday", sa.Integer(), nullable=False),
        sa.Column("starts_at", sa.Time(), nullable=False),
        sa.Column("ends_at", sa.Time(), nullable=False),
        sa.Column("hourly_rate", sa.Numeric(10, 2), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_until", sa.Date(), nullable=True),
        sa.CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_price_rules_weekday"),
        sa.CheckConstraint("ends_at > starts_at", name="ck_price_rules_order"),
        sa.CheckConstraint("hourly_rate >= 0", name="ck_price_rules_rate_nonnegative"),
    )
    op.create_index("ix_price_rules_venue_id", "price_rules", ["venue_id"])
    op.create_index("ix_price_rules_venue_weekday", "price_rules", ["venue_id", "weekday"])
    op.create_table(
        "booking_series",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "member_id",
            sa.Integer(),
            sa.ForeignKey("members.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "court_id",
            sa.Integer(),
            sa.ForeignKey("courts.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("first_date", sa.Date(), nullable=False),
        sa.Column("local_start_time", sa.Time(), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), nullable=False),
        sa.Column("occurrence_count", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "occurrence_count BETWEEN 1 AND 8", name="ck_booking_series_max_8_occurrences"
        ),
        sa.CheckConstraint("duration_minutes > 0", name="ck_booking_series_duration_positive"),
    )
    op.create_index("ix_booking_series_member_id", "booking_series", ["member_id"])
    op.create_index("ix_booking_series_court_id", "booking_series", ["court_id"])
    op.create_index("ix_booking_series_member_active", "booking_series", ["member_id", "active"])
    op.create_table(
        "bookings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "member_id",
            sa.Integer(),
            sa.ForeignKey("members.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "court_id",
            sa.Integer(),
            sa.ForeignKey("courts.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "series_id",
            sa.Integer(),
            sa.ForeignKey("booking_series.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), server_default="HELD", nullable=False),
        sa.Column("hold_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("quoted_amount", sa.Numeric(10, 2), server_default="0", nullable=False),
        sa.Column("refund_amount", sa.Numeric(10, 2), server_default="0", nullable=False),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("ends_at > starts_at", name="ck_bookings_time_order"),
        sa.CheckConstraint(
            "status IN ('HELD', 'CONFIRMED', 'EXPIRED', 'CANCELLED')", name="ck_bookings_status"
        ),
        sa.CheckConstraint(
            "status != 'HELD' OR hold_expires_at IS NOT NULL", name="ck_bookings_held_expiry"
        ),
        sa.CheckConstraint("quoted_amount >= 0", name="ck_bookings_quote_nonnegative"),
        sa.CheckConstraint("refund_amount >= 0", name="ck_bookings_refund_nonnegative"),
        postgresql.ExcludeConstraint(
            ("court_id", "="),
            (sa.func.tstzrange(sa.column("starts_at"), sa.column("ends_at"), "[)"), "&&"),
            where=sa.text("status IN ('HELD', 'CONFIRMED')"),
            using="gist",
            name="ex_bookings_court_time_active",
        ),
    )
    op.create_index("ix_bookings_member_id", "bookings", ["member_id"])
    op.create_index("ix_bookings_court_id", "bookings", ["court_id"])
    op.create_index("ix_bookings_series_id", "bookings", ["series_id"])
    op.create_index("ix_bookings_court_start", "bookings", ["court_id", "starts_at"])
    op.create_index(
        "ix_bookings_member_status_start", "bookings", ["member_id", "status", "starts_at"]
    )
    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "member_id",
            sa.Integer(),
            sa.ForeignKey("members.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("operation", sa.String(80), nullable=False),
        sa.Column("key", sa.String(200), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response_body", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("length(key) BETWEEN 1 AND 200", name="ck_idempotency_key_length"),
        sa.UniqueConstraint(
            "member_id", "operation", "key", name="uq_idempotency_member_operation_key"
        ),
    )


def downgrade() -> None:
    op.drop_table("idempotency_records")
    op.drop_table("bookings")
    op.drop_table("booking_series")
    op.drop_table("price_rules")
    op.drop_table("courts")
    op.drop_table("venue_hours")
    op.drop_table("members")
    op.drop_table("venues")
    op.execute("DROP EXTENSION IF EXISTS btree_gist")
