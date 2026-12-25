"""LLM client factory and exports."""

from __future__ import annotations

from .anthropic_client import AnthropicClient
from .base import LLMClient, LLMResponse, ToolCall, extract_review_json
from .heuristic_client import HeuristicClient
from .ollama_client import OllamaClient
from .openai_client import OpenAIClient


def create_llm_client(
    provider: str,
    *,
    model: str = "",
    api_key: str = "",
    base_url: str = "",
    private: bool = True,
) -> LLMClient:
    p = provider.strip().lower()
    if p == "heuristic":
        return HeuristicClient(model=model or "heuristic-v1")
    if p == "openai":
        return OpenAIClient(model=model or "gpt-4o-mini", api_key=api_key, base_url=base_url, private=private)
    if p == "anthropic":
        return AnthropicClient(model=model or "claude-3-5-sonnet-latest", api_key=api_key, base_url=base_url or "https://api.anthropic.com/v1", private=private)
    if p == "ollama":
        return OllamaClient(model=model or "llama3.1", base_url=base_url, private=private)
    raise ValueError(f"Unsupported LLM provider: {provider!r} (expected openai|anthropic|ollama|heuristic)")


__all__ = [
    "AnthropicClient",
    "HeuristicClient",
    "LLMClient",
    "LLMResponse",
    "OllamaClient",
    "OpenAIClient",
    "ToolCall",
    "create_llm_client",
    "extract_review_json",
]
