"""The outreach tracker: who you've messaged, who replied, who referred you.

Everything is recorded by hand on the dashboard. job-agent never sends a
message or checks LinkedIn, and there are no LLM calls.

Rows are matched to people by contact_key (their profile link), never by
Connection.id: re-importing a Connections.csv deletes and re-adds every
connection, so an id can come back as a different person.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlmodel import Session, select

from job_agent.models import Connection, Outreach, OutreachStatus, utcnow

# Dropdown / badge text, in the order things usually happen.
OUTREACH_LABELS: dict[OutreachStatus, str] = {
    OutreachStatus.TO_CONTACT: "To contact",
    OutreachStatus.MESSAGED: "Messaged",
    OutreachStatus.REPLIED: "Replied",
    OutreachStatus.REFERRED: "Referred me",
    OutreachStatus.NO_REPLY: "No reply",
}

NOTE_MAX = 500


def contact_key(conn: Connection) -> str:
    """The same for one person across re-imports, and across two people's
    networks. Falls back to name + company when the export has no web link."""
    url = conn.profile_url.strip().lower().split("?")[0].rstrip("/")
    if url.startswith("https://"):
        return url
    return f"{conn.full_name.lower()}|{conn.company_key}"


@dataclass
class OutreachRow:
    outreach: Outreach
    due: bool

    @property
    def label(self) -> str:
        return OUTREACH_LABELS[self.outreach.status]


def get_outreach(session: Session, key: str) -> Outreach | None:
    return session.exec(select(Outreach).where(Outreach.contact_key == key)).first()


def outreach_by_key(session: Session) -> dict[str, Outreach]:
    return {row.contact_key: row for row in session.exec(select(Outreach)).all()}


def start_tracking(session: Session, key: str) -> Outreach | None:
    """Add one connection to the tracker as "To contact". Already tracked:
    left as it is. None if no connection has that key."""
    existing = get_outreach(session, key)
    if existing is not None:
        return existing
    conn = next((c for c in session.exec(select(Connection)).all() if contact_key(c) == key), None)
    if conn is None:
        return None
    # Name, position and company are copied so your notes still make sense
    # if this person is missing from a later import.
    row = Outreach(
        contact_key=key,
        name=conn.full_name,
        position=conn.position,
        company=conn.company,
        profile_url=conn.profile_url,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def update_outreach(
    session: Session,
    row: Outreach,
    status: OutreachStatus,
    note: str,
    follow_up_on: date | None,
    today: date,
    follow_up_days: int,
) -> Outreach:
    """Save the row's form. A new status with the date left alone resets
    the reminder: Messaged sets one follow_up_days out, anything else
    clears it, since the old one was about the last step. A date you pick
    yourself always wins, and so does clearing it later."""
    if status != row.status and follow_up_on == row.follow_up_on:
        messaged = status == OutreachStatus.MESSAGED
        follow_up_on = today + timedelta(days=follow_up_days) if messaged else None
    row.status = status
    row.note = " ".join(note.split())[:NOTE_MAX]
    row.follow_up_on = follow_up_on
    row.updated_at = utcnow()
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def stop_tracking(session: Session, row: Outreach) -> None:
    session.delete(row)
    session.commit()


def outreach_rows(session: Session, today: date) -> list[OutreachRow]:
    """Everyone tracked: follow-ups that are due first, then by date, then
    the ones with no date."""
    rows = [
        OutreachRow(outreach=o, due=o.follow_up_on is not None and o.follow_up_on <= today)
        for o in session.exec(select(Outreach)).all()
    ]
    rows.sort(key=lambda r: (r.outreach.follow_up_on or date.max, r.outreach.name.lower()))
    return rows
