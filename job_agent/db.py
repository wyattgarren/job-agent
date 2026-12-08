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


def init_db(database_path: str | Path) -> None:
    engine = get_engine(database_path)
    SQLModel.metadata.create_all(engine)


def get_session(database_path: str | Path) -> Session:
    engine = get_engine(database_path)
    return Session(engine)
