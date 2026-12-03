"""Apply Alembic migrations: ``python -m app.migrate``.

Databases created by the old ``Base.metadata.create_all()`` have the tables but no
``alembic_version``. They are stamped at the baseline revision (0001) instead of being
re-created, then upgraded normally, so existing data is kept.
"""
import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text

ROOT = Path(__file__).resolve().parent.parent
BASELINE_REVISION = "0001"
BASELINE_TABLES = {"projects", "experiments"}
LOCK_NAME = "plan2sim_migrate"
log = logging.getLogger(__name__)


def alembic_config(connection=None) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "app" / "migrations"))
    if connection is not None:
        config.attributes["connection"] = connection
    return config


def upgrade_database(engine: Engine, revision: str = "head") -> None:
    with engine.connect() as connection:
        mysql = connection.dialect.name == "mysql"
        if mysql:
            # API, worker and migrate job may start together; only one migrates at a time.
            got = connection.execute(text("SELECT GET_LOCK(:name, 120)"), {"name": LOCK_NAME}).scalar()
            if got != 1:
                raise RuntimeError("Timed out waiting for the database migration lock.")
        try:
            tables = set(inspect(connection).get_table_names())
            config = alembic_config(connection)
            if "alembic_version" not in tables and BASELINE_TABLES <= tables:
                log.warning("Legacy create_all() schema found; stamping baseline %s.", BASELINE_REVISION)
                command.stamp(config, BASELINE_REVISION)
            command.upgrade(config, revision)
            connection.commit()
        finally:
            if mysql:
                connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": LOCK_NAME})


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    from app.db import engine

    upgrade_database(engine)
    log.info("Database is at the latest migration.")


if __name__ == "__main__":
    main()
