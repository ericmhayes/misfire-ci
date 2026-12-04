"""The shared agentic loop — one implementation for every provider.

The provider adapters (`claude.py`, `openai.py`) differ only in a handful of
mechanics: creating the API client, the message / tool-call wire format, how a
response reports token usage, and how it signals "stop" vs "cut off at the token
limit". *Everything else* — the turn cap, the token budget, the single-write
contract, tool dispatch with its never-crash error handling, truncation
diagnostics, and capturing the posted advisory body — lives here.

Keeping the guardrails in one place is the point: a past OpenAI-only crash came
from exactly this logic drifting between two hand-maintained copies. Now a new
provider implements the thin `LoopProvider` hooks and inherits every guardrail.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .. import tools
from ..github_client import GitHubClient
from ..github_history import GitHubTestHistoryProvider
from ..history import TestHistoryProvider
from . import _registry

# Loop guardrails. The agent is normally done in a handful of turns; these cap a
# misbehaving/looping model so a single red build can't run unbounded API cost.
# Overridable from the Action (max-turns / token-budget inputs).
DEFAULT_MAX_TURNS = 12
DEFAULT_TOKEN_BUDGET = 200_000

_TRUNCATED = (
    "Misfire stopped: the model response hit the token limit before it could "
    "post an advisory; no advisory was posted."
)


@dataclass
class ToolCall:
    """A provider-neutral tool call. `raw_args` is a dict (Claude, already parsed)
    or a JSON string (OpenAI) — the provider's `parse_args` turns it into a dict
    *inside* the loop's error handling, so malformed arguments can't crash the run."""

    id: str
    name: str
    raw_args: Any


class LoopProvider(Protocol):
    """The thin, provider-specific surface the shared loop drives."""

    def make_client(self) -> Any:
        """Create the real API client (only called when one isn't injected)."""

    def initial_messages(self, user: str) -> list:
        """The starting conversation (Claude: just the user turn; OpenAI: system+user)."""

    def tool_schemas(self) -> list:
        """Tool definitions in this provider's format."""

    def create(self, client: Any, model: str, messages: list, schemas: list) -> Any:
        """One model round-trip; returns the raw provider response."""

    def usage_tokens(self, response: Any) -> int:
        """Input+output tokens for a response (0 if usage is absent)."""

    def tool_calls(self, response: Any) -> list[ToolCall]:
        """The response's tool calls, or [] when the model stopped calling tools."""

    def is_truncated(self, response: Any) -> bool:
        """True if the response was cut off at the token limit."""

    def parse_args(self, raw_args: Any) -> dict:
        """Turn `ToolCall.raw_args` into a kwargs dict (may raise — caught by the loop)."""

    def append_turn(self, messages: list, response: Any, results: list) -> None:
        """Append the assistant turn + its tool results (list of (ToolCall, output))."""


def run_loop(
    provider: LoopProvider,
    *,
    run_id: int,
    pr_number: int,
    github_client: GitHubClient,
    api_client: Any | None,
    max_turns: int,
    token_budget: int | None,
    history_provider: TestHistoryProvider | None,
    model: str,
) -> str:
    """Investigate a failed run and post an advisory comment. Returns the body.

    Bounded by `max_turns` (model round-trips) and `token_budget` (cumulative
    input+output tokens; None disables it). On hitting either limit before the
    agent posts, it stops gracefully with a clear message instead of looping — if
    it already posted, the posted body is returned.
    """
    tools.bind(github_client)
    tools.bind_history(history_provider or GitHubTestHistoryProvider(github_client, run_id))
    tools.set_pr_number(pr_number)
    tools.set_run_id(run_id)

    api_client = api_client or provider.make_client()
    user = f"CI run {run_id} on PR #{pr_number} failed. Investigate and post the analysis."
    messages = provider.initial_messages(user)
    schemas = provider.tool_schemas()

    # The single write action is `post_pr_comment`; capture the body it renders so
    # we can return it without a second round-trip (scripted test clients supply a
    # fixed number of turns).
    posted_body: str | None = None
    turns = 0
    tokens_used = 0

    while True:
        if turns >= max_turns:
            return posted_body or (
                f"Misfire stopped: reached the {max_turns}-turn investigation limit "
                "before reaching a conclusion; no advisory was posted."
            )
        if token_budget is not None and tokens_used >= token_budget:
            return posted_body or (
                f"Misfire stopped: reached the {token_budget}-token budget "
                "before reaching a conclusion; no advisory was posted."
            )
        turns += 1

        response = provider.create(api_client, model, messages, schemas)
        tokens_used += provider.usage_tokens(response)

        calls = provider.tool_calls(response)
        if not calls:
            # Truncated mid-thought with nothing posted → surface a diagnostic
            # instead of returning "" (a silent no-op). cli routes it to stderr.
            if posted_body is None and provider.is_truncated(response):
                return _TRUNCATED
            break

        results = []
        for call in calls:
            if call.name == "post_pr_comment" and posted_body is not None:
                # Advisory contract: post_pr_comment fires at most once. A second
                # request is not dispatched (no second GitHub comment); tell the
                # model it's already posted so it can wrap up.
                output = (
                    "post_pr_comment was already called this run; the advisory "
                    "comment is posted at most once. Ignoring this duplicate call."
                )
            else:
                try:
                    # Parse args INSIDE the try: a malformed tool-call argument
                    # (OpenAI delivers a raw JSON string) must be handled like any
                    # bad tool call, not crash the run. post_pr_comment renders and
                    # returns the advisory body — capture it (the tool owns rendering).
                    output = _registry.dispatch(call.name, provider.parse_args(call.raw_args))
                    if call.name == "post_pr_comment":
                        posted_body = output
                except Exception as exc:
                    # Never crash the run on a bad tool call — unknown tool,
                    # malformed args, wrong/missing args (a hostile log can provoke
                    # these). Hand the error back so the model can correct and retry.
                    output = f"Tool '{call.name}' failed: {exc}. Check the arguments and try again."
            results.append((call, output))
        provider.append_turn(messages, response, results)

    # Return the captured advisory verbatim; "" when the agent concluded without
    # posting (nothing actionable).
    return posted_body or ""
