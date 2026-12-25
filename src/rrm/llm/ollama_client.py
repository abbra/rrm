"""Ollama local HTTP client (/api/chat, supports tool calls)."""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

from .. import urlguard
from .base import LLMClient, LLMResponse, ToolCall


class OllamaClient(LLMClient):
    def __init__(
        self,
        model: str = "llama3.1",
        *,
        base_url: str = "",
        timeout: int = 180,
        private: bool = True,
    ) -> None:
        self.model_name = model
        self.base_url = (base_url or os.environ.get("OLLAMA_HOST", "http://localhost:11434")).rstrip("/")
        self.timeout = timeout
        self.private = private  # may the address be on a private network

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.1,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature},
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["input_schema"],
                    },
                }
                for t in tools
            ]

        req = urllib.request.Request(
            f"{self.base_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlguard.urlopen(req, timeout=self.timeout, private=self.private) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        msg = data.get("message") or {}
        calls: list[ToolCall] = []
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            calls.append(ToolCall(call_id=f"ollama-call-{idx}", name=str(fn.get("name", "")), arguments=args))

        return LLMResponse(content=str(msg.get("content") or ""), tool_calls=calls, raw=data)
