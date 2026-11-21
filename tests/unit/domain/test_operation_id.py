"""OperationId validation — opaque token, caller-minted."""

import pytest

from app.domain.ledger import OperationId


def test_accepts_the_caller_execute_format() -> None:
    op = OperationId("0245637d-2d78-49f8-b014-aad9b8c41963:execute")
    assert op.value.endswith(":execute")


def test_accepts_the_reverse_suffix() -> None:
    assert OperationId("abc123:reverse").value == "abc123:reverse"


@pytest.mark.parametrize(
    "bad",
    ["", " leading", "trailing ", ":starts-with-colon", "x" * 129, "has space"],
)
def test_rejects_malformed_ids(bad: str) -> None:
    with pytest.raises(ValueError, match="invalid operation id"):
        OperationId(bad)
