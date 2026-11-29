"""The metrics endpoint: the operational state in the Prometheus text format.

Internal service API: it requires the shared service token like every other
endpoint (``app.presentation.deps.require_service_token``), because what it
exports — how many postings were refused, how much money waits in transit —
is the bank's business. Prometheus sends the token as a header in its
scrape configuration.

The answer is assembled from what the service remembers and never touches
the database, so it is served while the database is down — when it is
needed most. What is one reconciliation interval old is the report; what is
exact is the moment it was taken.
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse

from app.presentation.deps import require_service_token
from app.presentation.metrics import CONTENT_TYPE, PoolReadings, operational_metrics, render

router = APIRouter(tags=["metrics"], dependencies=[Depends(require_service_token)])


@router.get("/metrics", response_class=PlainTextResponse)
def metrics(request: Request) -> PlainTextResponse:
    """The operational metrics, in the Prometheus text format."""
    pool = request.app.state.engine.pool
    events = getattr(request.app.state, "events", None)
    body = render(
        operational_metrics(
            request.app.state.reconciliation.report,
            failed_runs=request.app.state.reconciliation.failed_runs,
            lag=None if events is None else events.lag,
            pool=PoolReadings(idle=pool.checkedin(), checked_out=pool.checkedout()),
        )
    )
    return PlainTextResponse(body, media_type=CONTENT_TYPE)
