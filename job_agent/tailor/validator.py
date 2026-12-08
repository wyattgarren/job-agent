from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9+/#.\-]*")
_NUMBER_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?%?|\d+(?:\.\d+)?%?")
_CAP_TERM_RE = re.compile(r"[A-Z][a-zA-Z0-9+/#.\-]{1,}")

_MONTH_NAMES = {
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
}

# Generic cover-letter boilerplate -- greetings/sign-offs are not resume
# facts, so they shouldn't trip the fabrication check.
_COVER_LETTER_BOILERPLATE = {
    "dear", "hiring", "team", "manager", "sincerely", "regards", "best",
    "hello", "greetings", "sir", "madam", "recruiter", "recruiting",
}

# Generic resume vocabulary -- describing a real fact (e.g. "a 3.35 GPA")
# with one of these words isn't introducing a new entity.
_GENERIC_RESUME_TERMS = {"gpa"}

# Capitalized words that are common sentence-starters/action verbs, not
# proper nouns -- excluding these keeps the capitalized-term check from
# flagging every bullet's leading verb as a fabrication candidate.
_COMMON_CAPITALIZED_WORDS = {
    "the", "a", "an", "this", "that", "these", "those", "i", "we", "it",
    "managed", "led", "built", "developed", "created", "designed",
    "implemented", "supported", "maintained", "administered", "resolved",
    "collaborated", "improved", "reduced", "increased", "automated",
    "assisted", "configured", "deployed", "monitored", "trained",
    "documented", "diagnosed", "troubleshot", "coordinated", "provided",
    *_MONTH_NAMES,
    *_COVER_LETTER_BOILERPLATE,
    *_GENERIC_RESUME_TERMS,
}


@dataclass
class FlagItem:
    category: str
    token: str
    field: str


@dataclass
class ValidationReport:
    passed: bool
    flags: list[FlagItem] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "flags": [vars(f) for f in self.flags],
        }


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def _master_corpus_text(master: dict) -> str:
    contact = master.get("contact", {}) or {}
    chunks: list[str] = [master.get("summary", "") or "", contact.get("name") or ""]
    chunks += master.get("skills", []) or []
    chunks += [c.get("name") or "" for c in (master.get("certifications", []) or [])]
    for edu in master.get("education", []) or []:
        chunks += [
            edu.get("institution") or "",
            edu.get("degree") or "",
            edu.get("field") or "",
            edu.get("grad_date") or "",
            str(edu.get("gpa") or ""),
        ]
    for exp in master.get("experience", []) or []:
        chunks += [
            exp.get("company") or "",
            exp.get("title") or "",
            exp.get("location") or "",
            exp.get("start_date") or "",
            exp.get("end_date") or "",
        ]
        chunks += exp.get("bullets", []) or []
    for proj in master.get("projects", []) or []:
        chunks.append(proj.get("name") or "")
        chunks += proj.get("bullets", []) or []
    return " ".join(c for c in chunks if c)


def _master_numbers(master_text: str) -> set[str]:
    return {normalize(n) for n in _NUMBER_RE.findall(master_text)}


def _master_skill_set(master: dict) -> set[str]:
    return {normalize(s) for s in master.get("skills", []) or []}


def _master_word_set(master_text: str) -> set[str]:
    return {normalize(w) for w in _WORD_RE.findall(master_text)}


def _org_name_fields(master: dict) -> list[str]:
    names = [exp.get("company") or "" for exp in master.get("experience", []) or []]
    names += [edu.get("institution") or "" for edu in master.get("education", []) or []]
    return [n for n in names if n]


def _master_org_abbrev_words(master: dict) -> set[str]:
    """Trailing-period abbreviation tokens (e.g. "Co" from "Co.") extracted
    only from real employer/institution names in master_resume.yaml.
    check_capitalized_terms strips trailing punctuation off tailored-text
    tokens before comparing, so a real "Co."/"Inc." abbreviation wouldn't
    otherwise match the corpus's punctuated form. Scoped deliberately to
    org names (not the whole corpus) so an unrelated fabricated term can't
    slip through just because it collides with some other abbreviation
    elsewhere in the resume."""
    words: set[str] = set()
    for name in _org_name_fields(master):
        for raw_word in _WORD_RE.findall(name):
            words.add(normalize(raw_word).rstrip("."))
    return words


def check_numbers(text: str, field_name: str, master_numbers: set[str]) -> list[FlagItem]:
    return [
        FlagItem(category="number", token=num, field=field_name)
        for num in _NUMBER_RE.findall(text)
        if normalize(num) not in master_numbers
    ]


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


def check_capitalized_terms(
    text: str, field_name: str, master_words: set[str], master_skills: set[str]
) -> list[FlagItem]:
    flags: list[FlagItem] = []
    for sentence in _SENTENCE_SPLIT_RE.split(text):
        words = sentence.split()
        for i, raw_word in enumerate(words):
            match = _CAP_TERM_RE.match(raw_word.strip(".,;:()\"'"))
            if not match or not match.group(0)[0].isupper():
                continue
            term = match.group(0)
            normalized_term = normalize(term)
            if normalized_term in _COMMON_CAPITALIZED_WORDS:
                continue
            if i == 0:
                # sentence-initial capitalization is just English grammar,
                # not evidence of a proper noun -- skip it.
                continue
            if normalized_term in master_words or normalized_term in master_skills:
                continue
            if "/" in normalized_term:
                # A slash-joined compound like "Python/JavaScript" is one
                # token to this regex, but the master corpus lists each
                # word separately (space-joined, not slash-joined) -- if
                # every individual part is independently a real fact,
                # restating them together isn't fabricating anything new.
                parts = [p for p in normalized_term.split("/") if p]
                if parts and all(p in master_words or p in master_skills for p in parts):
                    continue
            flags.append(FlagItem(category="capitalized_term", token=term, field=field_name))
    return flags


def check_skills_subset(tailored_skills: list[str], master_skills: set[str]) -> list[FlagItem]:
    return [
        FlagItem(category="skill", token=skill, field="skills")
        for skill in tailored_skills
        if normalize(skill) not in master_skills
    ]


def check_experience_identity(
    tailored_experience: list[dict], master_experience: list[dict]
) -> list[FlagItem]:
    master_pairs = {
        (normalize(e.get("company") or ""), normalize(e.get("title") or ""))
        for e in master_experience
    }
    flags: list[FlagItem] = []
    for exp in tailored_experience:
        pair = (normalize(exp.get("company") or ""), normalize(exp.get("title") or ""))
        if pair not in master_pairs:
            flags.append(
                FlagItem(
                    category="experience_identity",
                    token=f"{exp.get('company')} / {exp.get('title')}",
                    field="experience",
                )
            )
    return flags


def _extra_allowed_word_set(extra_allowed_terms: list[str] | None) -> set[str]:
    if not extra_allowed_terms:
        return set()
    words: set[str] = set()
    for term in extra_allowed_terms:
        words |= {normalize(w) for w in _WORD_RE.findall(term or "")}
    return words


def check_not_json_object(text: str, field_name: str) -> list[FlagItem]:
    """Catches an LLM answer that's still JSON-object-shaped (e.g.
    '{"screening_answer": "..."}') instead of plain text -- a real
    screening-question answer should never look like this, whether or
    not an unwrap attempt already ran upstream."""
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return []
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return []
    if isinstance(parsed, dict):
        return [FlagItem(category="malformed_json", token=stripped[:60], field=field_name)]
    return []


def validate_free_text(
    text: str, master: dict, field_name: str = "text", extra_allowed_terms: list[str] | None = None
) -> ValidationReport:
    if not text:
        return ValidationReport(passed=True)

    master_text = _master_corpus_text(master)
    master_numbers = _master_numbers(master_text)
    master_words = (
        _master_word_set(master_text)
        | _extra_allowed_word_set(extra_allowed_terms)
        | _master_org_abbrev_words(master)
    )
    master_skills = _master_skill_set(master)

    flags = (
        check_numbers(text, field_name, master_numbers)
        + check_capitalized_terms(text, field_name, master_words, master_skills)
        + check_not_json_object(text, field_name)
    )
    return ValidationReport(passed=len(flags) == 0, flags=flags)


def validate_tailored_content(
    tailored: dict, master: dict, extra_allowed_terms: list[str] | None = None
) -> ValidationReport:
    master_text = _master_corpus_text(master)
    master_numbers = _master_numbers(master_text)
    master_words = (
        _master_word_set(master_text)
        | _extra_allowed_word_set(extra_allowed_terms)
        | _master_org_abbrev_words(master)
    )
    master_skills = _master_skill_set(master)

    flags: list[FlagItem] = []

    free_text_fields: dict[str, str] = {
        "summary": tailored.get("summary", "") or "",
        "cover_letter": tailored.get("cover_letter", "") or "",
    }
    for exp in tailored.get("experience", []) or []:
        key = f"experience_bullets:{exp.get('company')}"
        free_text_fields[key] = " ".join(exp.get("bullets", []) or [])

    for field_name, text in free_text_fields.items():
        if not text:
            continue
        flags += check_numbers(text, field_name, master_numbers)
        flags += check_capitalized_terms(text, field_name, master_words, master_skills)

    flags += check_skills_subset(tailored.get("skills", []) or [], master_skills)
    flags += check_experience_identity(
        tailored.get("experience", []) or [], master.get("experience", []) or []
    )

    return ValidationReport(passed=len(flags) == 0, flags=flags)
