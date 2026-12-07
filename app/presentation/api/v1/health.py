from fastapi import APIRouter, Depends, Request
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
def readiness(request: Request, session: Session = Depends(get_session)):
    """Readiness: can this instance serve traffic (database reachable)?"""
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError as error:
        # Left on the request: the probe's line then says what kept the database
        # from answering, as the line of any request does when a handler answers
        # for a failure.
        request.state.failure = error
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "database": "down"},
        )
    return {"status": "ready", "database": "up"}
