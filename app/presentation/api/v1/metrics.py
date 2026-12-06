"""The metrics endpoint: the operational state in the Prometheus text format.

Internal service API: it takes ``metrics:read`` like no other endpoint
(see ``app.presentation.deps.require``), because what it exports — how much
money waits in transit, what the reconciliation found — is the bank's
business. A scraper gets a credential of its own with that scope and
nothing else, and sends it as the ``X-Service-Token`` header. How many
operations the ledger answered, and with what outcome, is not here: it is
counted as each one is answered and read from ``/metrics``, open on the
loopback like every service's.

The answer is assembled from what the service remembers and never touches
the database, so it is served while the database is down — when it is
needed most. What is one reconciliation interval old is the report; what is
exact is the moment it was taken.
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse

from app.presentation.deps import ACCESS_REFUSALS, Scope, require
from app.presentation.metrics import CONTENT_TYPE, PoolReadings, operational_metrics, render

router = APIRouter(
    tags=["metrics"], responses=ACCESS_REFUSALS, dependencies=[Depends(require(Scope.METRICS_READ))]
)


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
