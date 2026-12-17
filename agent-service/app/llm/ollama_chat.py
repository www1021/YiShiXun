"""Minimal JSON chat client for local Ollama models (zero token cost)."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Protocol

import httpx

from ..observability import observe_generation


class LlmError(RuntimeError):
    pass


class ChatJsonClient(Protocol):
    provider: str
    model: str

    async def chat_json(
        self,
        system: str,
        prompt: str,
        *,
        max_tokens: int = 800,
        temperature: float = 0.2,
    ) -> dict[str, Any]: ...


def extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(
            r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL
        ).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    raise LlmError("model did not return a JSON object")


class OllamaChatClient:
    provider = "ollama"

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        timeout_s: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.transport = transport

    async def chat_json(
        self,
        system: str,
        prompt: str,
        *,
        max_tokens: int = 800,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "format": "json",
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        started = time.perf_counter()
        async with observe_generation(
            "ollama.chat_json",
            model=self.model,
            input={
                "system": system,
                "prompt": prompt,
                "maxTokens": max_tokens,
                "temperature": temperature,
            },
            metadata={"provider": self.provider},
        ) as observation:
            try:
                async with httpx.AsyncClient(
                    base_url=self.base_url, timeout=self.timeout_s, transport=self.transport
                ) as client:
                    response = await client.post("/api/chat", json=payload)
            except httpx.HTTPError as exc:
                observation.update(level="ERROR", status_message=str(exc)[:300])
                raise LlmError(f"ollama chat request failed: {exc}") from exc
            if response.status_code >= 400:
                observation.update(
                    level="ERROR", status_message=f"HTTP {response.status_code}"
                )
                raise LlmError(
                    f"ollama chat failed with HTTP {response.status_code}: {response.text[:200]}"
                )
            try:
                data = response.json()
                content = data["message"]["content"]
            except (ValueError, KeyError, TypeError) as exc:
                observation.update(level="ERROR", status_message="unexpected chat payload")
                raise LlmError("ollama returned an unexpected chat payload") from exc
            try:
                result = extract_json_object(str(content))
            except LlmError as exc:
                observation.update(level="ERROR", status_message=str(exc)[:300])
                raise
            usage: dict[str, int] = {}
            if isinstance(data, dict):
                if isinstance(data.get("prompt_eval_count"), int):
                    usage["input"] = int(data["prompt_eval_count"])
                if isinstance(data.get("eval_count"), int):
                    usage["output"] = int(data["eval_count"])
            observation.update(
                output=result,
                metadata={"latencyMs": round((time.perf_counter() - started) * 1000, 1)},
                usage_details=usage or None,
            )
            return result
