from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from job_agent.resume import (
    UNCATEGORIZED_SKILLS,
    education_honors,
    has_graduated,
    has_uncategorized_skills,
    skill_categories,
    summary_opening,
)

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
    chunks += [s.get("name") or "" for s in master.get("skills", []) or []]
    chunks += [c.get("name") or "" for c in (master.get("certifications", []) or [])]
    for edu in master.get("education", []) or []:
        chunks += [
            edu.get("institution") or "",
            edu.get("degree") or "",
            edu.get("field") or "",
            edu.get("grad_date") or "",
            str(edu.get("gpa") or ""),
        ]
        chunks += education_honors(edu)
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
    return {normalize(s["name"]) for s in master.get("skills", []) or [] if s.get("name")}


# Filler skill phrases that must never appear on a tailored resume, even
# though they're real master resume entries -- extend this set over time.
_FILLER_SKILLS = {"networking fundamentals"}


def _master_skill_category_map(master: dict) -> dict[str, str | None]:
    """normalized skill name -> its category exactly as spelled in the
    master resume (None if the master resume hasn't been migrated to
    categorized skills yet)."""
    return {
        normalize(s["name"]): s.get("category")
        for s in master.get("skills", []) or []
        if s.get("name")
    }


def _master_word_set(master_text: str) -> set[str]:
    """Every word in the master corpus. A slash/hyphen compound like
    "AI-assisted" or "Python/FastAPI" also contributes its parts ("ai",
    "fastapi"), since each part genuinely appears in the resume."""
    words: set[str] = set()
    for raw in _WORD_RE.findall(master_text):
        w = normalize(raw).rstrip(".")
        words.add(normalize(raw))
        words.add(w)
        words |= {p for p in re.split(r"[/\-]", w) if p}
    return words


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


def _inflection_variants(word: str) -> set[str]:
    """Singular/plural forms of `word`, so "Certificates" matches a real
    "Certificate" (and vice versa). Only regular English plurals -- no
    stemming -- so a genuinely different word can't sneak through."""
    variants = {word}
    if word.endswith("ies") and len(word) > 4:
        variants.add(word[:-3] + "y")
    if word.endswith("es") and len(word) > 3:
        variants.add(word[:-2])
    if word.endswith("s") and not word.endswith("ss") and len(word) > 2:
        variants.add(word[:-1])
    variants.add(word + "s")
    variants.add(word + "es")
    if word.endswith("y"):
        variants.add(word[:-1] + "ies")
    return variants


def _is_known_word(normalized: str, master_words: set[str], master_skills: set[str]) -> bool:
    return any(v in master_words or v in master_skills for v in _inflection_variants(normalized))


def _is_known_compound(term: str, master_words: set[str], master_skills: set[str]) -> bool:
    """A slash- or hyphen-joined compound ("Python/JavaScript", "AI-generated")
    is one token to _CAP_TERM_RE, but the master corpus lists the words
    separately. Every capitalized part must independently be a real fact;
    lowercase parts are ordinary English, which this check never examines
    anywhere else either."""
    parts = [p for p in re.split(r"[/\-]", term) if p]
    if len(parts) < 2:
        return False
    capitalized = [p for p in parts if p[0].isupper()]
    if not capitalized:
        return False
    return all(_is_known_word(normalize(p), master_words, master_skills) for p in capitalized)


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
            if _is_known_word(normalized_term, master_words, master_skills):
                continue
            if _is_known_compound(term, master_words, master_skills):
                continue
            flags.append(FlagItem(category="capitalized_term", token=term, field=field_name))
    return flags


def check_skills_subset(tailored_skills: list[str], master_skills: set[str]) -> list[FlagItem]:
    return [
        FlagItem(category="skill", token=skill, field="skills")
        for skill in tailored_skills
        if normalize(skill) not in master_skills
    ]


def check_skill_groups(skill_groups: list[dict], master: dict) -> list[FlagItem]:
    """4-5 groups, each labeled with one of the master resume's real skill
    categories, each skill under its real category, no filler phrases.

    If the master resume hasn't been migrated to categorized skills yet
    (any skill has no category), return exactly one flag instead of
    flagging every group against categories that don't exist yet."""
    category_map = _master_skill_category_map(master)
    if has_uncategorized_skills(master):
        return [
            FlagItem(
                category="master_data",
                token=UNCATEGORIZED_SKILLS,
                field="skill_groups",
            )
        ]

    canonical_labels = {normalize(c) for c in skill_categories(master)}
    flags: list[FlagItem] = []

    if not (4 <= len(skill_groups) <= 5):
        flags.append(FlagItem(category="skill_group_count", token=str(len(skill_groups)), field="skill_groups"))

    for group in skill_groups:
        label = group.get("label") or ""
        if normalize(label) not in canonical_labels:
            flags.append(FlagItem(category="skill_group_label", token=label, field="skill_groups"))
        for skill in group.get("skills", []) or []:
            norm = normalize(skill)
            if norm in _FILLER_SKILLS:
                flags.append(FlagItem(category="skill_filler", token=skill, field="skill_groups"))
                continue
            actual_category = category_map.get(norm)
            if actual_category is not None and normalize(actual_category) != normalize(label):
                flags.append(FlagItem(category="skill_group_membership", token=skill, field="skill_groups"))

    return flags


def check_project_identity(tailored_projects: list[dict], master_projects: list[dict]) -> list[FlagItem]:
    master_names = {normalize(p.get("name") or "") for p in master_projects}
    return [
        FlagItem(category="project_identity", token=p.get("name") or "", field="projects")
        for p in tailored_projects
        if normalize(p.get("name") or "") not in master_names
    ]


def check_project_bullets_verbatim(tailored_projects: list[dict], master_projects: list[dict]) -> list[FlagItem]:
    """Project bullets may only be selected and reordered, never reworded
    -- this is what keeps fixed wording like AI-assistance labels intact."""
    master_by_name = {normalize(p.get("name") or ""): p for p in master_projects}
    flags: list[FlagItem] = []
    for p in tailored_projects:
        master_entry = master_by_name.get(normalize(p.get("name") or ""))
        if master_entry is None:
            continue  # already flagged by check_project_identity
        master_bullet_set = {normalize(b) for b in master_entry.get("bullets", []) or []}
        for bullet in p.get("bullets", []) or []:
            if normalize(bullet) not in master_bullet_set:
                flags.append(
                    FlagItem(category="project_bullet", token=bullet, field=f"project_bullets:{p.get('name')}")
                )
    return flags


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


_ACRONYM_SKIP_WORDS = {"and", "of", "the", "for", "&", "at", "in", "on"}


def _extra_allowed_word_set(extra_allowed_terms: list[str] | None) -> set[str]:
    """Words of the job title/company, plus the company's initialism
    (e.g. "NOAA" for "National Oceanic and Atmospheric Administration")."""
    if not extra_allowed_terms:
        return set()
    words: set[str] = set()
    for term in extra_allowed_terms:
        term_words = [normalize(w) for w in _WORD_RE.findall(term or "")]
        words |= set(term_words)
        initials = "".join(w[0] for w in term_words if w not in _ACRONYM_SKIP_WORDS)
        if len(initials) >= 3:
            words.add(initials)
    return words


def _strip_allowed_phrases(text: str, extra_allowed_terms: list[str] | None) -> str:
    """Blank out exact (case-insensitive) occurrences of the job title and
    company name before checking. Quoting the posting's own title verbatim
    ("Customer Services Rep 1 ...") isn't a claim about the candidate, but
    its digits would otherwise trip check_numbers. Only the exact phrase is
    removed, so the same number used anywhere else is still checked."""
    for term in sorted(extra_allowed_terms or [], key=len, reverse=True):
        term = (term or "").strip()
        if len(term) < 3:
            continue
        text = re.sub(re.escape(term), " ", text, flags=re.IGNORECASE)
    return text


_CLAIM_WORD_RE = re.compile(
    r"(?i)(?<![A-Za-z])(certified|certifications?|licensed|licensure|accredited|accreditations?)(?![A-Za-z])"
)
_POSSESSIVES = {"my", "our", "your", "his", "her", "their"}
_CLAIM_NAME_TOKEN_RE = re.compile(r"[A-Za-z0-9+#.:/&]+$")
# Honest in-progress wording: "pursuing CompTIA Network+ certification".
_IN_PROGRESS_RE = re.compile(r"(?i)\b(pursuing|toward|towards|preparing for|studying for|working on)\b")


def _earned_cert_suffixes(master: dict) -> set[str]:
    """Every trailing word sequence of an earned certification's name, so
    "A+ certified" and "CompTIA A+ certified" both match an earned
    "CompTIA A+", while "CompTIA-certified" (no specific cert) doesn't."""
    suffixes: set[str] = set()
    for cert in master.get("certifications", []) or []:
        if (cert.get("status") or "").strip().lower() != "earned":
            continue
        words = normalize(cert.get("name") or "").replace(":", " ").split()
        for i in range(len(words)):
            suffixes.add(" ".join(words[i:]))
    return suffixes


_CLAUSE_SPLIT_RE = re.compile(r"[.;:!?,()\n]+(?:\s|$)|\n|[;()]")
_CLAIM_WINDOW = 4


def check_certification_claims(text: str, field_name: str, master: dict) -> list[FlagItem]:
    """Hard rule: a certification/license claim must name an earned cert.

    Clause-wide, so word order doesn't matter ("AWS-certified", "AWS
    certified", "certified in AWS", "Certified AWS practitioner"): for every
    claim word (certified / certification / licensed / accredited ...), each
    run of name-like words (capitalized, digits or "+") within
    _CLAIM_WINDOW words of it in the same clause must name a cert the master
    resume marks `earned`. Real employer/institution names are exempt
    ("certified ... at Acme Corp"). A claim word with no name near it ("my
    certification coursework") isn't a credential claim, and honest
    in-progress wording ("pursuing ...", "studying for ...") is allowed."""
    earned = _earned_cert_suffixes(master)
    earned_full = {
        " ".join(normalize(c.get("name") or "").replace(":", " ").split())
        for c in master.get("certifications", []) or []
        if (c.get("status") or "").strip().lower() == "earned"
    }
    earned_full.discard("")
    org_words = _master_org_abbrev_words(master)

    def is_name_word(w: str) -> bool:
        return bool(
            w
            and _CLAIM_NAME_TOKEN_RE.match(w)
            and (w[0].isupper() or any(ch.isdigit() or ch == "+" for ch in w))
            and not _CLAIM_WORD_RE.fullmatch(w)
            and normalize(w) not in _COMMON_CAPITALIZED_WORDS
            and normalize(w) not in _POSSESSIVES
        )

    def is_earned(run: list[str]) -> bool:
        name = " ".join(normalize(" ".join(run).replace("-", " ").replace(":", " ")).split())
        return name in earned or any(name.endswith(" " + full) for full in earned_full)

    def is_org(run: list[str]) -> bool:
        return all(normalize(w).rstrip(".") in org_words for w in run)

    flags: list[FlagItem] = []
    for clause in _CLAUSE_SPLIT_RE.split(text):
        # Hyphens join a name to its claim word ("AWS-certified"); split them.
        words = [w.strip("\"'") for w in re.split(r"[\s\-]+", clause) if w.strip("\"'")]
        for i, w in enumerate(words):
            if not _CLAIM_WORD_RE.fullmatch(w):
                continue
            if _IN_PROGRESS_RE.search(" ".join(words[max(0, i - _CLAIM_WINDOW) : i])):
                continue
            lo, hi = max(0, i - _CLAIM_WINDOW), min(len(words), i + _CLAIM_WINDOW + 1)
            runs: list[list[str]] = []
            current: list[str] = []
            for j in range(lo, hi):
                if j != i and is_name_word(words[j]):
                    current.append(words[j])
                    continue
                if current:
                    runs.append(current)
                current = []
            if current:
                runs.append(current)
            bad = [r for r in runs if not is_earned(r) and not is_org(r)]
            if bad:
                flags.append(
                    FlagItem(
                        category="certification_claim",
                        token=" ".join(words[lo:hi]),
                        field=field_name,
                    )
                )
    return flags


# Sales-experience claims (added with the sales job track). A sales-track
# tailoring prompt is told not to imply sales experience, but hard rule 1
# says the validator is the gate, so these are checked here too, for both
# tracks: each one is allowed only if the master resume itself uses it.
# (label, pattern, the root that must appear in the master resume)
_SALES_CLAIM_TERMS = [
    ("quota", re.compile(r"(?i)(?<![a-z])quotas?(?![a-z])"), "quota"),
    ("pipeline", re.compile(r"(?i)(?<![a-z])pipelines?(?![a-z])"), "pipeline"),
    (
        "closed deals",
        re.compile(r"(?i)(?<![a-z])(?:closed|closing|close)\s+(?:\w+\s+){0,2}deals?(?![a-z])"),
        "deal",
    ),
    ("revenue", re.compile(r"(?i)(?<![a-z])revenues?(?![a-z])"), "revenue"),
    ("book of business", re.compile(r"(?i)(?<![a-z])books?\s+of\s+business(?![a-z])"), "book of business"),
    ("cold calling", re.compile(r"(?i)(?<![a-z])cold[\s\-]?call(?:s|ed|er|ers|ing)?(?![a-z])"), "cold call"),
]


def _sales_master_text(master: dict) -> str:
    """Lowercased master corpus with hyphens as spaces, so "cold-calling"
    in the resume allows "cold calling" in tailored text."""
    return re.sub(r"[\s\-]+", " ", _master_corpus_text(master).lower())


def check_sales_claims(text: str, field_name: str, master_sales_text: str) -> list[FlagItem]:
    flags: list[FlagItem] = []
    for _label, pattern, root in _SALES_CLAIM_TERMS:
        # Start-of-word match, so "deals" in the resume counts for "deal"
        # but "ideal" doesn't.
        if re.search(rf"(?<![a-z]){re.escape(root)}", master_sales_text):
            continue
        match = pattern.search(text)
        if match:
            flags.append(FlagItem(category="sales_claim", token=match.group(0), field=field_name))
    return flags


# Trade-experience claims (added with the controls and networks trial). Like
# the sales terms, these run on every track, and a term is allowed when the
# master resume itself uses it. Unlike them, an honest letter has to name the
# trade to say the candidate is new to it, so in a summary, letter or answer
# the wording around the term decides (see _claims_trade_experience).
_TRADE_CLAIM_TERMS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bsplic(?:e|es|ed|er|ers|ing)\b",
        r"\bfiber(?:[\s-]optics?)?\b",
        r"\bcabling\b|\b(?:pull|ran|run|running|install|terminat|laid|lay)\w*\s+(?:[\w-]+\s+){0,3}cables?\b",
        # Not "wired and wireless networks", which is ordinary IT wording.
        r"\b(?:re)?wiring\b|\b(?:re)?wired\b(?!\s*(?:and|or|/|&|,)\s*wireless|\s+(?:\w+\s+)?(?:networks?|connections?|internet))",
        r"\blow[\s-]voltage\b",
        r"\belectrical\b|\belectrician\b",
        r"\bhvac\b",
        r"\bplcs?\b|\bladder logic\b",
        r"\bscada\b",
        r"\bbuilding[\s-](?:automation|controls?)\b",
        r"\bcontrols? panels?\b(?! (?:applet|settings))",
        r"\bdata[\s-]?cent(?:er|re)s?\b",
    )
]

# A past-tense verb ("wired panels"), not an adjective that goes with the
# trade ("structured cabling"). Splitting on the adjective would cut "learn"
# off from "learn fiber splicing and structured cabling".
_PAST_VERB = (
    r"(?!(?:structured|shielded|unshielded|armored|advanced|related|networked|distributed|embedded"
    r"|integrated|varied|need|speed)\b)\w+ed"
)
_TRADE_CLAUSE_SPLIT_RE = re.compile(
    r"[.!?;:]+(?:\s+|$)|\n+"
    r"|,?\s*\b(?:but|although|though|while|whereas|however|because)\b"
    r"|,\s*(?:and\s+)?(?=(?:I|I['\u2019]\w+|my)\b)"
    rf"|,?\s+and\s+(?=(?:I|I['\u2019]\w+|my|your|have|had|spent|ran|built|led|{_PAST_VERB})\b)",
    re.IGNORECASE,
)
_FIRST_PERSON_RE = re.compile(r"\b(?:I|me|my|mine|myself)\b", re.IGNORECASE)
# A clause with no subject of its own ("and wired panels") keeps the last one.
_NO_SUBJECT_RE = re.compile(
    rf"^\W*(?:(?:also|then|even)\s+)?(?:have|had|spent|ran|built|led|{_PAST_VERB})\b", re.IGNORECASE
)
# "I am new to fiber", "I have not worked in a data center". Before the term.
_NEW_TO_TRADE_RE = re.compile(
    r"\bnew to\b|\bnot\b(?!\s+(?:only|just))|n['\u2019]t\b(?!\s+(?:only|just))|\bnever\b|\byet to\b"
    r"|\b(?:no|without|lack\w*)\s+(?:[\w-]+\s+){0,3}(?:experience|background|training)\b"
    r"|\b(?:to|and)\s+(?:\w+\s+)?(?:learn|gain)\b",
    re.IGNORECASE,
)
# "Fiber is new to me", "data center work is something I haven't done".
_NEW_TO_TRADE_AFTER_RE = re.compile(
    r"\bnew (?:to|for) me\b|\bI (?:have not|haven['\u2019]t|have never)\b", re.IGNORECASE
)
# Talking about the job, not the past: "I want to work in a data center".
_LOOKING_AHEAD_RE = re.compile(
    r"\b(?:want|hope|hoping|eager|excited|interest(?:s|ed)?|drawn|apply|applying|application|seeking"
    r"|look(?:ing)? forward|would|will|willing|ready to)\b|['\u2019](?:d|ll)\b",
    re.IGNORECASE,
)
_SKILL_WORDS = r"(?:experienced?|expertise|skills?|skilled|background|proficien\w*|years)"


def _claims_trade_experience(clause: str, match: re.Match, about_candidate: bool) -> bool:
    """Whether one clause says the candidate has done the trade work that
    `match` names. Unclear first-person wording counts as a claim: a false
    alarm costs one retry, a missed one puts an invented job skill on a resume."""
    before, after = clause[: match.start()], clause[match.end():]
    if _NEW_TO_TRADE_RE.search(before) or _NEW_TO_TRADE_AFTER_RE.search(after):
        return False
    has_skill = bool(
        re.search(rf"\b{_SKILL_WORDS}\s+(?:in|with|of|on|at|doing)\s+(?:[\w-]+,?\s+){{0,6}}$", before, re.IGNORECASE)
        or re.match(rf"\s+(?:[\w-]+\s+){{0,2}}{_SKILL_WORDS}\b", after, re.IGNORECASE)
    )
    if not about_candidate:
        # "Your team installs fiber" and "the role asks for experience with
        # fiber" describe the employer; "Hands-on experience with fiber" doesn't.
        return has_skill and not re.search(r"\b(?:you|your|role|position|posting|team|company|job)\b", clause, re.IGNORECASE)
    return has_skill or not _LOOKING_AHEAD_RE.search(clause)


def check_trade_claims(text: str, field_name: str, master_text: str) -> list[FlagItem]:
    terms = [t for t in _TRADE_CLAIM_TERMS if not t.search(master_text)]
    found: dict[str, None] = {}
    is_bullet = field_name.startswith("experience_bullets")
    about_candidate = False
    for clause in _TRADE_CLAUSE_SPLIT_RE.split(text):
        # A summary is about the candidate even without "I".
        about_candidate = (
            field_name == "summary"
            or bool(_FIRST_PERSON_RE.search(clause))
            or (about_candidate and bool(_NO_SUBJECT_RE.match(clause)))
        )
        for term in terms:
            for match in term.finditer(clause):
                # A bullet describes past work, so naming the trade is the claim.
                if is_bullet or _claims_trade_experience(clause, match, about_candidate):
                    found.setdefault(match.group(0).lower())
    return [FlagItem(category="trade_claim", token=token, field=field_name) for token in found]


def check_summary_opening(summary: str, master: dict) -> list[FlagItem]:
    """The tailored summary must start with the master resume's fixed
    opening, word for word (see resume.summary_opening). Line breaks and
    extra spaces don't count."""
    opening = summary_opening(master)
    if not opening or not summary:
        return []
    if " ".join(summary.split()).startswith(opening):
        return []
    return [FlagItem(category="summary_opening", token=opening, field="summary")]


_DEGREE = r"(?:B\.?B\.?A\b\.?|bachelor\S*(?: of (?:\w+ ){1,3}?\w+)?|degree|studies)"
_MONTH = "(?:" + "|".join(sorted(_MONTH_NAMES)) + ")"
# Wording that says the degree isn't finished yet. Finished forms ("after
# completing my BBA", "worked 30 hours a week to finish my degree early")
# must not match, so a bare "to finish" or "toward my degree" is allowed.
_PENDING_GRADUATION_RE = re.compile(
    r"(?i)\b(?:"
    r"(?:will|about to|i['\u2019]ll) (?:soon )?graduate\b"
    r"|(?<!after )(?<!since )graduating (?:in |this |next )?(?:soon|spring|summer|fall|winter|semester|year|"
    + _MONTH + r")\b"
    r"|(?:am|i['\u2019]m|currently|now) (?:currently |now |just |also )?(?:completing|finishing|pursuing|earning)"
    r" (?:up )?(?:my |a |the )?" + _DEGREE
    + r"|(?:will|about to|i['\u2019]ll|once i|when i|after i|until i) (?:soon )?(?:complete|finish|earn|receive)"
    r" (?:my |a |the )?" + _DEGREE
    + r"|work(?:ing)? towards? (?:my |a |the )?" + _DEGREE
    + r"|(?:BBA|degree|bachelor['\u2019]?s)(?: in (?:\w+ ){1,4}?| )candidate\b"
    r"|(?:expected|anticipated) (?:graduation|to graduate)\b"
    r")"
)


def check_graduation_tense(text: str, field_name: str) -> list[FlagItem]:
    """Only used once has_graduated(master) is true: the letter or summary
    must not say graduation is still ahead."""
    return [
        FlagItem(category="graduation_tense", token=m.group(0), field=field_name)
        for m in _PENDING_GRADUATION_RE.finditer(text)
    ]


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

    text = _strip_allowed_phrases(text, extra_allowed_terms)
    flags = (
        check_numbers(text, field_name, master_numbers)
        + check_capitalized_terms(text, field_name, master_words, master_skills)
        + check_certification_claims(text, field_name, master)
        + check_sales_claims(text, field_name, _sales_master_text(master))
        + check_trade_claims(text, field_name, master_text)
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
    master_sales_text = _sales_master_text(master)
    graduated = has_graduated(master)

    flags: list[FlagItem] = []

    free_text_fields: dict[str, str] = {
        "summary": tailored.get("summary", "") or "",
        "cover_letter": tailored.get("cover_letter", "") or "",
    }
    for exp in tailored.get("experience", []) or []:
        key = f"experience_bullets:{exp.get('company')}"
        # Newline-joined so each bullet's leading verb counts as
        # sentence-initial, same as it does in the master resume.
        free_text_fields[key] = "\n".join(exp.get("bullets", []) or [])

    for field_name, text in free_text_fields.items():
        if not text:
            continue
        if field_name == "cover_letter":
            # Naming the target role/employer belongs in the cover letter,
            # not in the summary or a bullet about past work.
            text = _strip_allowed_phrases(text, extra_allowed_terms)
        flags += check_numbers(text, field_name, master_numbers)
        flags += check_capitalized_terms(text, field_name, master_words, master_skills)
        flags += check_certification_claims(text, field_name, master)
        flags += check_sales_claims(text, field_name, master_sales_text)
        flags += check_trade_claims(text, field_name, master_text)
        if graduated and field_name in ("summary", "cover_letter"):
            flags += check_graduation_tense(text, field_name)

    flags += check_summary_opening(tailored.get("summary", "") or "", master)

    skill_groups = tailored.get("skill_groups", []) or []
    flat_skills = [s for g in skill_groups for s in g.get("skills", []) or []]
    flags += check_skill_groups(skill_groups, master)
    flags += check_skills_subset(flat_skills, master_skills)

    flags += check_experience_identity(
        tailored.get("experience", []) or [], master.get("experience", []) or []
    )

    tailored_projects = tailored.get("projects", []) or []
    master_projects = master.get("projects", []) or []
    flags += check_project_identity(tailored_projects, master_projects)
    flags += check_project_bullets_verbatim(tailored_projects, master_projects)

    return ValidationReport(passed=len(flags) == 0, flags=flags)
