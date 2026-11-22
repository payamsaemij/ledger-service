from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# Every constraint gets a deterministic name, so migrations, error
# translation (the unit of work recognises the operation-id uniqueness by
# name) and the schema tests all refer to the same identifiers.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(referred_table_name)s_%(column_0_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """The single declarative base every ledger ORM model inherits from."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
