"""OpenAI provider adapter.

Provider-specific hooks for the shared agentic loop (`_loop.py`), driving
OpenAI's Chat Completions tool-call format. Selected with `--provider openai`
(the `openai` package is an optional dependency: `misfire-ci[openai]`). The
OpenAI SDK honors `OPENAI_BASE_URL`, so this adapter also drives any
OpenAI-compatible endpoint (GitHub Models / Copilot, Ollama, vLLM, …).
"""

from __future__ import annotations

import json
import os

import openai

from .. import prompts
from ..github_client import GitHubClient
from ..history import TestHistoryProvider
from . import _loop, _registry

# Fallback model; the user sets their own via the Action's `model` input /
# `misfire --model`. The endpoint is whatever the openai SDK points at.
MODEL = "gpt-4o"


def _normalize_base_url_env() -> None:
    """Drop an empty ``OPENAI_BASE_URL`` so it doesn't break the SDK default.

    The GitHub Action passes an unset ``openai-base-url`` input through as an empty
    string. The OpenAI SDK treats a present-but-empty ``OPENAI_BASE_URL`` as a base
    URL *override* (not "use the default"), so requests go nowhere and raise
    ``APIConnectionError``. Removing the empty var restores ``api.openai.com``.
    Found by dogfooding Misfire on the demo repo.
    """
    if not os.environ.get("OPENAI_BASE_URL", "").strip():
        os.environ.pop("OPENAI_BASE_URL", None)


class _OpenAIProvider:
    def make_client(self):
        _normalize_base_url_env()
        return openai.OpenAI()

    def initial_messages(self, user: str) -> list:
        return [
            {"role": "system", "content": prompts.SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ]

    def tool_schemas(self) -> list:
        return _registry.openai_schemas()

    def create(self, client, model, messages, schemas):
        return client.chat.completions.create(model=model, messages=messages, tools=schemas)

    def usage_tokens(self, response) -> int:
        usage = getattr(response, "usage", None)
        if usage is None:
            return 0
        return (getattr(usage, "prompt_tokens", 0) or 0) + (
            getattr(usage, "completion_tokens", 0) or 0
        )

    def tool_calls(self, response) -> list:
        message = response.choices[0].message
        if not message.tool_calls:
            return []
        return [
            _loop.ToolCall(id=c.id, name=c.function.name, raw_args=c.function.arguments)
            for c in message.tool_calls
        ]

    def is_truncated(self, response) -> bool:
        return getattr(response.choices[0], "finish_reason", None) == "length"

    def parse_args(self, raw_args) -> dict:
        # OpenAI delivers tool-call arguments as a raw JSON string; a malformed one
        # is caught by the loop and fed back as a bad tool call.
        return json.loads(raw_args or "{}")

    def append_turn(self, messages, response, results) -> None:
        messages.append(response.choices[0].message)
        for call, output in results:
            messages.append({"role": "tool", "tool_call_id": call.id, "content": output})


def run(
    run_id: int,
    pr_number: int,
    client: GitHubClient,
    *,
    openai_client: "openai.OpenAI | None" = None,
    max_turns: int = _loop.DEFAULT_MAX_TURNS,
    token_budget: int | None = _loop.DEFAULT_TOKEN_BUDGET,
    history_provider: "TestHistoryProvider | None" = None,
    model: str | None = None,
) -> str:
    """Investigate a failed run and post an advisory comment. Returns the body.

    Mirrors `claude.run` — same tools, prompt, single-write contract, and
    turn/token guardrails (all in `_loop.run_loop`) — over OpenAI's tool-call
    loop. Tests inject a scripted `openai_client` so the run is fully offline.
    """
    return _loop.run_loop(
        _OpenAIProvider(),
        run_id=run_id,
        pr_number=pr_number,
        github_client=client,
        api_client=openai_client,
        max_turns=max_turns,
        token_budget=token_budget,
        history_provider=history_provider,
        model=model or MODEL,
    )
