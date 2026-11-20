from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """The single declarative base every ledger ORM model inherits from."""
