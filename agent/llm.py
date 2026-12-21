"""LLM providers for interpreting free-form player commands.

Supported, selected with PIONEER_LLM_PROVIDER (auto | xai | openai | anthropic | ollama | none):
- xAI Grok: OpenAI-compatible, XAI_API_KEY, default model grok-4
- OpenAI: OPENAI_API_KEY
- Anthropic: ANTHROPIC_API_KEY
- Ollama: OLLAMA_HOST (default http://127.0.0.1:11434), no key needed

No secrets are stored in code; keys are read from environment variables only.
The deterministic planner works without any LLM; the LLM is only used to turn
free-form commands such as "go grab some copper" into structured actions.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx

SYSTEM_PROMPT = """You translate a Satisfactory player's command into ONE JSON object, no prose.
Schema: {"intent": "<move|mine|craft|build|dismantle|milestone|pause|resume|stop|status|unknown>",
         "target": "<item, resource, recipe, building or milestone name, or empty>",
         "amount": <integer, default 1>}
Examples:
"mine iron" -> {"intent":"mine","target":"Iron Ore","amount":10}
"make 5 iron plates" -> {"intent":"craft","target":"Iron Plate","amount":5}
"""


def _extract_json(text: str) -> dict[str, Any]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in LLM reply")
    return json.loads(text[start : end + 1])


class LLMClient:
    """Minimal multi-provider chat client."""

    def __init__(self, provider: str, model: str, base_url: str, api_key: str | None, timeout: float = 30.0) -> None:
        self.provider = provider
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    @property
    def name(self) -> str:
        return f"{self.provider}/{self.model}"

    def complete(self, system: str, user: str) -> str:
        if self.provider == "anthropic":
            resp = httpx.post(
                f"{self.base_url}/v1/messages",
                headers={
                    "x-api-key": self.api_key or "",
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": self.model,
                    "max_tokens": 300,
                    "system": system,
                    "messages": [{"role": "user", "content": user}],
                },
                timeout=self.timeout,
            )
            resp.raise_for_status()
            blocks = resp.json().get("content", [])
            return "".join(b.get("text", "") for b in blocks if b.get("type") == "text")

        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        resp = httpx.post(
            f"{self.base_url}/chat/completions",
            headers=headers,
            json={
                "model": self.model,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]

    def interpret_command(self, command: str) -> dict[str, Any] | None:
        try:
            data = _extract_json(self.complete(SYSTEM_PROMPT, command))
        except Exception:
            return None
        if not isinstance(data, dict) or "intent" not in data:
            return None
        return data


def build_llm(provider: str | None = None) -> LLMClient | None:
    """Pick a provider from env vars. Returns None when no provider is configured."""
    provider = (provider or os.environ.get("PIONEER_LLM_PROVIDER") or "auto").lower()
    model_override = os.environ.get("PIONEER_LLM_MODEL")

    def xai() -> LLMClient | None:
        key = os.environ.get("XAI_API_KEY")
        return LLMClient("xai", model_override or "grok-4", "https://api.x.ai/v1", key) if key else None

    def openai() -> LLMClient | None:
        key = os.environ.get("OPENAI_API_KEY")
        base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        return LLMClient("openai", model_override or "gpt-4o-mini", base, key) if key else None

    def anthropic() -> LLMClient | None:
        key = os.environ.get("ANTHROPIC_API_KEY")
        return LLMClient("anthropic", model_override or "claude-sonnet-4-5", "https://api.anthropic.com", key) if key else None

    def ollama() -> LLMClient | None:
        host = os.environ.get("OLLAMA_HOST")
        if not host:
            return None
        if not host.startswith("http"):
            host = "http://" + host
        return LLMClient("ollama", model_override or "llama3.1", host.rstrip("/") + "/v1", None)

    if provider == "none":
        return None
    table = {"xai": xai, "grok": xai, "openai": openai, "anthropic": anthropic, "ollama": ollama}
    if provider in table:
        return table[provider]()
    for factory in (xai, openai, anthropic, ollama):
        client = factory()
        if client:
            return client
    return None
