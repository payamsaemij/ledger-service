from logging.config import fileConfig

from alembic import context
from sqlalchemy import URL, create_engine, pool

from app.infrastructure.config import Settings
from app.infrastructure.db.engine import build_db_url
from app.infrastructure.db.models import Base

config = context.config

if config.config_file_name is not None:
    # disable_existing_loggers=False: the test suites run alembic in-process
    # after importing the app; the default (True) would silence every app
    # logger created at import time for the rest of the session.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _database_url() -> URL:
    """The URL migrations run against.

    An explicit URL (``config.attributes["db_url"]``) wins: test suites can
    pass their own settings snapshot. Production/CI default to ``Settings()``
    composed through ``build_db_url``.
    """
    explicit = config.attributes.get("db_url")
    if explicit is not None:
        return explicit
    return build_db_url(Settings())


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url().render_as_string(hide_password=False),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(_database_url(), poolclass=pool.NullPool)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
