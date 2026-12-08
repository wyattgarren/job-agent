from __future__ import annotations

import re

from playwright.sync_api import Page

# category key -> human-readable label, used by both the settings page and
# the matcher. Order here is the order the settings page renders them in.
CATEGORIES: dict[str, str] = {
    "home_state": "Home state",
    "age_18_plus": "Are you at least 18 years old?",
    "work_authorization": "Authorized to work in the US?",
    "visa_sponsorship": "Will you require visa sponsorship?",
    "citizenship_proof": "Able to provide proof of U.S. citizenship?",
    "veteran_status": "Are you a veteran?",
    "military_spouse": "Are you a military spouse?",
    "sms_consent": "Consent to receive SMS/text updates?",
    "non_compete": "Currently under a non-compete agreement?",
    "prior_employment": "Previously employed by this company?",
    "relatives_at_company": "Relatives employed at this company?",
}


def _any(text: str, *patterns: str) -> bool:
    return any(re.search(p, text) for p in patterns)


def match_category(question_text: str) -> str | None:
    """Conservative keyword matching -- returns None (never guesses) for
    anything ambiguous, company-specific, or skill-related, so those keep
    falling through to the existing LLM-draft or NEEDS_HUMAN path."""
    text = (question_text or "").lower()
    if not text:
        return None

    # Citizenship is checked before the broader categories below: "Are you
    # a U.S. citizen?" (plain status) and "Can you provide proof of
    # citizenship?" (ability to prove it) are different questions, and we
    # only have a saved answer for the latter. Require "proof" language
    # explicitly rather than a bare "citizen" substring, or this would
    # silently answer the wrong question.
    if "citizen" in text and ("proof" in text):
        return "citizenship_proof"

    if _any(text, r"sponsorship"):
        return "visa_sponsorship"
    if _any(text, r"authorized to work"):
        return "work_authorization"
    if _any(text, r"military spouse"):
        return "military_spouse"
    if _any(text, r"\bveteran\b"):
        return "veteran_status"
    if _any(text, r"non-compete", r"noncompete", r"employment agreement", r"post-employment restriction"):
        return "non_compete"
    if _any(text, r"at least 18", r"18 years"):
        return "age_18_plus"
    if _any(text, r"text message", r"\bsms\b"):
        return "sms_consent"
    if _any(text, r"\brelative", r"family member"):
        return "relatives_at_company"
    if _any(
        text,
        r"previously (been )?employed",
        r"have you (ever )?(previously )?(been )?(worked|employed|consulted)",
    ):
        return "prior_employment"
    if "state" in text and _any(text, r"reside", r"\blive\b"):
        return "home_state"

    return None


def fill_combobox(page: Page, field_id: str, value: str) -> bool:
    """Greenhouse's eligibility questions are react-select comboboxes: a
    text <input role="combobox"> with no native <select>, and no options
    rendered in the DOM until it's opened (confirmed live against a real
    posting and in tests/fixtures/greenhouse_application_form.html --
    that fixture is a frozen snapshot with no live React behind it, so it
    can't exercise the real open/filter/select flow).

    Live-verified against a real DLH Greenhouse posting: `.fill()` sets
    the input's value directly and does NOT reliably open/filter
    react-select's menu (confirmed 0 rendered `role="option"` elements
    afterwards on a real run) -- react-select only reacts to real
    keystroke events. `page.keyboard.type()` does open and filter it
    reliably. Waiting for the exact-match option and clicking it (rather
    than typing then blindly pressing Enter) avoids a real race: pressing
    Enter before the filtered menu has rendered is a silent no-op that
    leaves the question unanswered.

    Returns False (caller falls back to requires_human=True) if the
    option never appears or the selection can't be confirmed.
    """
    locator = page.locator(f"#{field_id}")
    if locator.count() == 0:
        return False

    option = page.get_by_role("option", name=value, exact=True)
    # Live-verified against the same real posting: the click needs a
    # moment to actually land/focus before typing, or react-select's menu
    # sometimes never opens at all -- intermittent even with the wait, so
    # this retries a couple of times (clearing the input first) rather
    # than giving up on one unlucky attempt.
    for _attempt in range(3):
        locator.click()
        page.wait_for_timeout(150)
        page.keyboard.type(value)
        try:
            option.first.wait_for(state="visible", timeout=1500)
            break
        except Exception:
            locator.fill("")
    else:
        return False
    option.first.click()

    # react-select clears its own search <input> back to "" once a value
    # is selected (confirmed in the fixture markup) and removes the
    # "Select..." placeholder in favor of a selected-value element --
    # checking input_value() against `value` would therefore always fail.
    # Absence of the placeholder is the real signal that something got
    # selected; cross-check the selected text actually matches `value`
    # rather than just "something changed".
    placeholder = page.locator(f"#react-select-{field_id}-placeholder")
    if placeholder.count() > 0:
        return False
    container = locator.locator("xpath=ancestor::*[contains(@class,'select__container')]")
    if container.count() == 0:
        return False
    try:
        return value.lower() in container.first.inner_text().lower()
    except Exception:
        return False
