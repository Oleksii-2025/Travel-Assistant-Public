"""Alembic environment.

* The URL comes from ``DATABASE_URL`` (application settings), never from alembic.ini.
* Online mode uses the synchronous psycopg 3 driver (same package as the app).
* Offline mode (``alembic upgrade head --sql``) needs no database and no secret:
  without ``DATABASE_URL`` it renders PostgreSQL SQL from a credential-free URL.
"""

from __future__ import annotations

import logging
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import URL

from app.core.config import Feature, get_settings
from app.core.logging import SecretMaskingFilter
from app.db.models import Base
from app.db.url import DRIVER_NAME, to_sqlalchemy_url

config = context.config
target_metadata = Base.metadata
settings = get_settings()

# CLI run: set up logging from alembic.ini and mask secrets in anything Alembic or
# SQLAlchemy might log. Callers that own logging (the app, tests) set
# config.attributes["configure_logger"] = False.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)
    _masking = SecretMaskingFilter(settings.secret_values())
    for _handler in logging.getLogger().handlers:
        _handler.addFilter(_masking)


def _database_url(*, required: bool) -> URL:
    if settings.database_url is None:
        if required:
            settings.require(Feature.DATABASE)  # raises ConfigurationError (name only)
        return URL.create(DRIVER_NAME)
    return to_sqlalchemy_url(settings.database_url.get_secret_value())


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(required=False),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(
        _database_url(required=True),
        poolclass=pool.NullPool,
        hide_parameters=True,
        connect_args={"connect_timeout": settings.db_connect_timeout},
    )
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection, target_metadata=target_metadata, compare_type=True
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
