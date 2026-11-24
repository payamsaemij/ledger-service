"""RequestFingerprint — what makes two requests "the same request".

An operation id is single-use: once recorded, re-presenting it replays
the recorded outcome. That is only honest when the replayed request IS
the recorded request, so the operation stores a digest of its financial
content — the journal lines in a canonical order — and refuses a
mismatch. Non-financial fields (descriptions, references) are
deliberately absent from it.
"""

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Self

from app.domain.ledger.journal.journal import JournalLine
from app.domain.ledger.reservations.exceptions import InvalidReservationError
from app.domain.ledger.value_objects.account_reference import AccountReference
from app.domain.ledger.value_objects.currency import Currency


@dataclass(frozen=True, slots=True)
class RequestFingerprint:
    """A SHA-256 digest of a request's financial content."""

    value: str

    @classmethod
    def of(cls, lines: Iterable[JournalLine]) -> Self:
        canonical = ";".join(
            f"{line.account}:{line.direction.value}:{line.amount.amount}"
            f":{line.amount.currency.value}"
            for line in sorted(
                lines,
                key=lambda line: (str(line.account), line.direction.value, line.amount.amount),
            )
        )
        return cls(hashlib.sha256(canonical.encode("utf-8")).hexdigest())

    @classmethod
    def of_reservation(
        cls, account: AccountReference, amount: int, expires_at: datetime
    ) -> Self:
        """The fingerprint of a hold request: what it holds, where, until when.

        The reason and the business reference are deliberately absent: they
        describe the request, they are not its financial content.
        """
        if expires_at.utcoffset() is None:
            # Without a time zone there is no instant to fingerprint.
            raise InvalidReservationError("expires_at must be timezone-aware")
        canonical = (
            f"reservation:{account}:{amount}:{Currency.IRR.value}:"
            f"{expires_at.astimezone(UTC).isoformat()}"
        )
        return cls(hashlib.sha256(canonical.encode("utf-8")).hexdigest())
