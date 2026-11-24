"""Compatibility import: ``Currency`` lives in ``value_objects``, where the
domain's value objects were grouped by topic."""

from app.domain.ledger.value_objects.currency import Currency

__all__ = ["Currency"]
