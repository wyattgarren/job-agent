"""Rule-based checks for ghost, stale and scam-like postings.

Everything here is plain Python over data the fetchers already have -- no
LLM calls -- and runs before scoring, so a dropped posting also saves its
scoring call.

Background (Dec 2026): the three SmartRecruiters staffing boards added in
PR 4 turned out to be abandoned. SmartRecruiters still marked every posting
"active", but the newest on Ask IT Consulting and Artech was from Sept
2017 (a 2015 "Helpdesk Technician" asked for Windows 7 skills). Nothing
read the posted date, so they looked live.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from job_agent.config import GhostFilterSettings
from job_agent.discover.base import RawJob
from job_agent.models import JobTrack

_WORKDAY_DAYS_AGO_RE = re.compile(r"posted\s+(\d+)\s+days?\s+ago", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def parse_posted_at(value) -> datetime | None:
    """A posting's first-published time as an aware UTC datetime, from
    whatever shape the source gives: an ISO 8601 string (Greenhouse,
    Ashby, SmartRecruiters, USAJobs), epoch milliseconds (Lever), or
    Workday's relative "Posted 5 Days Ago" text. Returns None when the
    value is missing or can't be read -- including Workday's "Posted 30+
    Days Ago", which only says "a month or more". Callers treat None as
    "age unknown" and keep the posting."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value / 1000, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    lowered = text.lower()
    if lowered == "posted today":
        return datetime.now(UTC)
    if lowered == "posted yesterday":
        return datetime.now(UTC) - timedelta(days=1)
    m = _WORKDAY_DAYS_AGO_RE.fullmatch(lowered)
    if m:
        return datetime.now(UTC) - timedelta(days=int(m.group(1)))
    iso = text.replace("Z", "+00:00")
    # USAJobs sends 4-digit fractions ("2026-11-20T00:00:00.0000"), which
    # fromisoformat only accepts on 3.11+ in some forms -- trim to seconds.
    iso = re.sub(r"(T\d{2}:\d{2}:\d{2})\.\d+", r"\1", iso)
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def posting_age_days(job: RawJob, now: datetime) -> int | None:
    if job.posted_at is None:
        return None
    return (now - job.posted_at).days


def is_too_old(job: RawJob, now: datetime, max_age_days: int) -> bool:
    age = posting_age_days(job, now)
    return age is not None and age > max_age_days


def stale_board_reason(raw_jobs: list[RawJob], now: datetime, stale_days: int) -> str | None:
    """Why a whole board looks abandoned, or None if it doesn't. A board
    is stale when it has dated postings and even the newest is older than
    `stale_days`. A board with no dated postings at all is never called
    stale -- there's nothing to go on."""
    dated = [j.posted_at for j in raw_jobs if j.posted_at is not None]
    if not dated:
        return None
    newest = max(dated)
    age = (now - newest).days
    if age <= stale_days:
        return None
    return (
        f"newest of {len(raw_jobs)} postings is {age} days old "
        f"({newest.date().isoformat()})"
    )


def _normalize(text: str) -> str:
    return _NON_ALNUM_RE.sub(" ", (text or "").lower()).strip()


def repost_key(company: str, title: str, description: str) -> str:
    """Same company + same normalized title + same normalized description.
    Staffing boards repost one req many times with a new id each time
    (Artech listed "desktop support" 25 times); only the text is shared."""
    raw = "\x1f".join((_normalize(company), _normalize(title), _normalize(description)))
    return hashlib.sha1(raw.encode()).hexdigest()


def collapse_reposts(jobs: list[RawJob], existing_keys: set[str]) -> tuple[list[RawJob], int]:
    """Keep the newest posting per repost_key, and drop any whose key is
    already in the DB. Postings with an empty description are never
    collapsed -- with no text to compare, the same title alone isn't
    enough to call two postings the same job. Returns (kept, dropped)."""
    def sort_key(job: RawJob):
        return job.posted_at or datetime.min.replace(tzinfo=UTC)

    kept: list[RawJob] = []
    seen = set(existing_keys)
    dropped = 0
    for job in sorted(jobs, key=sort_key, reverse=True):
        if not _normalize(job.description_raw):
            kept.append(job)
            continue
        key = repost_key(job.company, job.title, job.description_raw)
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        kept.append(job)
    # Keep the caller's original order for everything that survived.
    survivors = {id(j) for j in kept}
    return [j for j in jobs if id(j) in survivors], dropped


@dataclass
class RedFlagResult:
    hard: str | None
    soft: list[str]


def _phrase_hits(text_lower: str, phrases: list[str]) -> list[str]:
    return [p for p in phrases if p.lower() in text_lower]


_FREEMAIL_RE = re.compile(
    r"[a-z0-9._%+-]+@(gmail|yahoo|hotmail|outlook|aol|protonmail|icloud)\.com", re.IGNORECASE
)
# "ryan<at>askitc.com", "name [at] domain dot com", "name (at) domain"
_OBFUSCATED_EMAIL_RE = re.compile(r"\w\s*(<at>|\[at\]|\(at\)|\{at\})\s*\w", re.IGNORECASE)
_PAY_RE = re.compile(
    r"\$\s?\d|\b\d{2,3}(,\d{3})?\s?(k|/hr|/hour| per hour|/yr| per year|/year)\b"
    r"|\bsalary\b|\bhourly\b|\bcompensation\b|\bpay rate\b|\bpay range\b",
    re.IGNORECASE,
)


def _word_hits(text_lower: str, phrases: list[str]) -> list[str]:
    """Like _phrase_hits but whole words only, so "1099" never matches
    inside a longer number like a requisition id."""
    return [
        p for p in phrases
        if re.search(rf"(?<![a-z0-9]){re.escape(p.lower())}(?![a-z0-9])", text_lower)
    ]


_COMMISSION_ONLY_PHRASES = ("commission only", "commission-only", "100% commission", "straight commission")


def _sales_hard_flag(text_lower: str, settings: GhostFilterSettings) -> str | None:
    """Sales-track-only drops: pay-to-join/MLM phrases, or commission-only
    pay pitched with get-rich language. Plain commission or OTE wording
    never drops a posting."""
    hits = _word_hits(text_lower, settings.sales_scam_phrases)
    if hits:
        return f"sales scam phrase: {hits[0]!r}"
    commission_only = any(p in text_lower for p in _COMMISSION_ONLY_PHRASES)
    pitch = _word_hits(text_lower, settings.sales_pitch_phrases)
    if commission_only and pitch:
        return f"commission-only pay with {pitch[0]!r} pitch"
    return None


def check_red_flags(job: RawJob, settings: GhostFilterSettings) -> RedFlagResult:
    """Hard flags drop the posting; soft flags keep it but show a warning
    badge on the dashboard. Hard flags are things a real employer never
    asks for (pay for your own equipment, interview over Telegram). A
    personal Gmail-style contact is soft by default, since some small
    employers really do use one. Soft flags are common on stale or
    low-effort staffing posts but also on some real ones."""
    text_lower = f"{job.title}\n{job.description_raw}".lower()

    hard_hits = _phrase_hits(text_lower, settings.scam_phrases)
    if hard_hits:
        return RedFlagResult(hard=f"scam phrase: {hard_hits[0]!r}", soft=[])
    is_sales = job.track == JobTrack.SALES
    if is_sales:
        sales_hard = _sales_hard_flag(text_lower, settings)
        if sales_hard:
            return RedFlagResult(hard=sales_hard, soft=[])
    freemail = _FREEMAIL_RE.search(job.description_raw or "")
    if freemail and settings.reject_freemail_contact:
        return RedFlagResult(hard=f"personal email contact ({freemail.group(1)})", soft=[])

    soft: list[str] = [f"phrase: {p}" for p in _phrase_hits(text_lower, settings.warning_phrases)]
    if is_sales:
        soft += [
            f"phrase: {p}"
            for p in _word_hits(text_lower, settings.sales_warning_phrases)
            if f"phrase: {p}" not in soft
        ]
    if freemail:
        soft.append(f"personal email contact ({freemail.group(1)})")
    if _OBFUSCATED_EMAIL_RE.search(job.description_raw or ""):
        soft.append("obfuscated recruiter email")
    description = (job.description_raw or "").strip()
    if description and len(description) < settings.min_description_chars:
        soft.append("very short description")
    # Missing pay is normal in Georgia (no pay-transparency law), so it
    # only adds to a warning another flag already raised. Federal postings
    # state pay by grade, so they never get it.
    if soft and description and not job.grade_low and not _PAY_RE.search(description):
        soft.append("no pay listed")
    return RedFlagResult(hard=None, soft=soft)
