from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
import os
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.db import Base, engine, init_db
from app.migrate import BASELINE_TABLES, alembic_config, upgrade_database


# 有建立資料庫權限的 MySQL 連線（不含資料庫名稱），例如 CI 的 root。
# 未設定時 MySQL 版本的 migration 測試會跳過；不會動到 DATABASE_URL 指向的開發資料庫。
MYSQL_ADMIN_URL = os.getenv("MYSQL_ADMIN_URL")


@pytest.fixture(params=["sqlite", "mysql"])
def scratch_engine(request, tmp_path):
    """一個空的暫存資料庫，測試結束後刪除。"""
    if request.param == "sqlite":
        eng = create_engine(f"sqlite:///{tmp_path / 'scratch.db'}")
        yield eng
        eng.dispose()
        return
    if not MYSQL_ADMIN_URL:
        pytest.skip("未設定 MYSQL_ADMIN_URL")
    name = f"plan2sim_mig_{uuid4().hex[:12]}"
    admin = create_engine(MYSQL_ADMIN_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"))
    eng = create_engine(make_url(MYSQL_ADMIN_URL).set(database=name))
    try:
        yield eng
    finally:
        eng.dispose()
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS `{name}`"))
        admin.dispose()


def _head():
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def _current(eng):
    with eng.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def test_single_migration_head():
    assert len(ScriptDirectory.from_config(alembic_config()).get_heads()) == 1


def test_fresh_database_upgrades_to_head(scratch_engine):
    eng = scratch_engine
    upgrade_database(eng)
    assert {"projects", "experiments", "alembic_version"} <= set(inspect(eng).get_table_names())
    assert _current(eng) == _head()


def test_legacy_create_all_database_is_adopted_without_data_loss(scratch_engine):
    eng = scratch_engine
    # how the starter created tables before Alembic: only the baseline tables existed then
    Base.metadata.create_all(eng, tables=[Base.metadata.tables[t] for t in sorted(BASELINE_TABLES)])
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO projects (id, name, created_at) VALUES ('p1', '舊資料', '2026-11-01')"))
    upgrade_database(eng)
    assert _current(eng) == _head()
    with eng.connect() as conn:
        assert conn.execute(text("SELECT name FROM projects WHERE id = 'p1'")).scalar() == "舊資料"


def test_upgrade_is_idempotent_and_downgrade_works(scratch_engine):
    eng = scratch_engine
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
