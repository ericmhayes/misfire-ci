"""Shipping adapter: Claude.

Provider-specific hooks for the shared agentic loop (`_loop.py`): client,
message/tool-call wire format, usage, and stop/truncation signals. The loop,
guardrails, and tool dispatch are shared — this file holds only what's Claude.
"""

from __future__ import annotations

import anthropic

from .. import prompts
from ..github_client import GitHubClient
from ..history import TestHistoryProvider
from . import _loop, _registry

MODEL = "claude-opus-4-8"


class _ClaudeProvider:
    def make_client(self):
        return anthropic.Anthropic()

    def initial_messages(self, user: str) -> list:
        return [{"role": "user", "content": user}]

    def tool_schemas(self) -> list:
        return _registry.json_schemas()

    def create(self, client, model, messages, schemas):
        return client.messages.create(
            model=model,
            max_tokens=4096,
            system=prompts.SYSTEM_PROMPT,
            tools=schemas,
            messages=messages,
        )

    def usage_tokens(self, response) -> int:
        usage = getattr(response, "usage", None)
        if usage is None:
            return 0
        return (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "output_tokens", 0) or 0)

    def tool_calls(self, response) -> list:
        if response.stop_reason != "tool_use":
            return []
        return [
            _loop.ToolCall(id=b.id, name=b.name, raw_args=b.input)
            for b in response.content
            if b.type == "tool_use"
        ]

    def is_truncated(self, response) -> bool:
        return response.stop_reason == "max_tokens"

    def parse_args(self, raw_args) -> dict:
        return raw_args  # Anthropic delivers tool input already parsed

    def append_turn(self, messages, response, results) -> None:
        messages.append({"role": "assistant", "content": response.content})
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": call.id, "content": output}
                    for call, output in results
                ],
            }
        )


def run(
    run_id: int,
    pr_number: int,
    client: GitHubClient,
    *,
    anthropic_client: "anthropic.Anthropic | None" = None,
    max_turns: int = _loop.DEFAULT_MAX_TURNS,
    token_budget: int | None = _loop.DEFAULT_TOKEN_BUDGET,
    history_provider: "TestHistoryProvider | None" = None,
    model: str | None = None,
) -> str:
    """Investigate a failed run and post an advisory comment. Returns the body.

    Tests inject a scripted `anthropic_client` (and a fake GitHub client) so the
    run is fully offline — see `misfire.testkit`. In production `anthropic_client`
    is left None and a real client is created. See `_loop.run_loop` for the
    bounded-loop and single-write semantics.
    """
    return _loop.run_loop(
        _ClaudeProvider(),
        run_id=run_id,
        pr_number=pr_number,
        github_client=client,
        api_client=anthropic_client,
        max_turns=max_turns,
        token_budget=token_budget,
        history_provider=history_provider,
        model=model or MODEL,
    )
