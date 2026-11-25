"""Emails are identifiers: case must not create a second account."""

import uuid

import pytest


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def test_mixed_case_registration_is_the_same_account(client):
    local = f"case-{uuid.uuid4().hex}"

    first = client.post("/api/users", json={"email": f"{local}@Example.com"})
    assert first.status_code == 201
    assert first.json()["email"] == f"{local}@example.com"

    again = client.post("/api/users", json={"email": f"{local.upper()}@EXAMPLE.COM"})
    assert again.status_code == 409


def test_login_accepts_any_case(client, monkeypatch):
    from app import auth
    from app.db import SessionLocal
    from app.models.user import User

    email = f"login-{uuid.uuid4().hex}@example.com"
    with SessionLocal() as session:
        session.add(User(email=email, password_hash=auth.hash_password("correct horse")))
        session.commit()

    from app.config import settings

    # is_configured needs a secret; provide one for this test only.
    monkeypatch.setattr(
        settings, "auth_secret", settings.auth_secret or "test-secret-0123456789"
    )

    response = client.post(
        "/api/auth/login",
        json={"email": email.upper(), "password": "correct horse"},
    )
    assert response.status_code == 200
    assert response.json()["email"] == email
