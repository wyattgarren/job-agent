from __future__ import annotations

import logging

import httpx

from job_agent.config import Settings

logger = logging.getLogger(__name__)

NTFY_BASE_URL = "https://ntfy.sh"


def send_notification(settings: Settings, message: str) -> bool:
    if not settings.ntfy_topic:
        logger.debug("NTFY_TOPIC not configured, skipping notification")
        return False
    try:
        response = httpx.post(
            f"{NTFY_BASE_URL}/{settings.ntfy_topic}", content=message.encode("utf-8"), timeout=10
        )
        response.raise_for_status()
        return True
    except httpx.HTTPError as exc:
        logger.error("Failed to send ntfy notification: %s", exc)
        return False
