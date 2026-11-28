"""Translations between the domain objects and the ORM models.

The domain never sees SQLAlchemy: repositories hand domain objects in and
out, and these functions do the field-by-field copying. Every "from model"
translation rebuilds the domain object through its normal constructor, so
reading a row re-validates its invariants (an unbalanced entry could not
even be loaded).

One module per kind of object; this file re-exports them all.
"""

from app.infrastructure.db.mappers.account import (
    account_from_model,
    account_to_model,
    account_values,
)
from app.infrastructure.db.mappers.journal import entry_from_model, entry_to_model
from app.infrastructure.db.mappers.posting_operation import (
    operation_from_model,
    operation_to_model,
)
from app.infrastructure.db.mappers.reservation import (
    apply_reservation,
    change_to_model,
    reservation_from_model,
    reservation_to_model,
)

__all__ = [
    "account_from_model",
    "account_to_model",
    "account_values",
    "apply_reservation",
    "change_to_model",
    "entry_from_model",
    "entry_to_model",
    "operation_from_model",
    "operation_to_model",
    "reservation_from_model",
    "reservation_to_model",
]
