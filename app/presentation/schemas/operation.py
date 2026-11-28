"""HTTP schemas of the operations API.

An operation is anything the ledger answers with a verdict: the bank's own
operations another service asks it to post (a transfer, a loan paid out, a
loan paid back) and the corrections of a posted entry (a reversal, an
adjustment). The verdicts are the published contract — a caller maps
``result`` and never parses a message: ``POSTED``, ``DUPLICATE`` (the
operation id was already recorded; the body carries its outcome) and the
two refusals by the state of an account.
"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.application.ledger.posting import PostingResult, PostingVerdict
from app.domain.ledger.value_objects.operation_id import OPERATION_ID_PATTERN
from app.presentation.schemas.journal import JournalLineRequest

_IDEMPOTENCY_KEY = (
    "Your idempotency key for this operation, for example"
    " ``{transfer_id}:execute``. A request repeated with the same key never"
    " posts twice: it answers with the outcome the first one recorded. The"
    " outcome of a key is final — another attempt is another key."
)


class _OperationRequest(BaseModel):
    """What every posted operation carries: its key and the currency it is in."""

    operation_id: str = Field(pattern=OPERATION_ID_PATTERN, description=_IDEMPOTENCY_KEY)
    currency: Literal["IRR"] = Field(
        default="IRR",
        description="Amounts are integers in Rials; the ledger keeps no other currency.",
    )


class TransferRequest(_OperationRequest):
    """Money moves between two accounts of this bank; the bank keeps the fee.

    The source pays the amount and the fee, the destination receives the
    amount and the fee is the bank's income. All of it is one journal entry.
    """

    type: Literal["TRANSFER"]
    source_account_reference: str = Field(
        min_length=1, max_length=64, description="The account that pays the amount and the fee."
    )
    destination_account_reference: str = Field(
        min_length=1, max_length=64, description="The account that receives the amount."
    )
    amount: int = Field(strict=True, gt=0, description="Rials the destination receives.")
    fee: int = Field(
        default=0,
        strict=True,
        ge=0,
        description="Rials the bank keeps on top of the amount; the source pays them too.",
    )


class ExternalTransferRequest(_OperationRequest):
    """Money leaves the bank through a payment rail; the bank keeps the fee.

    The amount waits in transit until the rail settles it. The beneficiary
    is not the ledger's to know: this request names the paying account only.
    """

    type: Literal["EXTERNAL_TRANSFER"]
    source_account_reference: str = Field(
        min_length=1, max_length=64, description="The account that pays the amount and the fee."
    )
    amount: int = Field(strict=True, gt=0, description="Rials sent out through the rail.")
    fee: int = Field(
        default=0,
        strict=True,
        ge=0,
        description="Rials the bank keeps on top of the amount; the source pays them too.",
    )


class LoanDisbursementRequest(_OperationRequest):
    """A loan is paid out: the borrower's account receives the amount."""

    type: Literal["LOAN_DISBURSEMENT"]
    account_reference: str = Field(
        min_length=1, max_length=64, description="The borrower's account."
    )
    amount: int = Field(strict=True, gt=0, description="Rials paid out to the borrower.")


class LoanRepaymentRequest(_OperationRequest):
    """A loan is paid back out of the borrower's balance, the interest included.

    The borrower pays ``amount``; the part that is ``interest`` is the
    bank's income and the rest pays the loan down.
    """

    type: Literal["LOAN_REPAYMENT"]
    account_reference: str = Field(
        min_length=1, max_length=64, description="The borrower's account."
    )
    amount: int = Field(strict=True, gt=0, description="Rials the borrower pays, interest included.")
    interest: int = Field(
        default=0,
        strict=True,
        ge=0,
        description="The part of ``amount`` that is interest; it cannot exceed ``amount``.",
    )


#: One of the bank's operations, told apart by ``type``.
OperationPostRequest = Annotated[
    TransferRequest | ExternalTransferRequest | LoanDisbursementRequest | LoanRepaymentRequest,
    Field(discriminator="type"),
]


class _CorrectionRequest(BaseModel):
    """What a reversal and an adjustment both carry: their own key, a reason, a requester."""

    operation_id: str = Field(pattern=OPERATION_ID_PATTERN, description=_IDEMPOTENCY_KEY)
    reason: str = Field(min_length=1, max_length=500, description="Why the entry is corrected.")
    requested_by: str = Field(
        min_length=1, max_length=128, description="Who asked for the correction."
    )


class OperationReverseRequest(_CorrectionRequest):
    """A request to undo, in full, the entry posted under the operation in the path."""


class OperationAdjustRequest(_CorrectionRequest):
    """A request to correct part of the entry posted under the operation in the path.

    The correction is one balanced journal entry on the accounts of the
    entry it corrects — a fee given back, a shortfall completed. Anything
    else is a new operation, not an adjustment.
    """

    lines: list[JournalLineRequest] = Field(min_length=2, description="The correction itself.")


class OperationResultRead(BaseModel):
    """The final answer for an operation id."""

    operation_id: str
    result: PostingVerdict = Field(
        description=(
            "POSTED: the operation posted, and journal_entry_id names its entry."
            " DUPLICATE: this operation id was already recorded; the rest of the"
            " body is that recorded outcome. INSUFFICIENT_FUNDS, ACCOUNT_INELIGIBLE:"
            " refused by the state of an account, and detail says why — nothing moved."
        )
    )
    #: The entry this operation posted; ``None`` when it was refused.
    journal_entry_id: UUID | None
    #: Why the ledger refused the operation; ``None`` when it posted.
    detail: str | None
    #: ``True`` when the outcome is one recorded by an earlier request.
    replayed: bool


def to_operation_result(result: PostingResult) -> OperationResultRead:
    return OperationResultRead(
        operation_id=str(result.operation_id),
        result=result.verdict,
        journal_entry_id=result.journal_entry_id,
        detail=result.detail,
        replayed=result.replayed,
    )
