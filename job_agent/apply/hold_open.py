from __future__ import annotations

import json
import logging
import threading
from dataclasses import asdict, dataclass, replace
from typing import Callable

from playwright.sync_api import Page
from sqlmodel import Session, select

from job_agent.apply.base import FormFiller, ScreeningQuestion
from job_agent.env_utils import launch_env
from job_agent.models import Application

logger = logging.getLogger(__name__)

HIGHLIGHT_OUTLINE = "3px solid #c0392b"
DEFAULT_TIMEOUT_SECONDS = 1800
DEFAULT_MAX_CONCURRENT = 2
DEFAULT_USER_AGENT = "job-agent/0.1 (personal job search tool; contact: wyattgarren@proton.me)"


def _unanswered(screening_questions: list[ScreeningQuestion]) -> list[ScreeningQuestion]:
    return [q for q in screening_questions if q.requires_human or not q.answer]


def scroll_to_first_unanswered(page: Page, screening_questions: list[ScreeningQuestion]) -> None:
    unanswered = _unanswered(screening_questions)
    if not unanswered:
        return
    locator = page.locator(f"#{unanswered[0].field_id}")
    if locator.count() > 0:
        locator.first.scroll_into_view_if_needed()


def highlight_unanswered(page: Page, screening_questions: list[ScreeningQuestion]) -> None:
    for question in _unanswered(screening_questions):
        locator = page.locator(f"#{question.field_id}")
        if locator.count() > 0:
            locator.first.evaluate(f"el => el.style.outline = '{HIGHLIGHT_OUTLINE}'")


@dataclass
class HeldSession:
    thread: threading.Thread
    close_event: threading.Event


# Module-level registry so a second hold-open attempt on the same job
# (e.g. a "Resume form" click while a prefill-triggered hold is already
# open) replaces the old session instead of leaking a second window.
_held: dict[int, HeldSession] = {}


def request_close(job_id: int) -> None:
    held = _held.get(job_id)
    if held:
        held.close_event.set()


def close_all_held_sessions(timeout_seconds: float = 10) -> None:
    """Closes every currently-held session cleanly -- same
    persist-live-values-then-close path each one already uses on a normal
    timeout/eviction, just triggered for all of them at once. Called when
    the dashboard itself is shutting down, so a stopped dashboard can't
    leave an orphaned headed browser with unsaved answers sitting open."""
    for held in list(_held.values()):
        held.close_event.set()
    for held in list(_held.values()):
        held.thread.join(timeout=timeout_seconds)


def _evict_oldest_if_at_capacity(job_id: int, max_concurrent: int) -> None:
    """Keeps at most `max_concurrent` sessions open at once. Replacing an
    already-held session for the same job doesn't need a slot freed --
    only opening a session for a job that isn't already held does. `_held`
    is a plain dict, so insertion order (Python 3.7+ guarantee) is enough
    to pick the oldest surviving session to evict -- no separate
    timestamp bookkeeping needed."""
    if job_id in _held:
        return
    while len(_held) >= max_concurrent:
        oldest_job_id = next(iter(_held))
        oldest = _held[oldest_job_id]
        oldest.close_event.set()
        oldest.thread.join(timeout=10)
        _held.pop(oldest_job_id, None)


def _persist_live_values(
    session_factory: Callable[[], Session],
    job_id: int,
    page: Page,
    screening_questions: list[ScreeningQuestion],
) -> None:
    """Re-reads each known field's live value before closing, in case the
    human typed something by hand that wasn't in the original saved
    answers -- a crash/kill of the whole process can't run this, so the
    worst case is losing only what was typed live after the hold began,
    not the already-saved prefill state."""
    updated: list[ScreeningQuestion] = []
    changed = False
    for question in screening_questions:
        locator = page.locator(f"#{question.field_id}")
        live_value = None
        if locator.count() > 0:
            try:
                live_value = locator.first.input_value()
            except Exception:
                live_value = None
        if live_value and live_value != question.answer:
            question = replace(question, answer=live_value, answered_by="human_partial", requires_human=False)
            changed = True
        updated.append(question)

    if not changed:
        return

    with session_factory() as session:
        application = session.exec(
            select(Application)
            .where(Application.job_id == job_id)
            .order_by(Application.created_at.desc())
        ).first()
        if application is None:
            return
        application.screening_answers_json = json.dumps([asdict(q) for q in updated])
        session.add(application)
        session.commit()


def _run_held_session(
    job_id: int,
    url: str,
    page: Page,
    form_filler: FormFiller,
    master_resume: dict,
    resume_pdf_path: str | None,
    cover_letter_pdf_path: str | None,
    screening_questions: list[ScreeningQuestion],
    session_factory: Callable[[], Session],
    close_event: threading.Event,
    timeout_seconds: float,
) -> None:
    page.goto(url, wait_until="load", timeout=30000)
    form_filler.refill_from_saved(
        page, None, master_resume, resume_pdf_path, cover_letter_pdf_path, screening_questions
    )
    scroll_to_first_unanswered(page, screening_questions)
    highlight_unanswered(page, screening_questions)

    # Never auto-submit in this state -- just wait for an explicit close
    # request or the bounded timeout, so a headed window can't be left
    # open indefinitely if nobody's watching it.
    close_event.wait(timeout_seconds)

    _persist_live_values(session_factory, job_id, page, screening_questions)


def _launch_held_page(user_agent: str, headless: bool):
    """A fresh Chromium launch occasionally crashes right after starting
    (observed under heavy sequential-launch load, e.g. a long test run)
    -- retry once rather than giving up on one unlucky launch, since
    there's otherwise no way to tell a real per-machine instability from
    a real failure. Returns (playwright, browser, page)."""
    import playwright.sync_api as _sync_api

    playwright = _sync_api.sync_playwright().start()
    browser = None
    last_exc: Exception | None = None
    for _attempt in range(2):
        try:
            browser = playwright.chromium.launch(headless=headless, env=launch_env())
            page = browser.new_page(user_agent=user_agent)
            return playwright, browser, page
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
                browser = None
    playwright.stop()
    raise last_exc or RuntimeError("could not launch a held browser session")


def _hold_worker(
    job_id: int,
    url: str,
    form_filler: FormFiller,
    master_resume: dict,
    resume_pdf_path: str | None,
    cover_letter_pdf_path: str | None,
    screening_questions: list[ScreeningQuestion],
    session_factory: Callable[[], Session],
    close_event: threading.Event,
    timeout_seconds: float,
    user_agent: str,
    headless: bool,
) -> None:
    try:
        # Owns its own sync_playwright() instance -- created and used
        # entirely within this background thread, start to finish -- so
        # it can stay entered (keeping the window open) without blocking
        # the caller. Playwright's sync API ties a browser/page to the
        # thread that created it: an earlier version of this code tried
        # to hand a page from a *different* thread's browser into this
        # worker for tests, which silently broke ("coroutine was never
        # awaited") -- there's no safe way to share a Playwright object
        # across threads, only to let each thread own its own instance
        # end to end. `headless` exists so tests can use this exact path
        # without popping a visible window.
        playwright, browser, page = _launch_held_page(user_agent, headless)
        try:
            _run_held_session(
                job_id, url, page, form_filler, master_resume, resume_pdf_path,
                cover_letter_pdf_path, screening_questions, session_factory, close_event, timeout_seconds,
            )
        finally:
            browser.close()
            playwright.stop()
    except Exception as exc:  # noqa: BLE001
        logger.error("Held session for job %s failed: %s", job_id, exc)
    finally:
        _held.pop(job_id, None)


def open_and_hold(
    job_id: int,
    url: str,
    form_filler: FormFiller,
    master_resume: dict,
    resume_pdf_path: str | None,
    cover_letter_pdf_path: str | None,
    screening_questions: list[ScreeningQuestion],
    session_factory: Callable[[], Session],
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    user_agent: str = DEFAULT_USER_AGENT,
    headless: bool = False,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT,
) -> None:
    """Opens a headed browser on a background thread and hands off
    immediately -- the caller (prefill_job, or the "Resume form" dashboard
    action) returns right away, so a held-open tab never blocks the
    autonomous loop from processing other jobs. `headless` is a test seam
    only (defaults to False, i.e. a real visible window) -- production
    never overrides it. At most `max_concurrent` sessions stay open at
    once; opening one more closes the oldest, saving whatever was typed
    into it first (same persist-before-close path as an idle timeout)."""
    existing = _held.get(job_id)
    if existing:
        existing.close_event.set()
        existing.thread.join(timeout=5)

    _evict_oldest_if_at_capacity(job_id, max_concurrent)

    close_event = threading.Event()
    thread = threading.Thread(
        target=_hold_worker,
        args=(
            job_id, url, form_filler, master_resume, resume_pdf_path, cover_letter_pdf_path,
            screening_questions, session_factory, close_event, timeout_seconds, user_agent, headless,
        ),
        daemon=True,
    )
    _held[job_id] = HeldSession(thread=thread, close_event=close_event)
    thread.start()
