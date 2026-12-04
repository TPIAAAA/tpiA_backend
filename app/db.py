from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4
from sqlalchemy import create_engine, String, DateTime, JSON, Integer, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from app.core.config import DATABASE_URL


connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
# pool_recycle protects against MySQL idle connection timeout; SQLite CI remains supported.
engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=3600,
                       connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class Experiment(Base):
    __tablename__ = "experiments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    status: Mapped[str] = mapped_column(String(30), default="PENDING")
    seed: Mapped[int] = mapped_column(Integer)
    model_json: Mapped[dict] = mapped_column(JSON)
    result_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class SimulationRun(Base):
    """Agent 世界（kind="agent_world"）與情境研究（kind="study"）的背景執行，見 app/api/runs.py。"""
    __tablename__ = "simulation_runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    kind: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(30), default="PENDING")
    seed: Mapped[int] = mapped_column(Integer)
    model_json: Mapped[dict] = mapped_column(JSON)
    params_json: Mapped[dict] = mapped_column(JSON)               # 除了 model 與 seed 以外的請求參數
    summary_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # GET 主端點回傳的結果
    detail_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)   # 大量資料（Agent 事件、最終狀態），分頁讀取
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


def init_db():
    """Bring the schema to the latest Alembic revision (see app/migrate.py).

    Schema changes go through migrations in app/migrations/versions, not create_all().
    """
    from app.migrate import upgrade_database

    upgrade_database(engine)


def get_db():
    with SessionLocal() as session:
        yield session
