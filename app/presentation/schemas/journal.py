"""HTTP schema of the journal lines a caller sends.

A caller sends journal lines in exactly two places: with the capture of a
hold and with the adjustment of a posted entry. Nowhere else — which lines
a transfer, a loan disbursement or a repayment is made of is the ledger's
own accounting rule (see ``app.domain.ledger.journal.booking``), never
something a caller sends.
"""

from pydantic import BaseModel, Field

from app.domain.ledger import Direction


class JournalLineRequest(BaseModel):
    """One leg of the journal entry the caller sends."""

    account_reference: str = Field(
        min_length=1,
        max_length=64,
        description="The account this leg moves: an in-bank account number.",
    )
    direction: Direction
    amount: int = Field(strict=True, gt=0, description="Rials. Always positive.")
