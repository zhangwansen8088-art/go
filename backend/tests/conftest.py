"""Test fixtures.

PostgreSQL is required by design (BIGSERIAL, TIMESTAMPTZ, partial indexes).
Resolution order:

1. ``TEST_DATABASE_URL`` env var — use that database;
2. otherwise start a throwaway ``postgres:16-alpine`` testcontainer;
3. if neither is available: skip on a local machine, but FAIL when ``CI``
   is set — a green CI run must never mean "zero schema assertions ran".
   We never substitute SQLite.

Local Docker note: this project never mutates the process environment for
testcontainers. If your daemon cannot start testcontainers' Ryuk reaper
(observed with Colima + Docker 29), opt in yourself::

    TESTCONTAINERS_RYUK_DISABLED=true uv run pytest tests/ -q

The fixture stops its container in ``finally`` either way.
"""

import os

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _require_or_skip(reason: str) -> None:
    """Fail under CI (no accidental green runs); skip on local machines."""
    if os.environ.get("CI"):
        pytest.fail(
            "CI is set but PostgreSQL is unavailable: "
            f"{reason}. Provide TEST_DATABASE_URL (recommended for CI) or a "
            "working Docker daemon — schema tests must not be skipped in CI."
        )
    pytest.skip(
        f"PostgreSQL is required but neither TEST_DATABASE_URL nor Docker is "
        f"available: {reason}. Set TEST_DATABASE_URL or start Docker; SQLite is "
        "intentionally not supported."
    )


class AlembicRunner:
    def __init__(self, database_url: str) -> None:
        self._cfg = Config(os.path.join(BACKEND_DIR, "alembic.ini"))
        self._cfg.set_main_option("script_location", os.path.join(BACKEND_DIR, "alembic"))
        # Not the source of truth (env.py re-reads app.config.settings), but
        # keeps this Config object usable on its own.
        self._cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))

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

    try:
        from testcontainers.community.postgres import PostgresContainer
    except ImportError as exc:  # pragma: no cover - dev dependency missing
        _require_or_skip(f"testcontainers is not installed ({exc})")

    container = None
    try:
        container = PostgresContainer("postgres:16-alpine", driver="psycopg")
        container.start()
        url = container.get_connection_url()
    except Exception as exc:  # pragma: no cover - depends on host environment
        if container is not None:
            try:
                container.stop()
            except Exception:
                pass
        _require_or_skip(f"could not start a postgres testcontainer ({exc!r})")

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


@pytest.fixture(autouse=True)
def _signed_in_as_the_claimed_user():
    """Every test request counts as coming from the account it names.

    Login itself is covered in ``tests/test_auth.py``. The other hundreds of
    tests are about events, replies, distillation and so on; threading a
    session cookie through each of them would bury the behaviour they exist to
    pin. The middleware still runs — only the cookie lookup is replaced.

    Uses its own MonkeyPatch instance on purpose: a test that calls
    ``monkeypatch.undo()`` halfway through (several do, to prove a rollback
    does not poison later requests) must not accidentally switch the login
    bypass off with it.
    """
    from app import auth

    patch = pytest.MonkeyPatch()
    patch.setattr(auth, "ensure_self", lambda user_id, request: None)
    patch.setattr(
        auth,
        "session_user_id",
        lambda request: int(request.query_params.get("user_id", "1")),
    )
    yield
    patch.undo()
