from __future__ import annotations

import os


def launch_env() -> dict[str, str]:
    """Environment to pass to Playwright's `chromium.launch(env=...)`.

    `job_agent/tailor/render_pdf.py` sets DYLD_LIBRARY_PATH at import time
    so WeasyPrint can find Homebrew's glib/pango/cairo .dylibs -- that env
    var is process-wide and gets inherited by every subprocess afterward,
    including Chromium's. Live-verified: a headed Chromium launch with
    that DYLD_LIBRARY_PATH inherited crashes immediately (SIGBUS
    BUS_ADRALN) on every attempt; stripping every DYLD_* key from the
    launch env fixes it 100% of the time, with no other change. Without
    `env=` Playwright just inherits os.environ as-is, so this has to be
    passed explicitly at every launch() call.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("DYLD_")}
