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
from urllib.parse import urlencode

import yaml
from sqlmodel import Session, delete, func, select

from job_agent.config import PROJECT_ROOT
from job_agent.models import Connection, Job, JobState, OutcomeKind
from job_agent.outcomes import events_by_job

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


def connections_by_key(
    session: Session, aliases: dict[str, str] | None = None
) -> dict[str, list[Connection]]:
    """Every connection with a company, grouped by company_key. One query;
    a few thousand rows is nothing for SQLite.

    Aliases are applied again here, on top of the key stored at import, so
    a group added to company_aliases.yaml works without re-importing."""
    if aliases is None:
        aliases = load_aliases()
    grouped: dict[str, list[Connection]] = {}
    for conn in session.exec(select(Connection).where(Connection.company_key != "")).all():
        key = aliases.get(conn.company_key, conn.company_key)
        grouped.setdefault(key, []).append(conn)
    for conns in grouped.values():
        conns.sort(key=lambda c: (c.owner != "Me", c.owner, c.full_name))
    return grouped


def network_hits(
    session: Session, jobs: list[Job], aliases: dict[str, str] | None = None
) -> dict[int, list[Connection]]:
    """{job.id: connections at that job's company} for the jobs that have any."""
    if aliases is None:
        aliases = load_aliases()
    grouped = connections_by_key(session, aliases)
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
    return connections_by_key(session, aliases).get(key, []) if key else []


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
    for key, conns in connections_by_key(session, aliases).items():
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


# --- People to talk to -------------------------------------------------------

# What a connection's job title says about how they could help, checked in
# this order: a "Technical Recruiter" is a recruiter, and "Software Sales"
# is sales. Plain rules on purpose, no LLM call. Two traps they avoid: "IT"
# is matched in capitals only (or "it" would hit), and words like "talent",
# "network" and "recruitment" need a job word next to them, or an "On-Air
# Talent" intern and a fraternity's "Recruitment Officer" would be tagged.
KIND_LABELS = {"recruiter": "Recruiter", "sales": "Sales", "it": "IT"}
_KIND_PATTERNS = {
    "recruiter": re.compile(
        r"\b(recruiter|recruiting|talent (acquisition|partner|sourcer)|staffing|human resources|"
        r"recruitment (specialist|consultant|coordinator|manager|partner))\b",
        re.IGNORECASE,
    ),
    # Not "sales associate": in most networks that's a store job.
    "sales": re.compile(
        r"\b(sales(?! associate)|account (executive|manager)|business development|sdr|bdr)\b",
        re.IGNORECASE,
    ),
    "it": re.compile(
        r"\b(?-i:IT)\b|\b(information (technology|systems|security)|(help|service) ?desk|desktop support|"
        r"technical support|cyber ?security|"
        r"(systems?|network|cloud|security|data|software|devops) (administrator|admin|engineer|analyst|"
        r"technician|architect|developer|specialist|manager|support)|"
        r"(software|web|full[- ]stack|front[- ]end|back[- ]end) developer|cio|ciso|cto)\b",
        re.IGNORECASE,
    ),
}


def contact_kind(position: str | None) -> str | None:
    """"recruiter", "sales", "it", or None when the title doesn't say."""
    for kind, pattern in _KIND_PATTERNS.items():
        if pattern.search(position or ""):
            return kind
    return None


@dataclass
class AppliedCompany:
    """A company with an application still in play, and who you know there."""

    name: str
    key: str
    jobs: list[Job] = field(default_factory=list)
    connections: list[Connection] = field(default_factory=list)


def applied_companies(
    session: Session, aliases: dict[str, str] | None = None
) -> list[AppliedCompany]:
    """Companies you've applied to, the ones where you know someone first.
    An application the employer already turned down is left out."""
    if aliases is None:
        aliases = load_aliases()
    jobs = session.exec(
        select(Job).where(Job.state == JobState.APPLIED).order_by(Job.id.desc())
    ).all()
    events = events_by_job(session, [job.id for job in jobs])
    grouped = connections_by_key(session, aliases)
    rows: dict[str, AppliedCompany] = {}
    for job in jobs:
        outcomes = [e.kind for e in events[job.id] if e.kind != OutcomeKind.FOLLOWED_UP]
        if outcomes and outcomes[-1] == OutcomeKind.EMPLOYER_REJECTED:
            continue
        key = company_key(job.company, aliases)
        row = rows.setdefault(
            key, AppliedCompany(name=job.company, key=key, connections=grouped.get(key, []))
        )
        row.jobs.append(job)
    return sorted(rows.values(), key=lambda r: (not r.connections, r.name.lower()))


@dataclass
class Person:
    """One row of "People to talk to"."""

    connection: Connection
    kind: str | None
    applied_jobs: int = 0
    open_jobs: int = 0

    @property
    def kind_label(self) -> str | None:
        return KIND_LABELS.get(self.kind)


def people_to_talk_to(
    companies: list[NetworkCompany], applied: list[AppliedCompany]
) -> list[Person]:
    """Connections worth a message: anyone at a company you applied to or
    that has an open job, plus anyone whose title is IT, recruiting or
    sales. In that order, so the person who can help most is on top."""
    applied_jobs = {row.key: len(row.jobs) for row in applied}
    people = []
    for company in companies:
        for conn in company.connections:
            person = Person(
                connection=conn,
                kind=contact_kind(conn.position),
                applied_jobs=applied_jobs.get(company.key, 0),
                open_jobs=company.open_jobs,
            )
            if person.kind or person.applied_jobs or person.open_jobs:
                people.append(person)
    kind_order = {"it": 0, "recruiter": 1, "sales": 2, None: 3}
    people.sort(
        key=lambda p: (
            not p.applied_jobs, not p.open_jobs, kind_order[p.kind], p.connection.full_name
        )
    )
    return people


def linkedin_people_search_url(company: str, school: str) -> str:
    """A LinkedIn people search for you to open yourself. job-agent only
    builds the link: it never requests LinkedIn (hard rule 4)."""
    # "State of Georgia (Team Georgia Careers)" -> "State of Georgia"
    company = re.sub(r"\s*\([^)]*\)", "", company).strip()
    query = urlencode({"keywords": f"{company} {school}".strip()})
    return f"https://www.linkedin.com/search/results/people/?{query}"
