from __future__ import annotations

from job_agent.config import Settings
from job_agent.llm.base import LLMClient
from job_agent.llm.claude_code_client import ClaudeCodeLLMClient


def get_llm_client(settings: Settings) -> LLMClient:
    return ClaudeCodeLLMClient(model=settings.llm.model)
