"""Who you know: match LinkedIn connections to job companies.

LinkedIn's API doesn't give personal apps your connection list, and
scraping or automating LinkedIn breaks its terms (hard rule 4). What
LinkedIn does offer every member is its own data export: Settings ->
Data privacy -> Get a copy of your data -> Connections, which emails a
Connections.csv. This module imports that file into the local database,
tagged with whose network it is ("Me", or "Dad" for a file your dad
exported and chose to share), and matches each connection's company
against job companies.

No network calls and no LLM calls. Matching is a normalized exact match
plus config/company_aliases.yaml, on purpose: a looser fuzzy match would
put "Georgia Power" next to a "Georgia Tech" job, and a wrong "you know
someone here" is worse than a missing one.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from sqlmodel import Session, delete, func, select

from job_agent.config import PROJECT_ROOT
from job_agent.models import Connection, Job, JobState

DEFAULT_ALIASES_PATH = PROJECT_ROOT / "config" / "company_aliases.yaml"

# Words dropped from the end of a company name before matching, so "Cox
# Enterprises, Inc." and "Cox Enterprises" are the same company.
_SUFFIXES = {
    "inc", "incorporated", "llc", "l l c", "llp", "ltd", "limited", "corp",
    "corporation", "co", "company", "plc", "lp", "pc", "pllc", "gmbh", "sa",
    "ag", "na", "us", "usa",
}

# Jobs in these states are "open" for the Network page's job counts.
OPEN_STATES = (
    JobState.DISCOVERED,
    JobState.SCORED,
    JobState.TAILORED,
    JobState.PENDING_APPROVAL,
    JobState.APPROVED,
    JobState.NEEDS_HUMAN,
)


def normalize_company(name: str | None) -> str:
    """Lowercase, drop "(...)", punctuation, a leading "The" and trailing
    Inc/LLC/Corp-style words. "The Home Depot, Inc." -> "home depot"."""
    if not name:
        return ""
    text = re.sub(r"\([^)]*\)", " ", name.lower())
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    words = text.split()
    if words and words[0] == "the":
        words = words[1:]
    while len(words) > 1 and words[-1] in _SUFFIXES:
        words.pop()
    return " ".join(words)


def load_aliases(path: Path = DEFAULT_ALIASES_PATH) -> dict[str, str]:
    """{normalized name: normalized canonical name} from company_aliases.yaml."""
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    aliases: dict[str, str] = {}
    for group in data.get("groups") or []:
        keys = [normalize_company(n) for n in group if normalize_company(n)]
        for key in keys:
            aliases[key] = keys[0]
    return aliases


def company_key(name: str | None, aliases: dict[str, str] | None = None) -> str:
    """The key two company names must share to count as the same employer."""
    key = normalize_company(name)
    return (aliases or {}).get(key, key)


# --- Importing Connections.csv ---------------------------------------------


class ConnectionsFileError(ValueError):
    """The file isn't a LinkedIn Connections.csv."""


def parse_connections_csv(text: str) -> list[dict[str, str]]:
    """Rows of a LinkedIn Connections.csv as dicts.

    LinkedIn puts a few "Notes:" lines above the real header, so this
    skips ahead to the line that starts with "First Name"."""
    lines = text.lstrip("\ufeff").splitlines()
    start = next(
        (i for i, line in enumerate(lines) if line.strip().lower().startswith("first name")),
        None,
    )
    if start is None:
        raise ConnectionsFileError(
            "No 'First Name' header found. Is this the Connections.csv from "
            "LinkedIn's 'Get a copy of your data' export?"
        )
    reader = csv.DictReader(io.StringIO("\n".join(lines[start:])))
    rows = []
    for raw in reader:
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        if not (row.get("first name") or row.get("last name")):
            continue
        rows.append(row)
    return rows


def import_connections(
    session: Session,
    csv_path: Path,
    owner: str,
    aliases: dict[str, str] | None = None,
) -> int:
    """Replace `owner`'s connections with the ones in csv_path. Returns how
    many were imported. Email addresses are never stored."""
    owner = owner.strip()
    if not owner:
        raise ConnectionsFileError("--owner can't be empty.")
    if aliases is None:
        aliases = load_aliases()
    rows = parse_connections_csv(Path(csv_path).read_text(encoding="utf-8-sig"))
    session.exec(delete(Connection).where(Connection.owner == owner))
    for row in rows:
        company = row.get("company", "")
        session.add(
            Connection(
                owner=owner,
                first_name=row.get("first name", ""),
                last_name=row.get("last name", ""),
                company=company,
                company_key=company_key(company, aliases),
                position=row.get("position", ""),
                profile_url=row.get("url", ""),
                connected_on=row.get("connected on", ""),
            )
        )
    session.commit()
    return len(rows)


def remove_owner(session: Session, owner: str) -> int:
    """Delete one person's imported network. Returns rows removed."""
    count = session.exec(
        select(func.count()).select_from(Connection).where(Connection.owner == owner)
    ).one()
    session.exec(delete(Connection).where(Connection.owner == owner))
    session.commit()
    return count


def owner_counts(session: Session) -> list[tuple[str, int]]:
    """[(owner, connections)] for every imported network."""
    return list(
        session.exec(
            select(Connection.owner, func.count()).group_by(Connection.owner).order_by(Connection.owner)
        ).all()
    )


# --- Matching --------------------------------------------------------------


def connections_by_key(session: Session) -> dict[str, list[Connection]]:
    """Every connection with a company, grouped by company_key. One query;
    a few thousand rows is nothing for SQLite."""
    grouped: dict[str, list[Connection]] = {}
    for conn in session.exec(select(Connection).where(Connection.company_key != "")).all():
        grouped.setdefault(conn.company_key, []).append(conn)
    for conns in grouped.values():
        conns.sort(key=lambda c: (c.owner != "Me", c.owner, c.full_name))
    return grouped


def network_hits(
    session: Session, jobs: list[Job], aliases: dict[str, str] | None = None
) -> dict[int, list[Connection]]:
    """{job.id: connections at that job's company} for the jobs that have any."""
    if aliases is None:
        aliases = load_aliases()
    grouped = connections_by_key(session)
    if not grouped:
        return {}
    hits = {}
    for job in jobs:
        conns = grouped.get(company_key(job.company, aliases))
        if conns:
            hits[job.id] = conns
    return hits


def connections_for_job(
    session: Session, job: Job, aliases: dict[str, str] | None = None
) -> list[Connection]:
    if aliases is None:
        aliases = load_aliases()
    key = company_key(job.company, aliases)
    if not key:
        return []
    conns = session.exec(select(Connection).where(Connection.company_key == key)).all()
    return sorted(conns, key=lambda c: (c.owner != "Me", c.owner, c.full_name))


@dataclass
class NetworkCompany:
    """One row of the Network page."""

    name: str
    key: str
    connections: list[Connection] = field(default_factory=list)
    open_jobs: int = 0
    is_source: bool = False

    @property
    def owners(self) -> list[str]:
        return sorted({c.owner for c in self.connections}, key=lambda o: (o != "Me", o))


def network_companies(
    session: Session,
    source_names: list[str],
    aliases: dict[str, str] | None = None,
) -> list[NetworkCompany]:
    """Every company someone in an imported network works at, with how
    many open jobs job-agent has there and whether it's already a job
    source. Companies with more connections come first."""
    if aliases is None:
        aliases = load_aliases()
    source_keys = {company_key(n, aliases) for n in source_names}
    # Show a company the way job-agent already names it (its source or job
    # company), so a TSYS connection shows up as "Global Payments".
    known_names = {company_key(n, aliases): n for n in source_names}

    open_by_key: dict[str, int] = {}
    for company in session.exec(select(Job.company).where(Job.state.in_(OPEN_STATES))).all():
        key = company_key(company, aliases)
        open_by_key[key] = open_by_key.get(key, 0) + 1
        known_names.setdefault(key, company)
    # Jobs already come from a company with open jobs even when it isn't
    # its own entry in sources.yaml (a USAJobs agency, say).
    source_keys |= set(open_by_key)

    rows = []
    for key, conns in connections_by_key(session).items():
        rows.append(
            NetworkCompany(
                name=known_names.get(key) or _display_name(conns),
                key=key,
                connections=conns,
                open_jobs=open_by_key.get(key, 0),
                is_source=key in source_keys,
            )
        )
    rows.sort(key=lambda r: (-r.open_jobs, -len(r.connections), r.name.lower()))
    return rows


def _display_name(conns: list[Connection]) -> str:
    """The spelling most connections at a company use."""
    counts: dict[str, int] = {}
    for c in conns:
        counts[c.company] = counts.get(c.company, 0) + 1
    return max(counts, key=lambda name: (counts[name], -len(name)))
