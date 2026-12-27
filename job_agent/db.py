from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

from job_agent import models  # noqa: F401  (registers tables with SQLModel metadata)
from job_agent.config import PROJECT_ROOT

_REAL_DB_PATH = (PROJECT_ROOT / "job_agent.db").resolve()
_REAL_DATA_DIR = (PROJECT_ROOT / "data").resolve()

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


def _check_not_real_db_under_tests(database_path: str | Path) -> None:
    # JOB_AGENT_TESTING is set once, at collection time, by tests/conftest.py
    # -- a test that forgets to override settings.paths.database to a
    # tmp_path must fail loudly here, not silently read/write real data.
    if not os.environ.get("JOB_AGENT_TESTING"):
        return
    resolved = Path(database_path).resolve()
    if resolved == _REAL_DB_PATH or resolved == _REAL_DATA_DIR or _REAL_DATA_DIR in resolved.parents:
        raise RuntimeError(
            f"Refusing to open {resolved} under tests -- override settings.paths.database "
            "to a tmp_path instead."
        )


def get_engine(database_path: str | Path):
    _check_not_real_db_under_tests(database_path)
    engine = create_engine(f"sqlite:///{database_path}")
    event.listen(engine, "connect", _set_sqlite_pragmas)
    return engine


def _ensure_job_grade_columns(engine) -> None:
    # create_all only ever adds brand-new tables, never columns to an
    # existing one -- an existing job_agent.db from before low_grade/
    # high_grade/degenerate_score_count existed needs this to actually
    # gain them.
    with engine.connect() as conn:
        existing = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(job)")}
        for column in ("low_grade", "high_grade", "pay_plan"):
            if column not in existing:
                conn.exec_driver_sql(f"ALTER TABLE job ADD COLUMN {column} TEXT")
        if "posted_at" not in existing:
            conn.exec_driver_sql("ALTER TABLE job ADD COLUMN posted_at DATETIME")
        if "liveness_checked_at" not in existing:
            conn.exec_driver_sql("ALTER TABLE job ADD COLUMN liveness_checked_at DATETIME")
        if "ghost_flags" not in existing:
            conn.exec_driver_sql("ALTER TABLE job ADD COLUMN ghost_flags TEXT DEFAULT '[]'")
        if "degenerate_score_count" not in existing:
            conn.exec_driver_sql(
                "ALTER TABLE job ADD COLUMN degenerate_score_count INTEGER DEFAULT 0"
            )
        if "track" not in existing:
            conn.exec_driver_sql("ALTER TABLE job ADD COLUMN track VARCHAR(5) DEFAULT 'IT' NOT NULL")
            conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_job_track ON job (track)")
        if "workplace" not in existing:
            conn.exec_driver_sql("ALTER TABLE job ADD COLUMN workplace TEXT")
        if "pay_structure" not in existing:
            conn.exec_driver_sql("ALTER TABLE job ADD COLUMN pay_structure TEXT")
        conn.commit()


def init_db(database_path: str | Path) -> None:
    engine = get_engine(database_path)
    SQLModel.metadata.create_all(engine)
    _ensure_job_grade_columns(engine)


def get_session(database_path: str | Path) -> Session:
    engine = get_engine(database_path)
    return Session(engine)
