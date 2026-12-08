from __future__ import annotations

from job_agent.db import get_session, init_db
from job_agent.models import ATSType, Job, JobState


def test_two_connections_can_write_without_database_locked_error(tmp_path):
    # Must be a real file -- WAL mode (and the "database is locked"
    # failure mode it fixes) doesn't meaningfully apply to :memory:.
    db_path = tmp_path / "concurrency_test.db"
    init_db(db_path)

    session_a = get_session(db_path)
    session_b = get_session(db_path)
    try:
        session_a.add(
            Job(
                ats_type=ATSType.GREENHOUSE, company="Acme", title="Role A",
                url="https://x/a", state=JobState.DISCOVERED,
            )
        )
        session_a.commit()

        # A second, independent connection writes while the first is
        # still open -- this is exactly the dashboard-process +
        # scheduled-run-process situation. Without WAL + busy_timeout
        # this can raise sqlite3.OperationalError("database is locked").
        session_b.add(
            Job(
                ats_type=ATSType.GREENHOUSE, company="Acme", title="Role B",
                url="https://x/b", state=JobState.DISCOVERED,
            )
        )
        session_b.commit()

        session_a.add(
            Job(
                ats_type=ATSType.GREENHOUSE, company="Acme", title="Role C",
                url="https://x/c", state=JobState.DISCOVERED,
            )
        )
        session_a.commit()
    finally:
        session_a.close()
        session_b.close()

    with get_session(db_path) as verify_session:
        from sqlmodel import select

        jobs = verify_session.exec(select(Job)).all()
        assert len(jobs) == 3


def test_journal_mode_is_wal(tmp_path):
    db_path = tmp_path / "wal_test.db"
    init_db(db_path)

    with get_session(db_path) as session:
        mode = session.connection().exec_driver_sql("PRAGMA journal_mode").scalar()
        assert mode.lower() == "wal"
