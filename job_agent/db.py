from __future__ import annotations

from pathlib import Path

from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

from job_agent import models  # noqa: F401  (registers tables with SQLModel metadata)

# WAL lets a reader and a writer (e.g. the dashboard and a scheduled run,
# now two separate processes) coexist instead of the default
# rollback-journal's whole-file exclusive write lock. busy_timeout makes a
# genuine two-writers-at-once collision retry for up to 10s instead of
# immediately raising "database is locked".
_BUSY_TIMEOUT_MS = 10_000


def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    cursor.close()


def get_engine(database_path: str | Path):
    engine = create_engine(f"sqlite:///{database_path}")
    event.listen(engine, "connect", _set_sqlite_pragmas)
    return engine


def _ensure_job_grade_columns(engine) -> None:
    # create_all only ever adds brand-new tables, never columns to an
    # existing one -- an existing job_agent.db from before low_grade/
    # high_grade existed needs this to actually gain them.
    with engine.connect() as conn:
        existing = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(job)")}
        for column in ("low_grade", "high_grade", "pay_plan"):
            if column not in existing:
                conn.exec_driver_sql(f"ALTER TABLE job ADD COLUMN {column} TEXT")
        conn.commit()


def init_db(database_path: str | Path) -> None:
    engine = get_engine(database_path)
    SQLModel.metadata.create_all(engine)
    _ensure_job_grade_columns(engine)


def get_session(database_path: str | Path) -> Session:
    engine = get_engine(database_path)
    return Session(engine)
