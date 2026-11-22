"""Fixtures shared by the use-case unit tests."""

import pytest

from tests.support.ledger import ALICE, BOB, FEE
from tests.unit.application.fakes import World, funded_world

#: Opening balances of the world every use-case test starts from.
WORLD = {ALICE: 1_000_000, BOB: 0, FEE: 0}


@pytest.fixture
def world() -> World:
    return funded_world(WORLD)
