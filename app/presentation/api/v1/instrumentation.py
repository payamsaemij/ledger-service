"""Where Prometheus reads the service: ``GET /metrics``."""

from fastapi import APIRouter, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.infrastructure.instrumentation import METRICS_PATH

router = APIRouter()


@router.get(METRICS_PATH, include_in_schema=False)
def metrics(request: Request) -> Response:
    """What the process holds, in the Prometheus text format. Nothing here touches the database."""
    return Response(
        content=generate_latest(request.app.state.instrumentation.registry),
        media_type=CONTENT_TYPE_LATEST,
    )
