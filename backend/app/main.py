from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api.events import router as events_router
from app.api.feedback import router as feedback_router
from app.api.memories import router as memories_router
from app.api.persona import router as persona_router
from app.api.replies import router as replies_router
from app.api.usage import router as usage_router
from app.db import SessionLocal


def create_app() -> FastAPI:
    app = FastAPI(title="Super-agent API")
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

    return app


app = create_app()
