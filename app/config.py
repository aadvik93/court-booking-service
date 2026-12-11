import os

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg://court_booking:court_booking@localhost:5433/court_booking",
)
HOLD_TTL_SECONDS = int(os.getenv("HOLD_TTL_SECONDS", "300"))
MAX_SERIES_OCCURRENCES = int(os.getenv("MAX_SERIES_OCCURRENCES", "8"))
MAX_ACTIVE_BOOKING_UNITS = int(os.getenv("MAX_ACTIVE_BOOKING_UNITS", "3"))
DEV_MEMBER_ID = int(os.getenv("DEV_MEMBER_ID", "1"))
