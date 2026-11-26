"""Do the replies this system drafts actually get used?

Everything else measures whether the pipeline *ran*: a task succeeded, a
candidate exists, a message was stored. None of that says the output was worth
having. The one honest signal available without asking the user to rate
anything is the disposition they already give every draft — accept it, edit it,
reject it, or ask for another.

The metrics, and why each is worth a number:

* **acceptance rate** — drafts used as-is. The headline: is the voice right?
* **edit rate** — drafts used after a change. High but not fatal; it means the
  shape is right and the words are not, which is a prompt problem, not a model
  problem.
* **rejection rate** — drafts discarded. The alarming one.
* **silence rate** — candidates with no disposition at all. It has to be
  reported separately, because a system that produces drafts nobody ever looks
  at would otherwise have a perfect acceptance rate among the few they did.

``regenerated`` is deliberately outside the denominator: asking for another
draft is not a verdict on the one shown, it is a request for more.

Small samples are labelled, not hidden. "100% acceptance" over two drafts is
worse than useless if it is presented like a real rate.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import auth as _auth

_REAL_SESSION_USER_ID = _auth.session_user_id


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


def _seed(actions: list[str], *, silent: int = 0) -> int:
    """One user, one event, one candidate per action; returns the user id."""
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.reply_candidate import ReplyCandidate
    from app.models.reply_feedback import ReplyFeedback
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"eval-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="telegram", label="评测")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user.id,
            source_id=source.id,
            sender="1",
            content="明天有空吗",
            external_id=f"e-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc),
            status="ready",
        )
        session.add(event)
        session.flush()

        for action in actions:
            candidate = ReplyCandidate(
                event_id=event.id,
                request_id=f"r-{uuid.uuid4().hex}",
                content=f"草稿 {action} {uuid.uuid4().hex[:4]}",
                provider="p",
                model="m",
                input_tokens=1,
                output_tokens=1,
                used_memory_ids=[],
            )
            session.add(candidate)
            session.flush()
            session.add(
                ReplyFeedback(
                    candidate_id=candidate.id,
                    event_id=event.id,
                    action=action,
                    final_content="改过的" if action == "edited" else None,
                )
            )

        for _ in range(silent):
            session.add(
                ReplyCandidate(
                    event_id=event.id,
                    request_id=f"r-{uuid.uuid4().hex}",
                    content=f"无人评 {uuid.uuid4().hex[:6]}",
                    provider="p",
                    model="m",
                    input_tokens=1,
                    output_tokens=1,
                    used_memory_ids=[],
                )
            )
        session.commit()
        return user.id


def _metrics(user_id: int):
    from app import evaluation
    from app.db import SessionLocal

    with SessionLocal() as session:
        return evaluation.reply_metrics(session, user_id)


def test_acceptance_counts_only_dispositions_not_silence():
    user_id = _seed(["accepted", "accepted", "edited", "rejected"], silent=6)

    m = _metrics(user_id)

    # Four dispositions: 2 accepted, 1 edited, 1 rejected.
    assert m["judged"] == 4
    assert m["accepted"] == 2
    assert m["edited"] == 1
    assert m["rejected"] == 1
    assert m["rate_accepted"] == pytest.approx(0.5)
    # Six drafts nobody ever looked at are reported, not folded into a rate.
    assert m["unreviewed"] == 6


def test_a_system_nobody_uses_does_not_look_perfect():
    """The failure this guards: 1 accepted out of 1 judged while 99 drafts sit
    unread would read as "100% acceptance"."""
    user_id = _seed(["accepted"], silent=99)

    m = _metrics(user_id)

    assert m["rate_accepted"] == pytest.approx(1.0)
    assert m["unreviewed"] == 99
    # The label exists so a caller cannot present 1/1 as a real rate.
    assert m["sample"] == "insufficient"


def test_regenerated_is_not_counted_against_a_draft():
    """Asking for another draft is a request, not a verdict."""
    user_id = _seed(["accepted", "regenerated"])

    m = _metrics(user_id)

    assert m["judged"] == 1
    assert m["regenerated"] == 1
    assert m["rate_accepted"] == pytest.approx(1.0)


def test_an_empty_window_reports_nothing_rather_than_zero_percent():
    user_id = _seed([])

    m = _metrics(user_id)

    assert m["judged"] == 0
    assert m["rate_accepted"] is None
    assert m["sample"] == "none"


def test_edit_rate_is_reported_next_to_acceptance():
    """High edits mean the shape is right and the wording is not — a prompt
    fix, not a model swap. It has to be visible on its own."""
    user_id = _seed(["accepted", "edited", "edited", "edited"])

    m = _metrics(user_id)

    assert m["rate_edited"] == pytest.approx(0.75)
    assert m["rate_accepted"] == pytest.approx(0.25)


def test_the_window_excludes_older_feedback():
    from app.db import SessionLocal
    from app.models.reply_feedback import ReplyFeedback

    user_id = _seed(["accepted", "accepted"])

    # Push one of them outside a one-day window.
    with SessionLocal() as session:
        row = session.query(ReplyFeedback).first()
        row.created_at = datetime.now(timezone.utc) - timedelta(days=10)
        session.commit()

    from app import evaluation

    with SessionLocal() as session:
        recent = evaluation.reply_metrics(session, user_id, days=1)
        everything = evaluation.reply_metrics(session, user_id, days=365)

    assert recent["judged"] == 1
    assert everything["judged"] == 2


def test_one_accounts_feedback_is_not_counted_for_another():
    first = _seed(["accepted", "accepted"])
    second = _seed(["rejected"])

    assert _metrics(first)["rejected"] == 0
    assert _metrics(second)["rejected"] == 1

# --------------------------------------------------------------------------
# the HTTP surface
# --------------------------------------------------------------------------


@pytest.fixture
def client(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def test_the_endpoint_returns_the_metrics(client):
    user_id = _seed(["accepted", "rejected"])

    body = client.get(f"/api/evaluation/replies?user_id={user_id}").json()

    assert body["judged"] == 2
    assert body["accepted"] == 1
    assert body["sample"] == "insufficient"


def test_another_accounts_feedback_is_not_readable(client):
    _mine = _seed(["accepted"])
    theirs = _seed(["rejected", "rejected"])

    body = client.get(f"/api/evaluation/replies?user_id={theirs}").json()

    assert body["rejected"] == 2


def test_an_unauthenticated_caller_is_refused(client, monkeypatch):
    """The suite signs every request in by default (conftest), so this one puts
    the real session lookup back — otherwise "needs a login" can never be
    observed."""
    from app import auth

    real = _REAL_SESSION_USER_ID
    monkeypatch.setattr(auth, "session_user_id", real)

    response = client.get("/api/evaluation/replies?user_id=1")
    assert response.status_code == 401


def test_the_window_bounds_are_enforced(client):
    user_id = _seed(["accepted"])
    assert client.get(f"/api/evaluation/replies?user_id={user_id}&days=0").status_code == 422
    assert client.get(f"/api/evaluation/replies?user_id={user_id}&days=999").status_code == 422
