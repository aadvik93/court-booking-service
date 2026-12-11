import os
from collections.abc import Generator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from alembic import command
from alembic.config import Config

DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://court_booking:court_booking@localhost:5433/court_booking",
)
os.environ["DATABASE_URL"] = DATABASE_URL


@pytest.fixture(scope="session")
def postgres_engine() -> Generator[Engine, None, None]:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", DATABASE_URL)
    command.upgrade(config, "head")
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    with engine.connect() as connection:
        constraint = connection.execute(
            text(
                "SELECT conname FROM pg_constraint WHERE conname = 'ex_bookings_court_time_active'"
            )
        ).scalar_one_or_none()
        assert constraint == "ex_bookings_court_time_active"
    yield engine
    engine.dispose()
