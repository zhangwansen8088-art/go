"""The search path needs trigram indexes to stay fast as events pile up."""

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


def test_events_have_trigram_indexes_for_search(database_url):
    from sqlalchemy import text

    from app.db import SessionLocal

    with SessionLocal() as session:
        rows = dict(
            session.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE tablename = 'events'"
                )
            ).all()
        )

    for name, column in (
        ("idx_events_content_trgm", "content"),
        ("idx_events_sender_trgm", "sender"),
    ):
        assert name in rows, f"missing {name}"
        definition = rows[name]
        assert "gin" in definition
        assert "gin_trgm_ops" in definition
        assert column in definition
