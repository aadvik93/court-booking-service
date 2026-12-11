# Court Booking Service — Design Proposal

**Status:** Approved for implementation by Vasu on 2026-12-11. Section 2 assumptions are approved decisions; section 3 contains follow-up questions, not blockers. Implementation is in the standalone `court-booking-service` project.

## 1. Goal and scope

Build a FastAPI service backed by PostgreSQL 15 that lets members find court availability, reserve a time briefly, confirm or cancel a booking, create weekly recurring bookings, and lets staff review weekly court utilization.

The design prioritizes three guarantees:

1. Two active reservations for the same court cannot overlap, including under concurrent requests.
2. Retrying a confirmation after a timeout returns the original result and cannot create another booking.
3. Each operation either commits all of its database changes or none of them.

The fixed routes are `POST /holds`, `POST /holds/{id}/confirm`, `POST /bookings/{id}/cancel`, and `GET /courts/{id}/availability`. The exact request/response bodies, authentication, payment provider, and several scheduling rules still need confirmation.

## 2. Proposed assumptions to review

Vasu approved these working assumptions for this implementation.

| Topic | Proposed assumption |
|---|---|
| Time handling | Accept offset-aware timestamps, store them as PostgreSQL `timestamptz` in UTC, and display them in the venue’s configured time zone. Reject naive timestamps. |
| Slot intervals | Represent reservations as half-open intervals `[start, end)`: a booking ending at 11:00 does not conflict with one starting at 11:00. Until clarified, bookings use whole-hour durations and begin on the hour. |
| Hold lifetime | A hold lasts five minutes from creation. Its expiry time is stored in the database; application-server clocks do not decide whether a hold is valid. |
| Availability | Both unexpired holds and confirmed bookings make a slot unavailable. Expired holds are marked expired before availability is calculated. |
| Recurrence | A weekly series is limited to at most 8 occurrences, expanded into individual bookings in one transaction. If any occurrence conflicts, reject the whole series. An active series counts as one of a member’s three future booking units. |
| Booking limit | A member may have at most three active future booking units, counting a one-time booking or a recurring series as one unit. Holds count while active. |
| Pricing | Each venue has local-time peak/off-peak rates. Price each hour in a booking using the venue’s schedule and save the quoted total when the hold is created. Confirmation uses that saved quote. |
| Cancellation refund | A confirmed booking cancelled at least 24 hours before its start is marked for a full refund; a later cancellation has a zero refund. No payment provider or money movement is assumed in this service until one is selected. |
| Identity | Requests identify a member through an `X-Member-ID` development header. This is an assessment identity shim, not production authentication. |
| Utilization | Weekly utilization is confirmed booked court-hours divided by the court’s configured bookable hours for that venue-local week. Holds and cancelled bookings do not count as used time. |

## 3. Questions for the client/mentor

These remain useful client questions. They do not block implementation; follow the approved defaults in section 2 unless Vasu changes them.

1. **Reservation granularity:** Are bookings always whole hours, or can members book 30-minute/other durations? Must starts align to a fixed interval?
2. **Venue schedules:** What are each venue’s time zone, opening hours, holidays, court availability windows, and rules for daylight-saving transitions?
3. **Hold policy:** Is five minutes acceptable? Should expired holds be visible to their original member, and may a member create another hold while one of theirs is active?
4. **Three-booking cap:** Does the cap count a recurring series once or each future occurrence? Do unconfirmed holds count? Does the cap apply per member across all venues?
5. **Recurring bookings:** Must a series have an end date? How far ahead should occurrences be generated? If one week conflicts, should the whole request fail or should only that occurrence be skipped? What happens when a venue changes its schedule?
6. **Pricing:** Are peak periods defined by venue-local weekday/time ranges? If a booking crosses a rate boundary, should it be split by hour or priced by its start time? Can rates change after a hold is created?
7. **Payments/refunds:** Which payment provider is used, when is payment captured, and must a cancellation call the provider immediately? What should happen if the booking cancellation commits but the refund provider is unavailable?
8. **Cancellation:** Can members cancel after a booking has started? Are staff allowed to cancel, and do they use the same refund policy?
9. **Identity and authorization:** How do members and staff authenticate? Which staff roles can see utilization or manage venues, prices, and courts?
10. **Availability API:** What response shape, maximum date range, pagination, and minimum booking lead time do clients expect?
11. **Utilization:** Should the denominator include opening hours when a court is closed, under maintenance, or otherwise not bookable? Which week start day should reports use?
12. **Operations:** Is Postgres the only runtime dependency? What retention, audit, backup, and deployment requirements apply?

## 4. Data model proposal

Use SQLAlchemy 2 models and Alembic migrations. The database is the authority for reservation state and concurrency.

- **`venues`** — name, IANA time-zone name, enabled state.
- **`courts`** — venue, name, enabled state, bookable schedule/maintenance references.
- **`members`** — stable member ID and active state. A member row is also the lock point for enforcing the booking cap.
- **`price_rules`** — venue-local day/time ranges and peak/off-peak hourly rates, with effective dates.
- **`booking_series`** — member, court, weekly local recurrence rule, end date, status, and timestamps.
- **`bookings`** — stable ID, member, court, optional series, UTC start/end, status, hold expiry, quoted price, cancellation time, refund decision, and timestamps. A hold is a booking in `HELD` state; confirming it changes that same row to `CONFIRMED` rather than inserting a second booking.
- **`idempotency_records`** — optional records containing member, operation, idempotency key, request hash, saved response, and creation time. When callers supply a key, a unique constraint on `(member_id, operation, key)` ensures retries return the first result and rejects reuse with different request content. The fixed routes work without this header.

Booking states are `HELD`, `CONFIRMED`, `EXPIRED`, and `CANCELLED`. Only `HELD` rows whose expiry is still in the future and `CONFIRMED` rows are active reservations. State changes are conditional so an expired/cancelled booking cannot be confirmed accidentally.

## 5. Concurrency and transaction rules

### No overlapping court reservations

Store the reservation window as a half-open PostgreSQL `tstzrange(start_at, end_at, '[)')`. Add a GiST exclusion constraint combining `court_id WITH =` and `time_range WITH &&`, applying it to rows in active `HELD` or `CONFIRMED` states. Enable PostgreSQL’s `btree_gist` extension for equality on the court ID. The database then rejects overlapping active ranges even if requests race or application code misses a check. PostgreSQL documents this range/exclusion-constraint pattern directly. [PostgreSQL range constraints](https://www.postgresql.org/docs/15/rangetypes.html)

An index predicate cannot treat a row as expired merely because wall-clock time passed; expiry must change its state. A background sweeper marks stale holds `EXPIRED`. The hold and availability transactions also expire stale holds that overlap the requested court/time before checking or inserting. Confirmation succeeds only if the row is still `HELD` and `expires_at > transaction_timestamp()` at the conditional update.

Availability is advisory: another member may reserve the slot immediately after the response. `POST /holds` is the operation that makes the reservation authoritative, and the exclusion constraint decides the final race.

### Member booking cap

Within a hold or recurring-booking transaction, lock the member row with `SELECT ... FOR UPDATE`, expire that member’s stale holds, and count active one-time bookings and active series according to the approved cap definition. Reject the new booking if it would exceed three. The member-row lock serializes two concurrent requests for the same member; the court exclusion constraint independently protects court inventory.

### Atomicity and retry safety

Each request uses one SQLAlchemy transaction. SQLAlchemy’s transaction context commits on success and rolls back if an exception escapes. [SQLAlchemy transaction management](https://docs.sqlalchemy.org/en/20/orm/session_transaction.html)

- `POST /holds`: in one transaction, validate inputs, lock/check the member cap, expire conflicting stale holds, price the requested time, and insert a `HELD` booking. If an optional idempotency key is supplied, save its response in the same transaction. A conflict or validation failure leaves no hold or idempotency partial state.
- `POST /holds/{id}/confirm`: in one transaction, lock the booking, verify ownership/state/expiry, and conditionally update that same row to `CONFIRMED`. If a key is supplied, save the response with it. A retry without a key finds the same row already `CONFIRMED` for the same member and returns that booking; it never inserts a second booking. A retry with a key also returns the saved response.
- `POST /bookings/{id}/cancel`: in one transaction, lock the booking, verify it is cancellable, set `CANCELLED`, and save the refund decision. If payment integration is later required, write an outbox event in the same transaction and have a worker deliver it idempotently; do not call a payment provider inside the database transaction.
- Weekly series creation: validate and insert the series plus all requested occurrences in a single transaction. Any exclusion-constraint conflict rolls the complete operation back.

When a key is supplied, the same idempotency key and request hash return the saved response. Reusing a key for different request content returns `409 Conflict`. Without a key, confirmation remains retry-safe because it updates one hold row and treats a repeated confirmation by the same member as success. A concurrent insert that loses either the idempotency unique constraint or the court exclusion constraint returns a defined conflict response after rollback.

For two requests racing to confirm the same expired hold, SELECT FOR UPDATE serializes state changes to that hold row. The first transaction changes it from HELD; the second then observes the committed state. A repeated confirm by the same member returns the existing booking; an expired hold cannot be confirmed. If two requests instead create new holds for the newly freed interval, the exclusion constraint permits at most one active overlapping reservation to commit. PostgreSQL can report the losing exclusion check as either an exclusion violation or a deadlock (40P01) under simultaneous inserts; both are surfaced as a conflict response, and neither permits overlapping bookings.

## 6. API outline

The fixed route names stay unchanged. The request/response details below are proposals pending review.

- `GET /courts/{id}/availability?from=...&to=...` — return bookable intervals and indicate confirmed/held occupancy without promising a slot is still free at a later time.
- `POST /holds` — accept court, start/end, and optionally an `Idempotency-Key`; return hold ID, expiry, and quoted total.
- `POST /holds/{id}/confirm` — require the hold owner; an `Idempotency-Key` is optional. A same-member retry returns the same booking ID.
- `POST /bookings/{id}/cancel` — cancel a confirmed booking and return cancellation state plus refund decision/amount.
- Additional proposed routes: recurring-series creation/cancellation and staff weekly utilization. Exact paths and access control are open questions.

Errors should be stable and documented: `400` for invalid ranges, `404` for unknown or inaccessible IDs, `409` for an occupied slot/booking cap/state conflict/idempotency mismatch, and `422` for validly shaped requests that violate scheduling policy.

## 7. Tests that will prove the guarantees

Use pytest against a real PostgreSQL 15 service in Docker Compose; SQLite is not an acceptable substitute for GiST exclusion, row locking, or PostgreSQL transaction behavior.

1. **Concurrent court contention:** synchronize many independent sessions attempting overlapping holds for the same court. Assert exactly one active hold succeeds and the database contains no overlapping active intervals. Also assert adjacent `[start, end)` windows can both succeed.
2. **Expired hold recovery and race:** create a hold, move its expiry into the past, and concurrently request the same interval. Assert the stale hold becomes `EXPIRED`, only one new hold succeeds, and an expired hold cannot be confirmed. Race two confirm requests and assert same-member replies refer to one booking row.
3. **Idempotent confirmation:** confirm once, then retry without a key, including concurrent retries. Assert every successful response has the same booking ID and exactly one confirmed row exists. Repeat with an optional key and verify changed content conflicts.
4. **Atomic rollback:** inject a failure midway through recurring-series insertion and assert neither series nor occurrences remain. Test other multi-write operations similarly.
5. **Member cap:** issue concurrent hold/series requests for one member and assert no more than the approved three booking units become active.
6. **Cancellation/refund boundary:** test exactly 24 hours before start, just under 24 hours, repeated cancellation, and any approved post-start rule.
7. **Pricing and utilization:** cover peak/off-peak boundaries, bookings crossing rate periods, venue-local week boundaries, cancellations, holds, and daylight-saving transitions after rules are approved.

The CI workflow will run migrations, PostgreSQL-backed pytest, Ruff, and mypy. The Compose acceptance path will start the API and database together and run the same critical tests against PostgreSQL 15.

## 8. Alternatives considered

- **Application-only “check then insert”: rejected.** Two requests can both observe a free slot before either inserts. The database exclusion constraint is the final authority.
- **One unique key per hour: rejected.** It complicates variable-length bookings, partial-hour rules, and cross-hour ranges. A range overlap constraint models the rule directly.
- **Separate hold and booking tables: not chosen initially.** Moving from a hold row to a booking row adds a second write and a race/partial-failure boundary. A single booking row with a state transition keeps confirmation atomic.
- **Redis lock around booking: rejected as the correctness mechanism.** It adds another service and lock-expiry/failure cases while PostgreSQL remains the source of truth. A distributed lock would still need database constraints.
- **Use `SERIALIZABLE` for every request: not chosen initially.** It adds transaction retries and does not express the no-overlap rule as clearly as a database constraint. Use a constraint and targeted row locks; revisit isolation only if measured behavior requires it.
- **Make expiry depend on `now()` in the exclusion predicate: rejected.** Time passing does not update an index entry, so stale holds could continue to conflict. Explicit state transitions and cleanup are required.

## 9. Implementation sequence

1. Implement schema/migrations and database invariants first, then the fixed API routes and recurring/utilization routes.
2. Prove concurrency and retry guarantees with PostgreSQL-backed tests.
3. Add README, `LIMITATIONS.md`, Docker Compose, Ruff/mypy, and CI.
4. Prepare a live walkthrough and change scenario with the mentor.
