from __future__ import annotations

import os

from job_agent.config import Settings
from job_agent.llm.base import LLMClient
from job_agent.llm.claude_code_client import ClaudeCodeLLMClient


def get_llm_client(settings: Settings) -> LLMClient:
    # JOB_AGENT_TESTING is set once, at collection time, by tests/conftest.py.
    # Every test that reaches a code path calling this monkeypatches it at
    # the importing module's name (e.g. score_module.get_llm_client), which
    # replaces this function entirely -- this guard only fires for a future
    # test that forgets to, so a real `claude` CLI call never slips into
    # the suite.
    if os.environ.get("JOB_AGENT_TESTING"):
        raise RuntimeError(
            "get_llm_client() must not construct a real LLM client under tests -- "
            "monkeypatch get_llm_client (e.g. <module>.get_llm_client) instead."
        )
    return ClaudeCodeLLMClient(model=settings.llm.model)
