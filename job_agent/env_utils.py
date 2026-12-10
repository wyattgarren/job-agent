from __future__ import annotations

import os


#  Session-identity variables only -- NOT auth/config (CLAUDE_CODE_OAUTH_TOKEN,
# CLAUDE_CONFIG_DIR, ANTHROPIC_*), which the nested `claude` CLI still needs
# to authenticate at all. Found live: running job_agent code (e.g. a manual
# rescore) from inside a Claude Code session means the `claude -p` subprocess
# this module shells out to inherits that *outer* session's own identity --
# its session id, child-session flag, and messaging socket/token -- which is
# a plausible cause of at least one observed degenerate scoring response.
# The real scheduled/dashboard processes never have these set, so this only
# matters when a Claude Code session runs this code directly.
_SESSION_IDENTITY_KEYS = {"CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
                          "CLAUDE_PID", "CLAUDE_EFFORT", "AI_AGENT"}
_SESSION_IDENTITY_PREFIXES = ("CLAUDE_CODE_MESSAGING_",)


def _is_session_identity_key(key: str) -> bool:
    return key in _SESSION_IDENTITY_KEYS or key.startswith(_SESSION_IDENTITY_PREFIXES)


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

    Also strips the outer session-identity keys above -- see their comment.
    """
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("DYLD_") and not _is_session_identity_key(k)
    }
