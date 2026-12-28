"""Skill-gaps report: across jobs rejected as out of reach (a hard blocker
or a score below stretch_threshold), which certifications, skills and
years of experience come up most -- i.e. what to learn or earn next.

No LLM calls happen here. Requirements come from, in order of trust:
  1. ScoreDetail -- the scoring call's own structured output, saved since
     this report was added (required certs, missing required skills,
     required years).
  2. For jobs rejected before that: the blocker text in Job.score_reason
     ("requires certification(s) not held: ...", "requires 5+ years").
  3. Also for those older jobs: a keyword scan of the saved description
     using config/skill_aliases.yaml's phrases. This can't tell "required"
     from "preferred", so every row reports how many of its jobs came only
     from a scan.
Near-duplicates are folded together through config/skill_aliases.yaml,
and anything already in the master resume (earned certs, skills, bullets)
is left out. So is anything that isn't a technology skill, cert or kind
of tech experience (a driver's license, a clearance, a degree, soft
skills...): see is_technical() and the alias file's tech_terms/non_tech
lists. Those are counted in GapReport.left_out so nothing vanishes
silently. The report covers IT and AI-track jobs: Wyatt doesn't want
skill gaps for sales jobs, so those are never counted. The controls and networks
trial's jobs only count when that track is picked, so PLC and wiring
requirements don't distort the IT ranking.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from sqlmodel import Session, select

from job_agent.config import PROJECT_ROOT
from job_agent.models import Job, JobState, JobTrack, ScoreDetail

DEFAULT_ALIASES_PATH = PROJECT_ROOT / "config" / "skill_aliases.yaml"

CERT = "certification"
SKILL = "skill"
YEARS = "years"

# Rejection reasons that mean "out of reach" -- set by score.py. A company
# cap demotion or a manual dashboard reject keeps the plain LLM reason, so
# those jobs are (correctly) not counted.
_OUT_OF_REACH_PREFIXES = ("Blocked:", "Rejected: score")

_BLOCKER_CERTS_RE = re.compile(r"requires certification\(s\) not held: (.+)$")
_BLOCKER_YEARS_RE = re.compile(r"requires (\d+)\+ years of experience")

# Filler that makes the same skill look different: "experience with
# Active Directory" vs "Active Directory".
_LEADING_FILLER_RE = re.compile(
    r"^(?:(?:hands[- ]on|working|strong|solid|demonstrated|proven)\s+)?"
    r"(?:experience|knowledge|proficiency|familiarity|expertise|understanding)\s+"
    r"(?:with|in|of|using)\s+"
)
_TRAILING_FILLER_RE = re.compile(r"\s+(?:experience|skills|knowledge)$")


def normalize_text(text: str) -> str:
    """Lowercase; keep the characters cert names use (+ # / . ' -); turn
    everything else into single spaces."""
    text = text.lower().replace("’", "'")
    text = re.sub(r"[^a-z0-9+#/.'\- ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip(" .")


def _contains_phrase(normalized_text: str, phrase: str) -> bool:
    pattern = rf"(?<![a-z0-9]){re.escape(normalize_text(phrase))}(?![a-z0-9+])"
    return re.search(pattern, normalized_text) is not None


@dataclass
class AliasEntry:
    name: str
    phrases: list[str]
    keywords: list[str] = field(default_factory=list)


@dataclass
class Aliases:
    certifications: list[AliasEntry]
    skills: list[AliasEntry]
    ignore: list[str] = field(default_factory=list)
    tech_terms: list[str] = field(default_factory=list)
    non_tech: list[str] = field(default_factory=list)

    def entries(self, kind: str) -> list[AliasEntry]:
        return self.certifications if kind == CERT else self.skills


def load_aliases(path: Path = DEFAULT_ALIASES_PATH) -> Aliases:
    data = yaml.safe_load(path.read_text()) if path.exists() else None
    data = data or {}

    def _entries(key: str) -> list[AliasEntry]:
        return [
            AliasEntry(
                name=e["name"],
                phrases=list(e.get("phrases") or []),
                keywords=list(e.get("keywords") or []),
            )
            for e in data.get(key) or []
        ]

    return Aliases(
        certifications=_entries("certifications"),
        skills=_entries("skills"),
        ignore=list(data.get("ignore") or []),
        tech_terms=list(data.get("tech_terms") or []),
        non_tech=list(data.get("non_tech") or []),
    )


def is_ignored(raw: str, aliases: Aliases) -> bool:
    """True for requirements the alias file says are already met (GPA,
    academic honors) -- never reported as a gap."""
    normalized = normalize_text(raw)
    return any(_contains_phrase(normalized, phrase) for phrase in aliases.ignore)


def is_technical(raw: str, kind: str, aliases: Aliases) -> bool:
    """True when a requirement is about technology: a tech cert, tool,
    platform or kind of IT experience. Rule-based, no LLM call:
      1. Anything an alias entry recognizes is tech (that list is curated).
      2. Anything naming a non_tech phrase (license, clearance, degree,
         soft skill, physical demand...) is not.
      3. Otherwise it's tech only if it names one of the tech_terms.
    Unrecognized requirements are left out (and counted in
    GapReport.left_out), so add a word to tech_terms when a real tech
    requirement lands there."""
    normalized = normalize_text(raw)
    for entry in aliases.entries(kind):
        words = entry.phrases + (entry.keywords if kind == CERT else [])
        if any(_contains_phrase(normalized, w) for w in words):
            return True
    if any(_contains_phrase(normalized, p) for p in aliases.non_tech):
        return False
    return any(_contains_phrase(normalized, t) for t in aliases.tech_terms)


def canonicalize(raw: str, kind: str, aliases: Aliases) -> str:
    """Map one extracted requirement name to the name the report groups by."""
    normalized = normalize_text(raw)
    for entry in aliases.entries(kind):
        words = entry.phrases + (entry.keywords if kind == CERT else [])
        if any(_contains_phrase(normalized, w) for w in words):
            return entry.name

    cleaned = raw.strip().strip(".")
    if kind == SKILL:
        lowered = _LEADING_FILLER_RE.sub("", cleaned.lower())
        lowered = _TRAILING_FILLER_RE.sub("", lowered)
        # Keep the original capitalization of whatever's left.
        start = cleaned.lower().find(lowered)
        cleaned = cleaned[start : start + len(lowered)] if start >= 0 else lowered
    return cleaned[:1].upper() + cleaned[1:]


def scan_description(description: str, kind: str, aliases: Aliases) -> list[str]:
    """Alias entries whose (specific) phrases appear in a job description.
    Keywords are never used here -- "aws" in a description doesn't mean an
    AWS cert is wanted."""
    normalized = normalize_text(description)
    return [
        entry.name
        for entry in aliases.entries(kind)
        if any(_contains_phrase(normalized, p) for p in entry.phrases)
    ]


@dataclass
class HeldQualifications:
    """What the master resume already covers, as canonical names plus the
    normalized resume text for anything the alias file doesn't know."""

    cert_names: set[str]
    skill_names: set[str]
    resume_text: str

    def holds(self, kind: str, canonical_name: str) -> bool:
        if kind == CERT:
            return (
                canonical_name in self.cert_names
                or normalize_text(canonical_name) in self.cert_names
            )
        if canonical_name in self.skill_names:
            return True
        return _contains_phrase(self.resume_text, canonical_name)


def held_qualifications(master_resume: dict, aliases: Aliases) -> HeldQualifications:
    earned = [
        c.get("name") or ""
        for c in master_resume.get("certifications", []) or []
        if c.get("status") == "earned"
    ]
    cert_names = {canonicalize(name, CERT, aliases) for name in earned}
    cert_names |= {normalize_text(name) for name in earned}

    # Coursework/in-progress certs aren't held, so they stay out of the
    # text used for skill matching too.
    chunks: list[str] = [master_resume.get("summary") or ""]
    chunks += [s.get("name") or "" for s in master_resume.get("skills", []) or []]
    for exp in master_resume.get("experience", []) or []:
        chunks.append(exp.get("title") or "")
        chunks += exp.get("bullets", []) or []
    for proj in master_resume.get("projects", []) or []:
        chunks.append(proj.get("name") or "")
        chunks += proj.get("bullets", []) or []
    resume_text = normalize_text(" ".join(chunks))

    skill_names = {
        entry.name
        for entry in aliases.skills
        if any(_contains_phrase(resume_text, p) for p in entry.phrases)
    }
    return HeldQualifications(
        cert_names=cert_names, skill_names=skill_names, resume_text=resume_text
    )


@dataclass
class Requirement:
    kind: str
    raw: str
    from_scan: bool = False


def _years_label(years: int) -> str:
    return f"{years}+ years required"


def requirements_for_job(
    job: Job, detail: ScoreDetail | None, aliases: Aliases
) -> list[Requirement]:
    """Every requirement this job states, before folding or held-filtering."""
    if detail is not None:
        parsed = json.loads(detail.details_json or "{}")
        reqs = [Requirement(CERT, c) for c in parsed.get("required_certifications") or []]
        reqs += [Requirement(SKILL, s) for s in parsed.get("missing_required_skills") or []]
        years = parsed.get("required_min_years_experience")
        if years:
            reqs.append(Requirement(YEARS, _years_label(int(years))))
        return reqs

    # Scored before ScoreDetail existed: recover what we can for free.
    reqs: list[Requirement] = []
    reason = job.score_reason or ""
    certs_match = _BLOCKER_CERTS_RE.search(reason)
    if certs_match:
        reqs += [Requirement(CERT, c.strip()) for c in certs_match.group(1).split(",") if c.strip()]
    years_match = _BLOCKER_YEARS_RE.search(reason)
    if years_match:
        reqs.append(Requirement(YEARS, _years_label(int(years_match.group(1)))))

    description = job.description_raw or ""
    reqs += [
        Requirement(CERT, name, from_scan=True)
        for name in scan_description(description, CERT, aliases)
    ]
    reqs += [
        Requirement(SKILL, name, from_scan=True)
        for name in scan_description(description, SKILL, aliases)
    ]
    return reqs


@dataclass
class GapRow:
    kind: str
    name: str
    count: int = 0
    scan_only_count: int = 0
    variants: set[str] = field(default_factory=set)
    jobs: list[Job] = field(default_factory=list)

    @property
    def sorted_variants(self) -> list[str]:
        return sorted(self.variants, key=str.lower)

    def percent_of(self, total: int) -> int:
        return round(100 * self.count / total) if total else 0


@dataclass
class GapReport:
    total_jobs: int
    jobs_with_details: int
    rows: list[GapRow]
    # Requirements dropped as not technology-related: name -> job count.
    left_out: dict[str, int] = field(default_factory=dict)

    @property
    def sorted_left_out(self) -> list[tuple[str, int]]:
        return sorted(self.left_out.items(), key=lambda kv: (-kv[1], kv[0].lower()))

    def by_kind(self, kind: str) -> list[GapRow]:
        return [r for r in self.rows if r.kind == kind]


def out_of_reach_jobs(
    session: Session, days: int | None = None, track: JobTrack | None = None
) -> list[Job]:
    # Sales jobs are deliberately left out of the report, and OT jobs
    # are left out unless asked for.
    query = select(Job).where(Job.state == JobState.REJECTED, Job.track != JobTrack.SALES)
    if track is None:
        query = query.where(Job.track != JobTrack.OT)
    else:
        query = query.where(Job.track == track)
    if days is not None:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        query = query.where(Job.discovered_at >= cutoff)
    jobs = session.exec(query).all()
    return [j for j in jobs if (j.score_reason or "").startswith(_OUT_OF_REACH_PREFIXES)]


def build_gap_report(
    session: Session,
    master_resume: dict,
    aliases: Aliases | None = None,
    days: int | None = None,
    track: JobTrack | None = None,
) -> GapReport:
    aliases = aliases or load_aliases()
    held = held_qualifications(master_resume, aliases)
    jobs = out_of_reach_jobs(session, days, track)

    job_ids = [j.id for j in jobs]
    details = (
        {
            d.job_id: d
            for d in session.exec(select(ScoreDetail).where(ScoreDetail.job_id.in_(job_ids))).all()
        }
        if job_ids
        else {}
    )

    rows: dict[tuple[str, str], GapRow] = {}
    left_out: dict[str, int] = {}
    for job in jobs:
        left_out_in_job: set[str] = set()
        # One job counts once per requirement, however many times it (or
        # the blocker text and a scan together) names it.
        seen_in_job: dict[tuple[str, str], bool] = {}
        for req in requirements_for_job(job, details.get(job.id), aliases):
            if req.kind != YEARS and is_ignored(req.raw, aliases):
                continue
            if req.kind != YEARS and not is_technical(req.raw, req.kind, aliases):
                left_out_in_job.add(req.raw.strip().strip("."))
                continue
            name = req.raw if req.kind == YEARS else canonicalize(req.raw, req.kind, aliases)
            if req.kind != YEARS and held.holds(req.kind, name):
                continue
            key = (req.kind, name.lower())
            row = rows.setdefault(key, GapRow(kind=req.kind, name=name))
            if not req.from_scan:
                row.variants.add(req.raw.strip())
            # A non-scan source for the same requirement wins over a scan.
            seen_in_job[key] = seen_in_job.get(key, False) or not req.from_scan

        for key, confirmed in seen_in_job.items():
            row = rows[key]
            row.count += 1
            row.jobs.append(job)
            if not confirmed:
                row.scan_only_count += 1
        for raw in left_out_in_job:
            left_out[raw] = left_out.get(raw, 0) + 1

    ranked = sorted(rows.values(), key=lambda r: (-r.count, r.name.lower()))
    for row in ranked:
        row.variants.discard(row.name)
    return GapReport(
        total_jobs=len(jobs), jobs_with_details=len(details), rows=ranked, left_out=left_out
    )


def format_gap_report(report: GapReport, limit: int = 15) -> str:
    """Plain-text version for the CLI."""
    if report.total_jobs == 0:
        return "No out-of-reach rejections yet -- nothing to rank."

    lines = [
        f"Skill gaps across {report.total_jobs} job(s) rejected as out of reach "
        f"({report.jobs_with_details} with full scoring details, the rest from "
        f"blocker text + a description scan).",
    ]
    sections = [
        (CERT, "Certifications"),
        (SKILL, "Skills & experience"),
        (YEARS, "Years of experience required"),
    ]
    for kind, title in sections:
        rows = report.by_kind(kind)[:limit]
        lines += ["", title]
        if not rows:
            lines.append("  (none)")
            continue
        for i, row in enumerate(rows, start=1):
            note = f"  [{row.scan_only_count} from description scan]" if row.scan_only_count else ""
            lines.append(
                f"  {i:>2}. {row.name} -- {row.count} job(s), "
                f"{row.percent_of(report.total_jobs)}%{note}"
            )
            if row.variants:
                lines.append(f"      also written as: {', '.join(row.sorted_variants)}")
    if report.left_out:
        names = ", ".join(f"{name} ({n})" for name, n in report.sorted_left_out)
        lines += [
            "",
            f"Left out as not technology-related: {names}",
            "  (add a word to tech_terms in config/skill_aliases.yaml if one of these belongs)",
        ]
    return "\n".join(lines)
