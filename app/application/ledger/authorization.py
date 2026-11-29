"""Who may do what — the ledger's service-to-service authorization.

Every caller of the ledger's API is a service of the platform, never a
customer. A service proves what it is with a secret of its own, sent as the
``X-Service-Token`` header: that is authentication, and it names the caller.
What the caller may then do is a separate question, answered here: each
service holds scopes, and each endpoint requires the scopes for what it does.
Holding a valid secret authorizes nothing by itself.

A scope is ``resource:action``. The financial ones are the point of the
model: a service may read every account and still not be allowed to post a
transfer, and a service that posts transfers may not disburse loans. An
operation is also corrected only by a service allowed to post that kind of
operation — whoever may undo a transfer could have posted it.
"""

from dataclasses import dataclass
from enum import Enum

from app.domain.ledger import PostingKind


class Scope(str, Enum):
    """What a service may do. The values are what the configuration names."""

    ACCOUNTS_READ = "accounts:read"
    OPERATIONS_READ = "operations:read"
    TRANSFERS_WRITE = "transfers:write"
    LOANS_WRITE = "loans:write"
    RESERVATIONS_READ = "reservations:read"
    RESERVATIONS_WRITE = "reservations:write"
    CORRECTIONS_WRITE = "corrections:write"
    RECONCILIATION_READ = "reconciliation:read"
    RECONCILIATION_REBUILD = "reconciliation:rebuild"
    EVENTS_MANAGE = "events:manage"
    METRICS_READ = "metrics:read"


#: The scope that lets a service post each kind of the bank's operations.
WRITE_SCOPE_OF = {
    PostingKind.TRANSFER: Scope.TRANSFERS_WRITE,
    PostingKind.EXTERNAL_TRANSFER: Scope.TRANSFERS_WRITE,
    PostingKind.LOAN_DISBURSEMENT: Scope.LOANS_WRITE,
    PostingKind.LOAN_REPAYMENT: Scope.LOANS_WRITE,
}


@dataclass(frozen=True, slots=True)
class Service:
    """The service a request is from, and what it may do."""

    name: str
    scopes: frozenset[Scope]

    def lacks(self, *scopes: Scope) -> tuple[Scope, ...]:
        """The scopes among ``scopes`` the service does not hold."""
        return tuple(scope for scope in scopes if scope not in self.scopes)


__all__ = ["Scope", "Service", "WRITE_SCOPE_OF"]
