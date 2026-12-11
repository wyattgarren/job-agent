from __future__ import annotations

import httpx
import pytest

import job_agent.discover.liveness as liveness_module
from job_agent.config import Settings
from job_agent.discover.liveness import (
    check_ashby_alive,
    check_greenhouse_alive,
    check_job_alive,
    check_lever_alive,
    check_smartrecruiters_alive,
    check_workday_alive,
    expire_if_dead,
)
from job_agent.models import ATSType, Job, JobState


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _raising_client() -> httpx.Client:
    def handler(request):
        raise httpx.ConnectTimeout("boom")

    return httpx.Client(transport=httpx.MockTransport(handler))


# ---- Greenhouse ----


def test_check_greenhouse_alive_true_on_200():
    client = _client(lambda request: httpx.Response(200, json={"id": 1}))
    assert check_greenhouse_alive(client, "gitlab", "1") is True


def test_check_greenhouse_alive_false_on_404():
    client = _client(lambda request: httpx.Response(404))
    assert check_greenhouse_alive(client, "gitlab", "1") is False


def test_check_greenhouse_alive_none_on_network_error():
    assert check_greenhouse_alive(_raising_client(), "gitlab", "1") is None


def test_check_greenhouse_alive_none_on_unexpected_status():
    client = _client(lambda request: httpx.Response(503))
    assert check_greenhouse_alive(client, "gitlab", "1") is None


# ---- Lever ----


def test_check_lever_alive_true_on_200():
    client = _client(lambda request: httpx.Response(200, json={"id": "abc"}))
    assert check_lever_alive(client, "acme", "abc") is True


def test_check_lever_alive_false_on_404():
    client = _client(lambda request: httpx.Response(404))
    assert check_lever_alive(client, "acme", "abc") is False


def test_check_lever_alive_none_on_network_error():
    assert check_lever_alive(_raising_client(), "acme", "abc") is None


# ---- Ashby ----

_ASHBY_BOARD = {"jobs": [{"id": "abc", "isListed": True}, {"id": "hidden", "isListed": False}]}


def test_check_ashby_alive_true_when_id_on_board():
    client = _client(lambda request: httpx.Response(200, json=_ASHBY_BOARD))
    assert check_ashby_alive(client, "acme", "abc") is True


def test_check_ashby_alive_false_when_id_missing_or_unlisted():
    client = _client(lambda request: httpx.Response(200, json=_ASHBY_BOARD))
    assert check_ashby_alive(client, "acme", "gone") is False
    assert check_ashby_alive(client, "acme", "hidden") is False


def test_check_ashby_alive_none_when_board_404s():
    # A missing board is a config problem, not proof the posting closed.
    client = _client(lambda request: httpx.Response(404))
    assert check_ashby_alive(client, "acme", "abc") is None


def test_check_ashby_alive_none_on_network_error():
    assert check_ashby_alive(_raising_client(), "acme", "abc") is None


# ---- SmartRecruiters ----


def test_check_smartrecruiters_alive_true_on_200():
    def handler(request):
        assert request.url.path == "/v1/companies/Acme/postings/123"
        return httpx.Response(200, json={"id": "123"})

    assert check_smartrecruiters_alive(_client(handler), "Acme", "123") is True


def test_check_smartrecruiters_alive_false_on_404():
    client = _client(lambda request: httpx.Response(404))
    assert check_smartrecruiters_alive(client, "Acme", "123") is False


def test_check_smartrecruiters_alive_none_on_network_error():
    assert check_smartrecruiters_alive(_raising_client(), "Acme", "123") is None


# ---- Workday ----

_WORKDAY_TOKEN = "https://wellstar.wd1.myworkdayjobs.com/wellstarcareers"
_WORKDAY_URL = "https://wellstar.wd1.myworkdayjobs.com/wellstarcareers/job/Marietta-GA/IT-Support_JR-1001"


def test_check_workday_alive_true_when_job_posting_info_present():
    client = _client(lambda request: httpx.Response(200, json={"jobPostingInfo": {"title": "x"}}))
    assert check_workday_alive(client, _WORKDAY_TOKEN, _WORKDAY_URL) is True


def test_check_workday_alive_false_on_404():
    client = _client(lambda request: httpx.Response(404))
    assert check_workday_alive(client, _WORKDAY_TOKEN, _WORKDAY_URL) is False


def test_check_workday_alive_false_when_job_posting_info_missing():
    client = _client(lambda request: httpx.Response(200, json={"somethingElse": True}))
    assert check_workday_alive(client, _WORKDAY_TOKEN, _WORKDAY_URL) is False


def test_check_workday_alive_none_on_host_mismatch():
    client = _client(lambda request: httpx.Response(200, json={"jobPostingInfo": {}}))
    other_host_url = "https://careers.example.com/some/custom/path"
    assert check_workday_alive(client, _WORKDAY_TOKEN, other_host_url) is None


def test_check_workday_alive_none_on_network_error():
    assert check_workday_alive(_raising_client(), _WORKDAY_TOKEN, _WORKDAY_URL) is None


def test_check_workday_alive_none_on_non_json_response():
    client = _client(lambda request: httpx.Response(200, text="not json"))
    assert check_workday_alive(client, _WORKDAY_TOKEN, _WORKDAY_URL) is None


# ---- check_job_alive dispatch ----


def _job(ats_type, company, external_id, url) -> Job:
    return Job(ats_type=ats_type, company=company, title="IT Support", url=url, external_id=external_id)


def test_check_job_alive_dispatches_to_greenhouse(monkeypatch):
    monkeypatch.setattr(
        liveness_module, "load_sources",
        lambda: {"sources": [{"name": "GitLab", "ats": "greenhouse", "board_token": "gitlab"}]},
    )
    client = _client(lambda request: httpx.Response(404))
    job = _job(ATSType.GREENHOUSE, "GitLab", "1", "https://boards.greenhouse.io/gitlab/jobs/1")
    assert check_job_alive(job, client) is False


def test_check_job_alive_dispatches_to_lever(monkeypatch):
    monkeypatch.setattr(
        liveness_module, "load_sources",
        lambda: {"sources": [{"name": "Acme", "ats": "lever", "board_token": "acme"}]},
    )
    client = _client(lambda request: httpx.Response(200, json={"id": "abc"}))
    job = _job(ATSType.LEVER, "Acme", "abc", "https://jobs.lever.co/acme/abc")
    assert check_job_alive(job, client) is True


def test_check_job_alive_dispatches_to_workday(monkeypatch):
    monkeypatch.setattr(
        liveness_module, "load_sources",
        lambda: {"sources": [{"name": "Wellstar", "ats": "workday", "board_token": _WORKDAY_TOKEN}]},
    )
    client = _client(lambda request: httpx.Response(200, json={"jobPostingInfo": {}}))
    job = _job(ATSType.WORKDAY, "Wellstar", "JR-1001", _WORKDAY_URL)
    assert check_job_alive(job, client) is True


def test_check_job_alive_dispatches_to_ashby(monkeypatch):
    monkeypatch.setattr(
        liveness_module, "load_sources",
        lambda: {"sources": [{"name": "Acme", "ats": "ashby", "board_token": "acme"}]},
    )
    client = _client(lambda request: httpx.Response(200, json={"jobs": []}))
    job = _job(ATSType.ASHBY, "Acme", "abc", "https://jobs.ashbyhq.com/acme/abc")
    assert check_job_alive(job, client) is False


def test_check_job_alive_dispatches_to_smartrecruiters(monkeypatch):
    monkeypatch.setattr(
        liveness_module, "load_sources",
        lambda: {"sources": [{"name": "Acme", "ats": "smartrecruiters", "board_token": "Acme"}]},
    )
    client = _client(lambda request: httpx.Response(200, json={"id": "123"}))
    job = _job(ATSType.SMARTRECRUITERS, "Acme", "123", "https://jobs.smartrecruiters.com/Acme/123")
    assert check_job_alive(job, client) is True


def test_check_job_alive_returns_none_for_unknown_company(monkeypatch):
    monkeypatch.setattr(liveness_module, "load_sources", lambda: {"sources": []})
    job = _job(ATSType.GREENHOUSE, "SomeRemovedCompany", "1", "https://boards.greenhouse.io/x/jobs/1")
    assert check_job_alive(job, None) is None


# ---- expire_if_dead ----


def test_expire_if_dead_transitions_on_confirmed_gone(session, monkeypatch):
    job = Job(
        ats_type=ATSType.GREENHOUSE, company="GitLab", title="IT Support",
        url="https://boards.greenhouse.io/gitlab/jobs/1", external_id="1", state=JobState.SCORED,
    )
    session.add(job)
    session.commit()
    session.refresh(job)

    monkeypatch.setattr(liveness_module, "check_job_alive", lambda j, client=None: False)

    result = expire_if_dead(session, Settings(), job)

    assert result is True
    assert job.state == JobState.EXPIRED


@pytest.mark.parametrize("alive_result", [True, None])
def test_expire_if_dead_leaves_job_unchanged_when_alive_or_inconclusive(session, monkeypatch, alive_result):
    job = Job(
        ats_type=ATSType.GREENHOUSE, company="GitLab", title="IT Support",
        url="https://boards.greenhouse.io/gitlab/jobs/1", external_id="1", state=JobState.SCORED,
    )
    session.add(job)
    session.commit()
    session.refresh(job)

    monkeypatch.setattr(liveness_module, "check_job_alive", lambda j, client=None: alive_result)

    result = expire_if_dead(session, Settings(), job)

    assert result is False
    assert job.state == JobState.SCORED
