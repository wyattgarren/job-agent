from __future__ import annotations

from pathlib import Path

from sqlmodel import Session, SQLModel, create_engine

from job_agent import models  # noqa: F401  (registers tables with SQLModel metadata)


def get_engine(database_path: str | Path):
    return create_engine(f"sqlite:///{database_path}")


def init_db(database_path: str | Path) -> None:
    engine = get_engine(database_path)
    SQLModel.metadata.create_all(engine)


def get_session(database_path: str | Path) -> Session:
    engine = get_engine(database_path)
    return Session(engine)
