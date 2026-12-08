"""Dry-run diagnostic: list every current posting title (in your
configured locations) across all sources that contains any of a broad
set of IT-adjacent words, with no keyword filtering, no scoring, no LLM
calls, and no database writes. Meant to be run and read, not to modify
anything -- use the real titles it prints to pick better keywords for
config/sources.yaml before touching that file.

Not part of the installed package -- a standalone dev utility.
"""

from __future__ import annotations

import re
import time

from job_agent.config import get_settings, load_sources
from job_agent.discover.filters import matches_location
from job_agent.discover.pipeline import FETCHERS
from job_agent.discover.workday import WorkdayFetcher
from job_agent.models import ATSType

TARGET_WORDS = [
    "IT",
    "technician",
    "support",
    "desk",
    "desktop",
    "help",
    "service",
    "network",
    "systems",
    "computer",
    "technology",
    "infrastructure",
    "analyst",
    "specialist",
]


def _title_hits_target_words(title: str) -> bool:
    title_lower = title.lower()
    return any(re.search(rf"\b{re.escape(w.lower())}\b", title_lower) for w in TARGET_WORDS)


def scan() -> dict[str, list[dict]]:
    settings = get_settings()
    location_filter = settings.filters.location
    results: dict[str, list[dict]] = {}

    for source_cfg in load_sources().get("sources", []):
        name = source_cfg.get("name") or source_cfg.get("board_token", "unknown")
        ats = ATSType(source_cfg["ats"])
        fetcher_cls = FETCHERS.get(ats)
        if fetcher_cls is None:
            continue

        scan_cfg = {**source_cfg, "keywords": TARGET_WORDS}
        fetcher = fetcher_cls()

        if ats == ATSType.WORKDAY:
            assert isinstance(fetcher, WorkdayFetcher)
            matches = fetcher.list_candidates(scan_cfg)
        else:
            raw_jobs = fetcher.fetch_jobs(scan_cfg)
            matches = [
                {"title": j.title, "company": j.company, "location": j.location, "url": j.url}
                for j in raw_jobs
                if _title_hits_target_words(j.title) and matches_location(j, location_filter)
            ]

        results[name] = matches
        time.sleep(settings.rate_limit_seconds)

    return results


def main() -> None:
    results = scan()
    total = sum(len(v) for v in results.values())
    print(f"\n{total} matching title(s) across {len(results)} source(s)\n")
    for name, matches in results.items():
        print(f"=== {name} ({len(matches)}) ===")
        if not matches:
            print("  (none)")
        for m in matches:
            print(f"  - {m['title']} | {m['location']}")
        print()


if __name__ == "__main__":
    main()
