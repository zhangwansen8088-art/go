"""Test fixtures.

PostgreSQL is required by design (BIGSERIAL, TIMESTAMPTZ, partial indexes).
Resolution order:

1. ``TEST_DATABASE_URL`` env var — use that database;
2. otherwise start a throwaway ``postgres:16-alpine`` testcontainer;
3. if Docker is unreachable, skip with an explicit message. We never
   substitute SQLite.
"""

import os

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class AlembicRunner:
    def __init__(self, database_url: str) -> None:
        self._cfg = Config(os.path.join(BACKEND_DIR, "alembic.ini"))
        self._cfg.set_main_option("script_location", os.path.join(BACKEND_DIR, "alembic"))
        self._database_url = database_url

    def downgrade(self, revision: str) -> None:
        command.downgrade(self._cfg, revision)

    def upgrade(self, revision: str) -> None:
        command.upgrade(self._cfg, revision)


@pytest.fixture(scope="session")
def database_url():
    explicit = os.environ.get("TEST_DATABASE_URL")
    if explicit:
        os.environ["DATABASE_URL"] = explicit
        yield explicit
        return

    # testcontainers' Ryuk sidecar container cannot start against this
    # environment's Colima/Docker 29 setup (HTTP 500 on start), which would
    # make every test skip. We stop the container ourselves in `finally`
    # below, so the reaper is not needed.
    os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")

    docker_error = None
    try:
        from testcontainers.community.postgres import PostgresContainer
    except ImportError as exc:  # pragma: no cover - dev dependency missing
        pytest.skip(f"testcontainers not installed and TEST_DATABASE_URL unset: {exc}")

    container = None
    try:
        container = PostgresContainer("postgres:16-alpine", driver="psycopg")
        container.start()
        url = container.get_connection_url()
    except Exception as exc:  # pragma: no cover - depends on host environment
        docker_error = exc
        if container is not None:
            try:
                container.stop()
            except Exception:
                pass

    if docker_error is not None:
        pytest.skip(
            "PostgreSQL is required but neither TEST_DATABASE_URL nor Docker is "
            f"available: {docker_error!r}. Start Docker (e.g. `colima start`) or set "
            "TEST_DATABASE_URL; SQLite is intentionally not supported."
        )

    os.environ["DATABASE_URL"] = url
    try:
        yield url
    finally:
        container.stop()


@pytest.fixture(scope="session")
def _schema_reset_engine(database_url):
    engine = create_engine(database_url, pool_pre_ping=True)
    yield engine
    engine.dispose()


@pytest.fixture
def alembic_runner(database_url, _schema_reset_engine):
    """Fresh schema per test, then hand Alembic control of it."""
    with _schema_reset_engine.connect() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
        conn.commit()
    return AlembicRunner(database_url)


@pytest.fixture
def session(database_url, _schema_reset_engine):
    # Import lazily: app.db builds the engine from DATABASE_URL at import time,
    # and the fixture above sets that env var first.
    from app.db import SessionLocal

    assert os.environ["DATABASE_URL"] == database_url
    db_session = SessionLocal()
    try:
        yield db_session
    finally:
        db_session.rollback()
        db_session.close()
