# Court Booking Service

A FastAPI and PostgreSQL backend for court availability, short-lived holds, confirmations, cancellations, recurring bookings, venue pricing, and weekly utilization.

## Run it

Docker Compose starts PostgreSQL and the API. The API applies Alembic migrations before serving:

    docker compose up --build

Open the API documentation at http://localhost:8000/docs.

To run the PostgreSQL integration suite:

    docker compose up --build --abort-on-container-exit --exit-code-from test test

The integration tests use real PostgreSQL 15 and the btree_gist extension. SQLite is not used for concurrency tests.

## First setup

Create a member, venue, opening hours, and court through the API. Use the member ID returned by POST /members as the X-Member-ID header on member routes.

1. POST /members — {"name": "Alex"}
2. POST /venues — {"name": "Northside", "timezone_name": "Asia/Kolkata", "off_peak_hourly_rate": "20.00"}
3. POST /venues/{venue_id}/hours — repeat for weekdays, with weekday 0 (Monday) through 6 (Sunday), opens_at, closes_at, and optional closed.
4. POST /courts — {"venue_id": 1, "name": "Court 1"}
5. Optional peak pricing: POST /venues/{venue_id}/price-rules.

## Member routes

- GET /courts/{id}/availability?from=<ISO timestamp>&to=<ISO timestamp> returns hourly bookable slots in the venue's timezone.
- POST /holds takes court_id, offset-aware starts_at, ends_at, and optional weekly_occurrences (1–8). The hold expires after five minutes. An optional Idempotency-Key header is supported.
- POST /holds/{id}/confirm confirms the held row in place. The optional Idempotency-Key may be omitted; retrying confirmation for the same member returns the same booking.
- POST /bookings/{id}/cancel cancels a confirmed occurrence and returns the refund amount due under the 24-hour rule.
- GET /courts/{id}/utilization?week_of=YYYY-MM-DD reports confirmed court-hours against scheduled open hours for that venue-local week.

Bookings currently use whole-hour intervals and cannot cross venue-local midnight. Weekly series are expanded atomically into at most eight weekly occurrences; a conflict rejects the whole series. A series counts as one of a member's maximum three active future booking units.

## Concurrency and transactions

The database has a partial GiST exclusion constraint on (court_id, [starts_at, ends_at)) for HELD and CONFIRMED rows. The [) range means adjacent bookings are allowed. The constraint is the final authority under concurrent requests; a pre-insert availability check alone cannot prevent two requests from racing.

Each route transaction commits all related rows together or rolls them back together. A hold is the booking row, and confirmation changes its status rather than inserting another booking. The member row is locked when enforcing the three-unit cap. Confirming a hold locks the hold row, so concurrent requests serialize; once the first transaction expires or confirms it, the next request sees that committed state.

## Configuration

See .env.example. Defaults are suitable only for local development. X-Member-ID is an identity shim, not authentication.
