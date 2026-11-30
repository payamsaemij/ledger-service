"""The reconciliation API: what the ledger's records say about each other, and the one repair.

Internal service API: the report is for services that hold
``reconciliation:read``, and the rebuild for ``reconciliation:rebuild`` —
an operator's scope, handed to few (see ``app.presentation.deps.require``).

``GET /reconciliation`` reconciles the whole ledger now and says what it
found: every rule, what waits, and what is in transit to a payment rail. It
reports and changes nothing. ``POST /reconciliation/rebuild`` is the one
repair that is ever right to make: it rewrites the ``balance`` and
``reserved`` projections from the journal and the reservations — their
sources — and touches nothing else, then reconciles again to show how the
ledger stands. The journal is never rewritten to make a finding go away: a
finding in the journal itself is for a person to look into.
"""

from fastapi import APIRouter, Depends

from app.application.ledger.maintenance.rebuild_balances import RebuildBalancesHandler
from app.application.ledger.maintenance.reconcile import ReconciliationState
from app.application.ledger.ports import UnitOfWork
from app.presentation.deps import (
    ACCESS_REFUSALS,
    Scope,
    authenticate_service,
    get_reconciliation_state,
    get_uow,
    require,
)
from app.presentation.schemas.reconciliation import (
    RebuildRead,
    ReconciliationRead,
    to_rebuild_read,
    to_reconciliation_read,
)

router = APIRouter(
    prefix="/reconciliation",
    tags=["reconciliation"],
    responses=ACCESS_REFUSALS,
    dependencies=[Depends(authenticate_service)],
)


@router.get(
    "",
    response_model=ReconciliationRead,
    dependencies=[Depends(require(Scope.RECONCILIATION_READ))],
)
def get_reconciliation(
    state: ReconciliationState = Depends(get_reconciliation_state),
) -> ReconciliationRead:
    """Reconcile the ledger now.

    ``200`` whatever it found: ``consistent`` in the body says whether any
    rule is broken, and the metrics remember this run.
    """
    return to_reconciliation_read(state.run())


@router.post(
    "/rebuild",
    response_model=RebuildRead,
    dependencies=[Depends(require(Scope.RECONCILIATION_REBUILD))],
)
def rebuild_projections(
    state: ReconciliationState = Depends(get_reconciliation_state),
    uow: UnitOfWork = Depends(get_uow),
) -> RebuildRead:
    """Rebuild the balance and reserved projections from their sources.

    Only accounts whose projections disagree are rewritten. The journal
    and the reservations are never touched; where they themselves put an
    account below its floor, the rebuild refuses (``422``) instead.
    """
    repaired = RebuildBalancesHandler(uow).rebuild()
    return to_rebuild_read(repaired, state.run())
