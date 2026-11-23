from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api.events import router as events_router
from app.api.feedback import router as feedback_router
from app.api.memories import router as memories_router
from app.api.persona import router as persona_router
from app.api.replies import router as replies_router
from app.api.usage import router as usage_router
from app.db import SessionLocal

#: ``backend/app/main.py`` → repo root → ``frontend/``. Served same-origin so
#: the page needs no CORS at all; the mount is skipped when the directory is
#: absent (e.g. a backend-only checkout, or the test suite).
FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"


def create_app() -> FastAPI:
    app = FastAPI(title="Super-agent API")
    # V1 has no auth and every call states its ``user_id`` explicitly. Allowing
    # any origin lets ``python3 -m http.server`` host the frontend during
    # development; it grants nothing the API does not already expose to a
    # direct HTTP client.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(events_router)
    app.include_router(replies_router)
    app.include_router(feedback_router)
    app.include_router(memories_router)
    app.include_router(persona_router)
    app.include_router(usage_router)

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
