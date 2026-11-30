"""``python -m tests.support.contracts``: write the published contracts from the service as it is now."""

from app.infrastructure.config import Settings
from tests.support.contracts import HERE, write

for path in write(Settings()):
    print(f"wrote {path.relative_to(HERE.parents[2])}")
