# Limitations

- X-Member-ID is not authentication. The member, venue, court, opening-hour, and price-rule setup routes are unauthenticated development/admin routes.
- Refund amounts are recorded as a booking decision only; no payment provider is integrated and no money is moved.
- Holds expire when a member/court is checked or availability is requested. There is no scheduled cleanup worker. A stale hold that overlaps a new hold is expired before insertion.
- Bookings are whole hours, must start on an hour, and cannot cross venue-local midnight. Opening hours are weekly and do not yet model holidays, maintenance closures, or split shifts.
- Weekly series are limited to eight occurrences and are created all-or-nothing. There is no independent series edit or cancel endpoint; members cancel individual confirmed occurrences.
- Availability is advisory. A competing hold may take a slot after an availability response; the database exclusion constraint decides the winner when a hold is created.
- Utilization uses configured weekly opening hours as its denominator. It does not subtract holidays, maintenance, or court-specific closures.
- The service has no production deployment, authentication, rate limiting, audit retention policy, backups, or monitoring configuration.
