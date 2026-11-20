from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.presentation.deps import get_session

router = APIRouter(tags=["health"])


@router.get("/health/live")
def liveness() -> dict[str, str]:
    """Liveness: is the process itself up? Never checks dependencies."""
    return {"status": "alive"}


@router.get("/health/ready")
def readiness(session: Session = Depends(get_session)):
    """Readiness: can this instance serve traffic (database reachable)?"""
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "database": "down"},
        )
    return {"status": "ready", "database": "up"}
