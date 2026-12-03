from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic import command
from sqlalchemy import create_engine, inspect, text

from app.db import Base, engine, init_db
from app.migrate import alembic_config, upgrade_database


def _sqlite(tmp_path, name):
    return create_engine(f"sqlite:///{tmp_path / name}")


def _head():
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def _current(eng):
    with eng.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def test_single_migration_head():
    assert len(ScriptDirectory.from_config(alembic_config()).get_heads()) == 1


def test_fresh_database_upgrades_to_head(tmp_path):
    eng = _sqlite(tmp_path, "fresh.db")
    upgrade_database(eng)
    assert {"projects", "experiments", "alembic_version"} <= set(inspect(eng).get_table_names())
    assert _current(eng) == _head()


def test_legacy_create_all_database_is_adopted_without_data_loss(tmp_path):
    eng = _sqlite(tmp_path, "legacy.db")
    Base.metadata.create_all(eng)  # how the starter created tables before Alembic
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO projects (id, name, created_at) VALUES ('p1', '舊資料', '2026-11-01')"))
    upgrade_database(eng)
    assert _current(eng) == _head()
    with eng.connect() as conn:
        assert conn.execute(text("SELECT name FROM projects WHERE id = 'p1'")).scalar() == "舊資料"


def test_upgrade_is_idempotent_and_downgrade_works(tmp_path):
    eng = _sqlite(tmp_path, "roundtrip.db")
    upgrade_database(eng)
    upgrade_database(eng)
    with eng.connect() as conn:
        command.downgrade(alembic_config(conn), "base")
        conn.commit()
    assert not {"projects", "experiments"} & set(inspect(eng).get_table_names())
    upgrade_database(eng)
    assert _current(eng) == _head()


def test_models_match_migrations_on_configured_database():
    # Runs on SQLite in unit CI and on MySQL 8.4 in the mysql-integration job.
    init_db()
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    assert diff == [], f"Models changed without a migration: {diff}"
    assert _current(engine) == _head()
