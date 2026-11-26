"""FastAPI application assembly.

**Authentication.** Every ``/api/*`` route except login/logout and the
gateway webhooks requires a signed session cookie (see :mod:`app.auth`), and a
request that names a ``user_id`` other than the signed-in one is refused. The
gateway webhooks authenticate themselves (HMAC or secret header) and cannot
carry a cookie. Cross-origin browser access stays closed unless
``ALLOWED_ORIGINS`` names a separate static origin.
"""

import logging
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app import auth
from app.api.auth import router as auth_router
from app.api.channels import router as channels_router
from app.api.models_api import router as models_router
from app.api.evaluation import router as evaluation_router
from app.api.image_assets import router as image_assets_router
from app.api.contacts import router as contacts_router
from app.api.conversations import router as conversations_router
from app.api.data_sources import router as data_sources_router
from app.api.events import router as events_router
from app.api.export import router as export_router
from app.api.feedback import router as feedback_router
from app.api.gateways import router as gateways_router
from app.api.memories import router as memories_router
from app.api.persona import router as persona_router
from app.api.replies import router as replies_router
from app.api.system_status import router as system_status_router
from app.api.usage import router as usage_router
from app.api.users import router as users_router
from app.config import settings
from app.db import SessionLocal

#: ``backend/app/main.py`` → repo root → ``frontend/``. Served same-origin so
#: the page needs no CORS at all; the mount is skipped when the directory is
#: absent (e.g. a backend-only checkout, or the test suite). Only public
#: static assets belong here — ``StaticFiles`` serves every file in the
#: directory, so never place a ``.env``, sourcemap or server-side source in it.
FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"


def _allowed_origins() -> list[str]:
    """Configured cross-origin browser origins (empty means CORS is off)."""
    return [
        origin.strip()
        for origin in settings.allowed_origins.split(",")
        if origin.strip()
    ]


def _configure_logging() -> None:
    """Give the API process a root handler at LOG_LEVEL.

    uvicorn configures only its own loggers. Without this, every application
    ``logger.info`` — the gateway delivery lines included — was swallowed at
    the default WARNING level, which made a live gateway impossible to debug
    from ``docker logs``.
    """
    # A request URL can carry a secret in its path or query (the Telegram bot
    # token does), so the HTTP client loggers stay quiet below WARNING. This
    # runs before the early return: under pytest a root handler already exists
    # and basicConfig is skipped, but the levels must still be applied.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    if logging.getLogger().handlers:
        return
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(levelname)s %(name)s %(message)s",
    )



#: Routes that must work without a session: login/logout, and the platform
#: webhooks, which authenticate with their own signature.
#:
#: Exact paths, not prefixes. A prefix would also publish every route that
#: merely starts with the same characters — ``/api/auth/login-history`` is
#: exactly that shape, and a prefix match would have served one account's
#: sign-in history to anyone who asked.
_PUBLIC_API_PATHS = frozenset({"/api/auth/login", "/api/auth/logout"})
#: Genuine prefixes, where everything below them is public by design.
_PUBLIC_API_PREFIXES = ("/api/gateways/",)


def _is_public(path: str) -> bool:
    if path in _PUBLIC_API_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in _PUBLIC_API_PREFIXES)


def _install_auth_guard(app: FastAPI) -> None:
    @app.middleware("http")
    async def _require_login(request: Request, call_next):  # type: ignore[no-untyped-def]
        path = request.url.path
        if not path.startswith("/api/"):
            return await call_next(request)
        if _is_public(path):
            return await call_next(request)

        user_id = auth.session_user_id(request)
        if user_id is None:
            return JSONResponse(
                status_code=401, content={"detail": "not signed in"}
            )
        # The session decides who the caller is; a request that names a
        # different account is refused here rather than trusted downstream.
        claimed = request.query_params.get("user_id")
        if claimed is not None and (
            not claimed.isdigit() or int(claimed) != user_id
        ):
            return JSONResponse(
                status_code=403, content={"detail": "not your account"}
            )
        request.state.user_id = user_id
        return await call_next(request)


def _install_security_headers(app: FastAPI) -> None:
    """Browser-side hardening for every response, errors included.

    The console is a single page served from this origin with external CSS/JS
    and no framed content, so the policy can stay strict; ``style-src`` keeps
    ``'unsafe-inline'`` because the page sets a handful of inline grid styles.
    HSTS is sent only on a request nginx marked as HTTPS — the app itself
    speaks plain HTTP on the loopback.
    """

    @app.middleware("http")
    async def _add_security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "no-referrer")
        headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; "
            "connect-src 'self'; "
            "base-uri 'none'; "
            "form-action 'self'; "
            "frame-ancestors 'none'",
        )
        forwarded = request.headers.get("x-forwarded-proto", "")
        if request.url.scheme == "https" or forwarded == "https":
            headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response


def _bootstrap_media_storage() -> None:
    """Create the media bucket once, at startup.

    Best effort by design: a storage outage must not stop the API from
    serving text messages; it only means originals are not kept until it
    returns.
    """
    try:
        from app import media_store

        if media_store.is_enabled():
            media_store.ensure_bucket()
    except Exception:  # never block startup on object storage
        logging.getLogger(__name__).warning(
            "media storage bootstrap failed; continuing without originals"
        )


def create_app() -> FastAPI:
    _configure_logging()
    app = FastAPI(title="Super-agent API")
    _install_auth_guard(app)
    _install_security_headers(app)
    _bootstrap_media_storage()
    origins = _allowed_origins()
    if origins:
        # Off by default: V1 has no auth and object ids are enumerable, so an
        # allow-all policy would let any page in any browser read and write
        # another user's objects. A separate static dev server opts in here.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.include_router(events_router)
    app.include_router(replies_router)
    app.include_router(feedback_router)
    app.include_router(memories_router)
    app.include_router(persona_router)
    app.include_router(usage_router)
    app.include_router(users_router)
    app.include_router(data_sources_router)
    app.include_router(gateways_router)
    app.include_router(conversations_router)
    app.include_router(contacts_router)
    app.include_router(export_router)
    app.include_router(system_status_router)
    app.include_router(auth_router)
    app.include_router(channels_router)
    app.include_router(models_router)
    app.include_router(evaluation_router)
    app.include_router(image_assets_router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    def ready() -> dict[str, str]:
        try:
            with SessionLocal() as session:
                session.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            raise HTTPException(status_code=503, detail="database unavailable") from exc
        return {"status": "ready"}

    if FRONTEND_DIR.is_dir():
        # Mounted last so ``/api/*``, ``/health`` and ``/ready`` win.
        app.mount(
            "/",
            StaticFiles(directory=FRONTEND_DIR, html=True),
            name="frontend",
        )

    return app


app = create_app()
