from __future__ import annotations

import os


def launch_env() -> dict[str, str]:
    """Environment to pass explicitly to a subprocess (Playwright's
    `chromium.launch(env=...)`, or `subprocess.run(..., env=...)` for the
    `claude` CLI) instead of letting it silently inherit `os.environ`.

    `job_agent/tailor/render_pdf.py` sets DYLD_LIBRARY_PATH at import time
    so WeasyPrint can find Homebrew's glib/pango/cairo .dylibs -- that env
    var is process-wide and gets inherited by every subprocess afterward.
    Live-verified: a headed Chromium launch with that DYLD_LIBRARY_PATH
    inherited crashes immediately (SIGBUS BUS_ADRALN) on every attempt;
    stripping every DYLD_* key from the launch env fixes it 100% of the
    time, with no other change. Not confirmed to affect the (Node.js)
    `claude` CLI the same way, but there's no reason to let it leak in
    once we know it's there.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("DYLD_")}
