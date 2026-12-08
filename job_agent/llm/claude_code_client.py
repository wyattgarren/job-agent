from __future__ import annotations

import json
import logging
import subprocess

from job_agent.env_utils import launch_env
from job_agent.llm.base import LLMClient, LLMError, LLMResponse

logger = logging.getLogger(__name__)


def _parse_cli_json(stdout: str) -> dict:
    """Parse the first JSON object on stdout.

    The `claude -p --output-format json` CLI sometimes appends a stray
    diagnostic line after the JSON result (observed: a tool-capability
    warning), so we can't assume stdout is pure JSON end-to-end.
    """
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(stdout)
        return obj
    except json.JSONDecodeError as exc:
        raise LLMError(f"could not parse CLI JSON output: {stdout[:500]!r}") from exc


class ClaudeCodeLLMClient(LLMClient):
    def __init__(self, model: str | None = None, binary: str = "claude"):
        self._model = model
        self._binary = binary

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        response_schema: dict | None = None,
        timeout_s: int = 120,
    ) -> LLMResponse:
        argv = [self._binary, "-p", prompt, "--output-format", "json"]
        if self._model:
            argv += ["--model", self._model]
        if system:
            argv += ["--system-prompt", system]
        if response_schema:
            argv += ["--json-schema", json.dumps(response_schema)]

        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                env=launch_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise LLMError(f"claude CLI timed out after {timeout_s}s") from exc
        except FileNotFoundError as exc:
            raise LLMError(f"claude CLI binary '{self._binary}' not found") from exc

        if not result.stdout.strip():
            raise LLMError(f"claude CLI produced no output (stderr: {result.stderr[:500]})")

        payload = _parse_cli_json(result.stdout)

        if result.returncode != 0 or payload.get("is_error"):
            message = payload.get("result") or result.stderr or "unknown claude CLI error"
            raise LLMError(message)

        return LLMResponse(
            text=payload.get("result", ""),
            parsed=payload.get("structured_output"),
            raw=payload,
            model=self._model or "default",
            cost_info={
                "total_cost_usd": payload.get("total_cost_usd"),
                "usage": payload.get("usage"),
            },
        )
