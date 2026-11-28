"""OperationId — the idempotency key of every financial operation.

Callers (Transfer Service) mint deterministic ids like
``{transfer_id}:execute`` and ``{transfer_id}:reverse``; the ledger treats
the id as an opaque, validated token whose uniqueness is the caller's
contract. The exact derivation is CALLER policy, deliberately not encoded
here.
"""

import re
from dataclasses import dataclass

#: Alphanumerics with ':', '_' and '-' separators, 1..128 chars. The API
#: documents this same pattern, so what a caller is told it may send cannot
#: drift from what the ledger accepts.
OPERATION_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9:_-]{0,127}$"
_OPERATION_ID_PATTERN = re.compile(OPERATION_ID_PATTERN)


@dataclass(frozen=True, slots=True)
class OperationId:
    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not _OPERATION_ID_PATTERN.fullmatch(
            self.value
        ):
            raise ValueError(
                f"invalid operation id {self.value!r}: expected 1-128 chars of"
                " letters, digits, ':', '_' or '-' (starting alphanumeric)"
            )

    def __str__(self) -> str:
        return self.value
