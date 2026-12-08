from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select

from job_agent.apply.standard_answers import CATEGORIES
from job_agent.dashboard.deps import session_dependency
from job_agent.dashboard.view_helpers import applied_count, ready_to_prefill_count
from job_agent.models import StandardAnswer, utcnow

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _saved_answers(session: Session) -> dict[str, str]:
    rows = session.exec(select(StandardAnswer)).all()
    return {row.category: row.value for row in rows}


@router.get("/settings/standard-answers", response_class=HTMLResponse)
def standard_answers_page(request: Request, session: Session = Depends(session_dependency)):
    saved = _saved_answers(session)
    return templates.TemplateResponse(
        request,
        "standard_answers.html.jinja",
        {
            "categories": CATEGORIES,
            "saved": saved,
            "applied_count": applied_count(session),
            "ready_to_prefill_count": ready_to_prefill_count(session),
        },
    )


@router.post("/settings/standard-answers")
async def save_standard_answers(request: Request, session: Session = Depends(session_dependency)):
    form = await request.form()
    for category in CATEGORIES:
        value = (form.get(category) or "").strip()
        existing = session.exec(
            select(StandardAnswer).where(StandardAnswer.category == category)
        ).first()
        if not value:
            if existing:
                session.delete(existing)
            continue
        if existing:
            existing.value = value
            existing.updated_at = utcnow()
            session.add(existing)
        else:
            session.add(StandardAnswer(category=category, value=value))
    session.commit()
    return RedirectResponse(url="/settings/standard-answers", status_code=303)
