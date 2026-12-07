from __future__ import annotations

from job_agent.llm.base import LLMClient, LLMResponse


class OllamaLLMClient(LLMClient):
    """Placeholder for a future local-Ollama backend.

    Not implemented yet -- exists to prove LLMClient callers never need to
    change when the backend is swapped.
    """

    def __init__(self, model: str = "llama3"):
        self._model = model

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        response_schema: dict | None = None,
        timeout_s: int = 120,
    ) -> LLMResponse:
        raise NotImplementedError("OllamaLLMClient is not implemented yet")
