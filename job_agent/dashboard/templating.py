from __future__ import annotations

from pathlib import Path

from fastapi.templating import Jinja2Templates

# The one template environment every page uses. Escaping has to be turned
# on by hand: Jinja2Templates only does it for names ending in .html, and
# these end in .html.jinja. Without it, a posting title or typed text
# containing HTML would run as part of the page.
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.autoescape = True
