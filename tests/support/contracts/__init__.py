"""The service's published contracts, as files.

What another service may depend on is written down here, and nothing
changes it quietly:

- ``openapi.json`` — the API document, exactly as the ledger serves it.
- ``operations/`` — the requests Transfer Service and Lending Service send
  and the answers the ledger gives them: one example per file, each played
  against the real service by ``tests/api/test_contract_api.py`` and copied
  into Transfer-Service, whose ledger adapter is tested against the same
  files. Both sides then agree on the same bytes.
- ``account.events.v1.json`` and ``ledger.events.v1.json`` — the envelopes
  the ledger consumes and publishes, as JSON Schema, described by the models
  in ``envelopes.py``.

To change a contract, change the service and write its files again
(``uv run python -m tests.support.contracts``); the tests fail until the
files say what the service does. Transfer-Service takes a copy of
``operations/`` with them.
"""

import json
from pathlib import Path

from app.domain.ledger import AccountReference
from tests.support.contracts.envelopes import AccountEnvelope, LedgerEnvelope, described
from tests.support.world import open_world

HERE = Path(__file__).parent
OPENAPI = HERE / "openapi.json"
OPERATIONS = HERE / "operations"
SCHEMAS = {
    "account.events.v1.json": AccountEnvelope,
    "ledger.events.v1.json": LedgerEnvelope,
}

#: The document names the service, not the deployment that serves it: its
#: title and version are whatever the code says, whatever the settings say.
DOCUMENTED_AS = {"app_name": "ledger-service", "app_version": "0.1.0"}


def served_openapi(settings) -> dict:
    """The API document as the ledger serves it."""
    from app.main import create_app

    return create_app(settings.model_copy(update=DOCUMENTED_AS)).openapi()


def a_world_from(given: dict, uow_factory) -> None:
    """The accounts an example starts with, built as production builds them: through the journal.

    ``given`` maps an account number to the Rials it holds. The standard cast
    of the test world is there as well, at zero.
    """
    balances = {AccountReference(number): rials for number, rials in given.items()}
    open_world(uow_factory, balances)


def operation_examples() -> list[Path]:
    return sorted(OPERATIONS.glob("*.json"))


def write(settings) -> list[Path]:
    """Write the API document and both schemas from the service as it is now."""
    document = json.dumps(served_openapi(settings), indent=2, ensure_ascii=False) + "\n"
    OPENAPI.write_text(document, encoding="utf-8")
    written = [OPENAPI]
    for name, envelope in SCHEMAS.items():
        schema = json.dumps(described(envelope), indent=2, ensure_ascii=False) + "\n"
        path = HERE / name
        path.write_text(schema, encoding="utf-8")
        written.append(path)
    return written
