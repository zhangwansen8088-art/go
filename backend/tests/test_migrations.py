"""Task 1: skeleton + migrations.

These tests exercise real PostgreSQL (the migrations use BIGSERIAL,
TIMESTAMPTZ and partial indexes). The database comes from
``TEST_DATABASE_URL`` when set, otherwise from a throwaway
``postgres:16-alpine`` testcontainer. If neither is available the tests
skip loudly instead of silently falling back to SQLite.
"""

from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError


def inspect_tables() -> set[str]:
    from app.db import engine

    return set(inspect(engine).get_table_names())


def test_migrations_create_core_tables(alembic_runner):
    alembic_runner.upgrade("head")
    tables = inspect_tables()
    assert {"users", "data_sources", "events"} <= tables


def test_events_unique_on_source_and_external_id(alembic_runner, session):
    alembic_runner.upgrade("head")

    user_id = session.execute(
        text("INSERT INTO users (email) VALUES (:email) RETURNING id"),
        {"email": "unique@example.com"},
    ).scalar_one()
    source_id = session.execute(
        text(
            "INSERT INTO data_sources (user_id, kind, label) "
            "VALUES (:user_id, 'generic_text', 'test') RETURNING id"
        ),
        {"user_id": user_id},
    ).scalar_one()

    insert_event = text(
        "INSERT INTO events "
        "(user_id, source_id, external_id, happened_at, sender, content) "
        "VALUES (:user_id, :source_id, :external_id, now(), 'me', 'hello')"
    )
    params = {
        "user_id": user_id,
        "source_id": source_id,
        "external_id": "msg-1",
    }
    session.execute(insert_event, params)

    try:
        session.execute(insert_event, params)
    except IntegrityError:
        session.rollback()
    else:
        raise AssertionError(
            "duplicate (source_id, external_id) should violate the unique constraint"
        )


def test_events_soft_delete_index_exists(alembic_runner):
    """Ruling for Task 1: partial index for `deleted_at IS NULL` filters.

    Asserting the name alone would pass for an index with the wrong columns
    or without the partial predicate — the two facts that make the ruling
    worthwhile are checked explicitly against pg_indexes.
    """
    alembic_runner.upgrade("head")
    from app.db import engine

    with engine.connect() as conn:
        indexdef = conn.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema() "
                "AND tablename = 'events' "
                "AND indexname = 'idx_events_user_status'"
            )
        ).scalar_one()

    assert "USING btree (user_id, status)" in indexdef
    assert "WHERE (deleted_at IS NULL)" in indexdef


def test_health_and_ready_endpoints(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    client = TestClient(create_app())
    assert client.get("/health").json() == {"status": "ok"}
    ready = client.get("/ready")
    assert ready.status_code == 200


def test_every_migration_rolls_back_to_base_and_forward_again(alembic_runner, database_url):
    """A backup restore is not the only rollback path: alembic must work too.

    Downgrading to base and upgrading again exercises each downgrade() in
    reverse order; a broken one would only surface during a real rollback.
    """
    from sqlalchemy import create_engine, inspect

    alembic_runner.downgrade("base")

    engine = create_engine(database_url)
    try:
        assert "events" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()

    alembic_runner.upgrade("head")

    engine = create_engine(database_url)
    try:
        assert "events" in inspect(engine).get_table_names()
        assert "users" in inspect(engine).get_table_names()
    finally:
        engine.dispose()
