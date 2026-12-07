from __future__ import annotations

from collections.abc import Generator

from sqlmodel import Session

from job_agent.config import Settings, get_settings
from job_agent.db import get_session


def settings_dependency() -> Settings:
    return get_settings()


def session_dependency() -> Generator[Session, None, None]:
    settings = get_settings()
    with get_session(settings.database_path) as session:
        yield session
