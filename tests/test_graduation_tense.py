from __future__ import annotations

from datetime import date

import pytest

from job_agent.resume import has_graduated
from job_agent.tailor import tailor as tailor_module
from job_agent.tailor import validator as validator_module
from job_agent.tailor.tailor import GRADUATED_GUIDANCE, build_tailor_prompt, tailor_with_retry
from job_agent.tailor.validator import check_graduation_tense, validate_tailored_content
from tests.test_tailor import GOOD_CONTENT, MASTER, FakeLLMClient

PENDING_LETTER = {**GOOD_CONTENT, "cover_letter": "I am completing a BBA in MIS at Georgia College."}


@pytest.fixture
def graduated(monkeypatch):
    monkeypatch.setattr(tailor_module, "has_graduated", lambda master: True)
    monkeypatch.setattr(validator_module, "has_graduated", lambda master: True)


@pytest.mark.parametrize(
    "grad_date, today, expected",
    [
        ("2026-12", date(2026, 11, 30), False),
        ("2026-12", date(2026, 12, 26), True),
        ("2026-12", date(2027, 1, 5), True),
        ("", date(2027, 1, 5), False),
        ("December 2026", date(2027, 1, 5), False),
        ("2026", date(2027, 1, 5), False),
    ],
)
def test_has_graduated(grad_date, today, expected):
    assert has_graduated({"education": [{"grad_date": grad_date}]}, today) is expected


def test_has_graduated_without_education():
    assert has_graduated({}, date(2027, 1, 5)) is False


# Shapes taken from letters the tailoring step really wrote.
@pytest.mark.parametrize(
    "text",
    [
        "I'll graduate in December 2026 with a BBA in Management Information Systems.",
        "I will graduate from Georgia College in December 2026.",
        "I am completing my BBA in Management Information Systems this December.",
        "I'm completing a BBA in Management Information Systems.",
        "I\u2019m finishing a BBA in Management Information Systems.",
        "I'm also finishing a BBA in Management Information Systems.",
        "I am completing a Bachelor of Business Administration in MIS.",
        "I'm a college graduate about to finish my BBA in Management Information Systems.",
        "As a BBA in Management Information Systems candidate at Georgia College, I built labs.",
        "a foundation built at Georgia College (graduating December 2026)",
        "I am available to start after I complete my degree.",
        "I am working toward a BBA in Management Information Systems.",
        "I am about to graduate from Georgia College.",
        "I am pursuing a bachelor's degree.",
    ],
)
def test_flags_pending_graduation(text):
    flags = check_graduation_tense(text, "cover_letter")
    assert flags and flags[0].category == "graduation_tense"


@pytest.mark.parametrize(
    "text",
    [
        "I graduated from Georgia College in December 2026 with a BBA in MIS.",
        "I recently completed my BBA in Management Information Systems.",
        "As a December 2026 BBA graduate, I am available to start January 2027.",
        "After completing my BBA, I built a home lab.",
        "After graduating in December 2026, I kept building my lab.",
        "I finished a semester early, graduating while working 30 hours a week.",
        "My BBA in Management Information Systems makes me a strong candidate.",
        "I am pursuing CompTIA A+ and working toward the exam.",
        "I am completing CompTIA labs.",
        "I worked 30 hours a week to finish my degree a semester early.",
        "I took 18 credit hours a semester to graduate early while working 30 hours a week.",
        "I balanced work to earn a degree in 3.5 years.",
        "Coursework toward my degree included networking.",
    ],
)
def test_allows_finished_degree_wording(text):
    assert check_graduation_tense(text, "cover_letter") == []


def test_validator_only_flags_after_graduation(monkeypatch, graduated):
    assert "graduation_tense" in {f.category for f in validate_tailored_content(PENDING_LETTER, MASTER).flags}
    monkeypatch.setattr(validator_module, "has_graduated", lambda master: False)
    assert validate_tailored_content(PENDING_LETTER, MASTER).passed


def test_prompt_states_graduation_only_after_it_happened(monkeypatch, graduated):
    assert GRADUATED_GUIDANCE in build_tailor_prompt(MASTER, "IT Support", "GitLab", "Help desk.")
    monkeypatch.setattr(tailor_module, "has_graduated", lambda master: False)
    assert GRADUATED_GUIDANCE not in build_tailor_prompt(MASTER, "IT Support", "GitLab", "Help desk.")


def test_pending_graduation_triggers_one_correction_retry(graduated):
    llm = FakeLLMClient([PENDING_LETTER, GOOD_CONTENT])
    result = tailor_with_retry(llm, MASTER, "IT Support Technician", "GitLab", "Help desk role.")
    assert result.attempts == 2
    assert result.report.passed
    assert "already graduated" in llm.calls[1]
