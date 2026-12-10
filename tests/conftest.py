from __future__ import annotations

import os

import pytest
from sqlmodel import Session, SQLModel, create_engine

# Set once, at collection time -- before any fixture or test runs, and
# still set during session-scoped fixtures, unlike PYTEST_CURRENT_TEST
# (which pytest only sets for the duration of each individual test).
# job_agent.db.get_engine() and job_agent.llm.get_llm_client() both check
# this to refuse touching the real database or constructing a real LLM
# client under tests.
os.environ["JOB_AGENT_TESTING"] = "1"


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
