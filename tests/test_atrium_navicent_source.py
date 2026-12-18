"""Atrium Health Navicent (Macon) on Advocate Health's Workday board.

The board spans six states and is far past the Workday posting cap unfiltered, so
the source narrows it server-side with a Georgia `applied_facets` filter.
Location strings below are copied from the live board (2026-12-17)."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

import job_agent.discover.workday as workday_module
from job_agent.config import LocationFilterSettings
from job_agent.discover.workday import WorkdayFetcher

SOURCES_YAML = Path(__file__).parent.parent / "config" / "sources.yaml"
GEORGIA_FACET_ID = "dec8eabbb13d45bdb159b8e25d896110"
LOCATION_FILTER = LocationFilterSettings(
    georgia_cities={
        "metro_atlanta": ["Atlanta", "Cartersville"],
        "milledgeville_area": ["Milledgeville", "Macon", "Warner Robins"],
    }
)
MACON_MAIN = "Atrium Health Navicent The Medical Center - 777 Hemlock St, Macon, GA"


@pytest.fixture(autouse=True)
def _no_real_pacing(monkeypatch):
    monkeypatch.setattr(workday_module.time, "sleep", lambda seconds: None)


def _navicent_source() -> dict:
    sources = yaml.safe_load(SOURCES_YAML.read_text())
    matches = [s for s in sources["sources"] if s.get("name") == "Atrium Health Navicent"]
    assert len(matches) == 1
    return matches[0]


def _listing(title: str, path: str, locations_text: str) -> dict:
    return {"title": title, "externalPath": path, "locationsText": locations_text, "postedOn": "Posted Today"}


def _detail(title: str, path: str, location: str) -> dict:
    return {
        "jobPostingInfo": {
            "title": title,
            "jobDescription": "<p>Tier 1 service desk support for clinical staff.</p>",
            "location": location,
            "jobReqId": path.rsplit("_", 1)[-1],
            "externalUrl": f"https://aah.wd115.myworkdayjobs.com/External{path}",
            "startDate": "2026-12-16",
        }
    }


class _Transport(httpx.BaseTransport):
    def __init__(self, postings: list[dict], details: dict[str, dict]):
        self.postings = postings
        self.details = details
        self.list_bodies: list[dict] = []
        self.detail_paths: list[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content)
            self.list_bodies.append(body)
            page = self.postings[body["offset"] : body["offset"] + body["limit"]]
            total = len(self.postings) if body["offset"] == 0 else 0
            return httpx.Response(200, json={"total": total, "jobPostings": page})
        path = request.url.path.split("/wday/cxs/aah/External", 1)[1]
        self.detail_paths.append(path)
        if path in self.details:
            return httpx.Response(200, json=self.details[path])
        return httpx.Response(404, json={})


def _fetch(postings: list[dict], details: dict[str, dict]):
    transport = _Transport(postings, details)
    fetcher = WorkdayFetcher(client=httpx.Client(transport=transport), location_filter=LOCATION_FILTER)
    return fetcher, transport, fetcher.fetch_jobs(_navicent_source())


def test_source_config_is_manual_workday_with_georgia_facet():
    src = _navicent_source()
    assert src["ats"] == "workday"
    assert src["board_token"] == "https://aah.wd115.myworkdayjobs.com/External"
    assert src["apply_mode"] == "manual"
    assert src["applied_facets"] == {"locationRegionStateProvince": [GEORGIA_FACET_ID]}


def test_every_list_request_sends_the_georgia_facet_and_hits_the_aah_tenant():
    postings = [_listing(f"Cook {i}", f"/job/x/Cook_R{i}", MACON_MAIN) for i in range(45)]
    fetcher, transport, _ = _fetch(postings, {})

    assert len(transport.list_bodies) == 3  # 45 postings / 20 per page
    for body in transport.list_bodies:
        assert body["appliedFacets"] == {"locationRegionStateProvince": [GEORGIA_FACET_ID]}
    assert len(fetcher.listed_paths) == 45
    assert fetcher.truncated is False


def test_list_candidates_also_sends_the_facet():
    transport = _Transport([_listing("Service Desk Technician", "/job/x/SDT_R1", MACON_MAIN)], {})
    fetcher = WorkdayFetcher(client=httpx.Client(transport=transport), location_filter=LOCATION_FILTER)

    candidates = fetcher.list_candidates(_navicent_source())

    assert transport.list_bodies[0]["appliedFacets"] == {"locationRegionStateProvince": [GEORGIA_FACET_ID]}
    assert [c["title"] for c in candidates] == ["Service Desk Technician"]
    assert transport.detail_paths == []


def test_macon_service_desk_roles_are_kept_and_verified():
    paths = {
        "IT Service Desk Analyst": "/job/Macon/IT-Service-Desk-Analyst_R300001",
        "Service Desk Technician": "/job/Macon/Service-Desk-Technician_R300002",
    }
    postings = [_listing(t, p, MACON_MAIN) for t, p in paths.items()]
    postings.append(_listing("Patient Service Specialist", "/job/Macon/PSS_R278283-1", MACON_MAIN))
    details = {p: _detail(t, p, MACON_MAIN) for t, p in paths.items()}

    _, transport, raw_jobs = _fetch(postings, details)

    assert sorted(j.title for j in raw_jobs) == sorted(paths)
    assert all(j.location_verified for j in raw_jobs)
    assert all(j.company == "Atrium Health Navicent" for j in raw_jobs)
    assert sorted(transport.detail_paths) == sorted(paths.values())  # no detail call for the PSS title


def test_milledgeville_and_street_address_macon_locations_are_verified():
    postings = [
        _listing("Help Desk Technician", "/job/a/HD_R1", "Atrium Health Navicent Baldwin - 821 N Cobb St, Milledgeville, GA"),
        _listing("Desktop Support Technician", "/job/b/DS_R2", "Macon, GA - 1062 Forsyth St"),
    ]
    details = {p["externalPath"]: _detail(p["title"], p["externalPath"], p["locationsText"]) for p in postings}

    _, _, raw_jobs = _fetch(postings, details)

    assert len(raw_jobs) == 2
    assert all(j.location_verified for j in raw_jobs)


@pytest.mark.parametrize(
    "location",
    [
        "Atrium Health Floyd Medical Center - 304 Turner McCall Blvd SW, Rome, GA",
        "Rome, GA - 1825 Martha Berry Blvd NW",
        "Atrium Health Floyd Polk Medical Center - 2360 Rockmart Hwy, Cedartown, GA",
        "Calhoun, GA - 855 Curtis Pkwy SE",
        "Trion, GA - 13583 Highway 27",
        "Greensboro, GA - 1000 Cowles Clinic Way",
    ],
)
def test_out_of_area_georgia_sites_are_rejected_without_a_detail_call(location):
    _, transport, raw_jobs = _fetch([_listing("Help Desk Technician", "/job/x/HD_R9", location)], {})

    assert raw_jobs == []
    assert transport.detail_paths == []


def test_multi_location_posting_resolves_through_detail_and_rejects_floyd_primary():
    postings = [
        _listing("Help Desk Technician", "/job/a/HD_R10", "2 Locations"),
        _listing("Help Desk Analyst", "/job/b/HD_R11", "2 Locations"),
    ]
    details = {
        "/job/a/HD_R10": _detail("Help Desk Technician", "/job/a/HD_R10", MACON_MAIN),
        "/job/b/HD_R11": _detail("Help Desk Analyst", "/job/b/HD_R11", "Rome, GA - 330 Turner McCall Blvd SW"),
    }

    _, _, raw_jobs = _fetch(postings, details)

    assert [j.title for j in raw_jobs] == ["Help Desk Technician"]
    assert raw_jobs[0].location_verified is True


def test_sources_without_applied_facets_still_send_an_empty_facet_filter():
    transport = _Transport([], {})
    fetcher = WorkdayFetcher(client=httpx.Client(transport=transport), location_filter=LOCATION_FILTER)

    fetcher.fetch_jobs({"board_token": "https://hhc.wd5.myworkdayjobs.com/HHC", "name": "Houston", "keywords": ["help desk"]})

    assert transport.list_bodies[0]["appliedFacets"] == {}


@pytest.mark.parametrize("title", ["IT Service Desk Analyst", "Service Desk Technician"])
def test_navicent_entry_level_titles_pass_the_real_keyword_and_exclude_filters(title):
    from job_agent.config import (
        DEFAULT_AMBIGUOUS_TITLES,
        DEFAULT_TITLE_EXCLUDE,
        DEFAULT_TITLE_EXCLUDE_OVERRIDE,
    )
    from job_agent.discover.base import RawJob
    from job_agent.discover.filters import matches_keywords, matches_title_exclude
    from job_agent.models import ATSType

    keywords = yaml.safe_load(SOURCES_YAML.read_text())["keywords"]
    job = RawJob(
        external_id="R1", ats_type=ATSType.WORKDAY, company="Atrium Health Navicent", title=title,
        url="https://aah.wd115.myworkdayjobs.com/External/job/x/y_R1", location=MACON_MAIN,
        remote=False, description_raw="",
    )
    assert workday_module._title_matches_keywords(title, keywords)
    assert matches_keywords(job, keywords, DEFAULT_AMBIGUOUS_TITLES)
    assert matches_title_exclude(job, DEFAULT_TITLE_EXCLUDE, DEFAULT_TITLE_EXCLUDE_OVERRIDE)
