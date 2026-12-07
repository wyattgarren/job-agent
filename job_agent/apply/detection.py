from __future__ import annotations

from playwright.sync_api import Page

_CAPTCHA_IFRAME_PATTERNS = ["recaptcha", "hcaptcha", "turnstile"]


def detect_blocking_obstacle(page: Page) -> str | None:
    """Returns a human-readable reason if the page shows a CAPTCHA or
    login wall, else None. Never attempts to solve or work around
    anything it detects -- callers must abort to NEEDS_HUMAN."""
    for pattern in _CAPTCHA_IFRAME_PATTERNS:
        if page.locator(f'iframe[src*="{pattern}"]').count() > 0:
            return f"CAPTCHA detected ({pattern})"

    if page.locator('input[type="password"]').count() > 0:
        return "login wall detected (password field present)"

    return None
