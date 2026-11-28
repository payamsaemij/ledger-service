"""Raw SQL for the tests that look at the database itself.

The domain refuses an invalid row before the database ever sees it. These
helpers write rows with plain SQL — past the domain and past the
repositories — read one row back, and assert what the CHECK constraints,
the keys and the triggers refuse on their own.
"""

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, ProgrammingError


def write(engine: Engine, statement: str, params: dict) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement), params)


def read_row(engine: Engine, statement: str, params: dict) -> tuple:
    """One row of a raw query, as a tuple."""
    with engine.connect() as connection:
        return tuple(connection.execute(text(statement), params).one())


def expect_constraint(
    engine: Engine, statement: str, params: dict, error: str, constraint: str
) -> None:
    """The statement must fail on exactly one named constraint."""
    with pytest.raises(IntegrityError) as excinfo:
        write(engine, statement, params)
    assert excinfo.value.orig.__class__.__name__ == error
    assert excinfo.value.orig.diag.constraint_name == constraint


def expect_trigger(engine: Engine, statement: str, params: dict, message: str) -> None:
    """The statement must be refused by a trigger whose text says why."""
    with pytest.raises(ProgrammingError) as excinfo:
        write(engine, statement, params)
    assert excinfo.value.orig.__class__.__name__ == "RaiseException"
    assert message in str(excinfo.value.orig)
