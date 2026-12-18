from __future__ import annotations

from job_agent.dashboard.app import create_app


def test_autofill_routes_are_gone():
    paths = set(create_app().openapi()["paths"])
    for removed in (
        "/jobs/{job_id}/prefill",
        "/queue/prefill_all",
        "/jobs/{job_id}/resume_form",
        "/settings/standard-answers",
        "/jobs/{job_id}/screenshots/{filename}",
    ):
        assert removed not in paths
    assert "/jobs/{job_id}/approve" in paths
    assert "/jobs/{job_id}/mark_applied" in paths
