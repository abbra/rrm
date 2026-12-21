"""Per-project daily LLM budget: usage accounting and the check that runs before every call."""

from __future__ import annotations

import time
from typing import Any


class BudgetExceeded(Exception):
    def __init__(self, message: str, retry_in: int) -> None:
        super().__init__(message)
        self.retry_in = retry_in  # seconds until the UTC day rolls over


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def seconds_to_midnight() -> int:
    t = time.gmtime()
    return 86400 - (t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec) + 5


def tokens_used(raw: Any) -> tuple[int, int]:
    """(input, output) tokens from an OpenAI, Anthropic or Ollama response body; (0, 0) when absent."""
    if not isinstance(raw, dict):
        return 0, 0
    u = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
    pairs = ((u.get("prompt_tokens"), u.get("completion_tokens")), (u.get("input_tokens"), u.get("output_tokens")),
             (raw.get("prompt_eval_count"), raw.get("eval_count")))
    for i, o in pairs:
        if isinstance(i, int) or isinstance(o, int):
            return int(i or 0), int(o or 0)
    return 0, 0


def cost(policy: dict[str, Any], tokens_in: int, tokens_out: int) -> float:
    """Money for these tokens at the policy's per-million prices (0 when no prices are set)."""
    return (tokens_in * policy["llm_price_in"] + tokens_out * policy["llm_price_out"]) / 1_000_000


def check(db: Any, project: dict[str, Any]) -> None:
    team = db.one("SELECT name, daily_llm_tokens FROM teams WHERE id=?", (project["team_id"],)) if project.get("team_id") else None
    if team and team["daily_llm_tokens"] and db.team_tokens_today(project["team_id"]) >= team["daily_llm_tokens"]:
        raise BudgetExceeded(f"daily LLM budget of {team['daily_llm_tokens']} tokens used up for team {team['name']}; retrying after midnight UTC",
                             seconds_to_midnight())
    pol, use = project["policy"], db.usage_today(project["id"])
    spent = cost(pol, use["tokens_in"], use["tokens_out"])
    for key, used, what in (("daily_llm_calls", use["calls"], "calls"), ("daily_llm_tokens", use["tokens_in"] + use["tokens_out"], "tokens"),
                            ("daily_llm_cost", spent, "in cost")):
        if pol[key] is not None and used >= pol[key]:
            raise BudgetExceeded(f"daily LLM budget of {pol[key]} {what} used up for {project['slug']}; retrying after midnight UTC",
                                 seconds_to_midnight())
