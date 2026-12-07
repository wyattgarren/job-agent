from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


class LLMError(Exception):
    pass


@dataclass
class LLMResponse:
    text: str
    parsed: dict | None
    raw: dict
    model: str
    cost_info: dict | None


class LLMClient(ABC):
    @abstractmethod
    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        response_schema: dict | None = None,
        timeout_s: int = 120,
    ) -> LLMResponse:
        """Send a prompt, get back a structured/plain-text response.

        If response_schema is given, the implementation should make a best
        effort to return parsed JSON matching that shape in `.parsed`.
        Raises LLMError on any failure to get a usable response.
        """
