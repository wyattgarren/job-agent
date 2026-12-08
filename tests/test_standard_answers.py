from __future__ import annotations

from playwright.sync_api import sync_playwright

from job_agent.apply.standard_answers import CATEGORIES, fill_combobox, match_category


def test_visa_sponsorship_match():
    assert match_category("Will you now or in the future require sponsorship for a visa?") == "visa_sponsorship"
    assert match_category("What's your favorite programming language?") != "visa_sponsorship"


def test_work_authorization_match():
    assert match_category("Are you legally authorized to work in the United States?") == "work_authorization"
    assert match_category("What authorization level do you have in our ticketing system?") != "work_authorization"


def test_military_spouse_match():
    assert match_category("Are you a military spouse?") == "military_spouse"
    assert match_category("Are you a veteran?") != "military_spouse"


def test_veteran_status_match():
    assert match_category("Are you a veteran?") == "veteran_status"
    assert match_category("Are you a military spouse?") != "veteran_status"


def test_non_compete_match():
    # Real job-19 DLH phrasing.
    assert (
        match_category(
            "Are you currently working under a non-compete agreement?"
        )
        == "non_compete"
    )
    assert (
        match_category(
            "Are you subject to any employment agreements and/or post-employment "
            "restrictions with your current employer or a past employer?"
        )
        == "non_compete"
    )
    assert match_category("Do you have a non-disclosure agreement in place?") != "non_compete"


def test_age_18_plus_match():
    assert match_category("Are you at least 18 years of age or older?") == "age_18_plus"
    assert match_category("How many years of experience do you have?") != "age_18_plus"


def test_sms_consent_match():
    assert match_category(
        "Do you consent to receive follow-up communication via text message (SMS)?"
    ) == "sms_consent"
    assert match_category("What's the best way to reach you?") != "sms_consent"


def test_prior_employment_match():
    # Real job-19 DLH phrasing.
    assert (
        match_category("Have you ever been employed with DLH or any of its entities?")
        == "prior_employment"
    )
    # Real job-fixture (GitLab) phrasing -- "previously worked ... or
    # consulted for", not "employed".
    assert (
        match_category("Have you previously worked at or consulted for GitLab?")
        == "prior_employment"
    )
    assert match_category("Do you have any relatives that work for DLH?") != "prior_employment"


def test_relatives_at_company_match():
    # Real job-19 DLH phrasing.
    assert (
        match_category("Do you have any relatives that work for DLH or any of its subsidiaries?")
        == "relatives_at_company"
    )
    assert (
        match_category("Have you ever been employed with DLH or any of its entities?")
        != "relatives_at_company"
    )


def test_home_state_match():
    assert match_category("What state do you currently reside in?") == "home_state"
    assert match_category("Please provide Home State") != "home_state"  # no "reside"/"live" -- ambiguous, must not guess


def test_citizenship_proof_requires_proof_language_not_bare_citizen():
    # Real job-19 DLH phrasing -- explicitly about ability to provide proof.
    assert (
        match_category(
            "Some positions require government security clearances. You may be required to "
            "provide proof of U.S. citizenship. Are you able to provide proof of U.S. citizenship?"
        )
        == "citizenship_proof"
    )
    # A bare citizenship-status question is a different question with no
    # saved answer for it -- must return None, never guess.
    assert match_category("Are you a U.S. citizen?") is None


def test_categories_cover_all_eleven_expected_keys():
    assert set(CATEGORIES) == {
        "home_state", "age_18_plus", "work_authorization", "visa_sponsorship",
        "citizenship_proof", "veteran_status", "military_spouse", "sms_consent",
        "non_compete", "prior_employment", "relatives_at_company",
    }


def test_ambiguous_or_company_specific_questions_never_match():
    assert match_category("Describe your experience with Python and SQL.") is None
    assert match_category("Why do you want to work at GitLab?") is None
    assert match_category("") is None
    assert match_category(None) is None


_REACT_SELECT_MOCK_HTML = """
<html><body>
<div class="select__container">
  <span id="react-select-foo-placeholder">Select...</span>
  <input id="foo" role="combobox">
  <div id="menu"></div>
</div>
<script>
// Mimics the two real, live-verified react-select behaviors this
// function depends on: the menu/options only render in response to a
// real keystroke (an 'input' event), and clicking the matching option
// is what actually commits the selection (typing alone does not).
document.getElementById('foo').addEventListener('input', function () {
  var menu = document.getElementById('menu');
  menu.innerHTML = '';
  if (!this.value) return;
  var option = document.createElement('div');
  option.setAttribute('role', 'option');
  option.textContent = this.value;
  option.addEventListener('click', function () {
    var ph = document.getElementById('react-select-foo-placeholder');
    if (ph) ph.remove();
    var span = document.createElement('span');
    span.className = 'select__single-value';
    span.textContent = option.textContent;
    document.querySelector('.select__container').appendChild(span);
    menu.innerHTML = '';
  });
  menu.appendChild(option);
});
</script>
</body></html>
"""


def test_fill_combobox_succeeds_when_selection_is_confirmed_in_dom():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(_REACT_SELECT_MOCK_HTML)
        assert fill_combobox(page, "foo", "Yes") is True
        browser.close()


def test_fill_combobox_returns_false_when_selection_cannot_be_confirmed():
    # No live React behind a frozen page (e.g. the real test fixture) --
    # the placeholder never disappears, so this must not report success.
    html = """
    <html><body>
    <div class="select__container">
      <span id="react-select-foo-placeholder">Select...</span>
      <input id="foo" role="combobox">
    </div>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)
        assert fill_combobox(page, "foo", "Yes") is False
        browser.close()


def test_fill_combobox_returns_false_when_field_is_missing():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("<html><body></body></html>")
        assert fill_combobox(page, "nonexistent", "Yes") is False
        browser.close()
