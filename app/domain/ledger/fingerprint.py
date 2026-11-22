"""RequestFingerprint — what makes two postings "the same request".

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
from typing import Self

from app.domain.ledger.journal import JournalLine


@dataclass(frozen=True, slots=True)
class RequestFingerprint:
    """A SHA-256 digest of a request's journal lines."""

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
