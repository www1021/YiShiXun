"""Langfuse 可观测性：traces / generations / prompt management / datasets。

设计原则：
- 未配置 `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` 时所有 API 都是 no-op，
  本地开发、单测、离线评测不依赖 Langfuse 服务；
- Langfuse 不可用或 SDK 报错时自动降级，绝不阻断主链路；
- Prompt Management 拉取失败自动回退到代码内本地常量（带 TTL 缓存）。
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from .config import Settings, get_settings

logger = logging.getLogger(__name__)

_client: Any = None
_enabled = False
_prompt_cache: dict[str, tuple[float, str]] = {}

# prompt 逻辑名 -> Settings 字段（值为 Langfuse 中的 prompt 名称）
_PROMPT_SETTINGS: dict[str, str] = {
    "orchestrator": "langfuse_prompt_orchestrator",
    "student_actor": "langfuse_prompt_student_actor",
    "summary": "langfuse_prompt_summary",
    "lesson_draft": "langfuse_prompt_lesson_draft",
    "lesson_critic": "langfuse_prompt_lesson_critic",
    "lesson_revise": "langfuse_prompt_lesson_revise",
}


class _NoopObservation:
    """未启用观测时的占位句柄，接口与 Langfuse observation 对齐。"""

    def update(self, **_: Any) -> _NoopObservation:
        return self

    def end(self, **_: Any) -> _NoopObservation:
        return self


_NOOP = _NoopObservation()


def init_observability(settings: Settings | None = None) -> bool:
    """按配置初始化 Langfuse 客户端；返回是否启用。可重复调用。"""
    global _client, _enabled
    if _enabled and _client is not None:
        return True
    settings = settings or get_settings()
    if not (settings.langfuse_public_key and settings.langfuse_secret_key):
        _client = None
        _enabled = False
        return False
    try:
        from langfuse import Langfuse

        _client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            base_url=settings.langfuse_base_url,
            timeout=int(settings.langfuse_timeout_s),
            environment=settings.langfuse_environment,
            tracing_enabled=True,
        )
        _enabled = True
    except Exception as exc:  # noqa: BLE001 - observability must never break the app
        logger.warning("Langfuse init failed, observability disabled: %s", exc)
        _client = None
        _enabled = False
    return _enabled


def reset_observability() -> None:
    """测试用：重置全局客户端与 prompt 缓存。"""
    global _client, _enabled
    try:
        if _client is not None and hasattr(_client, "shutdown"):
            _client.shutdown()
    except Exception:  # noqa: BLE001
        pass
    _client = None
    _enabled = False
    _prompt_cache.clear()


def is_observability_enabled() -> bool:
    return _enabled and _client is not None


def get_langfuse_client() -> Any | None:
    return _client if _enabled else None


@asynccontextmanager
async def observe_span(
    name: str,
    *,
    as_type: str = "span",
    input: Any | None = None,
    metadata: dict[str, Any] | None = None,
    model: str | None = None,
    model_parameters: dict[str, Any] | None = None,
) -> AsyncIterator[Any]:
    """记录一个 span（或 generation/tool/chain 等），未启用时返回 no-op 句柄。"""
    client = get_langfuse_client()
    if client is None:
        yield _NOOP
        return
    try:
        cm = client.start_as_current_observation(
            name=name,
            as_type=as_type,
            input=input,
            metadata=metadata,
            model=model,
            model_parameters=model_parameters,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Langfuse start observation failed: %s", exc)
        yield _NOOP
        return
    try:
        with cm as observation:
            yield observation if observation is not None else _NOOP
    except Exception as exc:  # noqa: BLE001 - never fail the caller
        logger.debug("Langfuse observation failed: %s", exc)
        yield _NOOP


@asynccontextmanager
async def observe_generation(
    name: str,
    *,
    model: str | None = None,
    input: Any | None = None,
    metadata: dict[str, Any] | None = None,
    model_parameters: dict[str, Any] | None = None,
) -> AsyncIterator[Any]:
    """记录一次 LLM generation（模型、输入输出、token usage）。"""
    async with observe_span(
        name,
        as_type="generation",
        input=input,
        metadata=metadata,
        model=model,
        model_parameters=model_parameters,
    ) as observation:
        yield observation


def flush_observability() -> None:
    client = get_langfuse_client()
    if client is not None:
        try:
            client.flush()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Langfuse flush failed: %s", exc)


def shutdown_observability() -> None:
    client = get_langfuse_client()
    if client is not None:
        try:
            client.shutdown()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Langfuse shutdown failed: %s", exc)


def resolve_prompt(key: str, default: str) -> str:
    """优先从 Langfuse Prompt Management 拉取文本 prompt，失败回退本地常量。"""
    client = get_langfuse_client()
    if client is None:
        return default
    settings = get_settings()
    attr = _PROMPT_SETTINGS.get(key)
    if attr is None:
        return default
    name = str(getattr(settings, attr, "") or "").strip()
    if not name:
        return default
    ttl_s = max(1.0, settings.langfuse_prompt_cache_ttl_ms / 1000.0)
    now = time.monotonic()
    cached = _prompt_cache.get(name)
    if cached is not None and now - cached[0] < ttl_s:
        return cached[1]
    try:
        prompt = client.get_prompt(
            name,
            label=settings.langfuse_prompt_label or None,
            type="text",
            cache_ttl_seconds=max(1, int(ttl_s)),
            fallback=default,
        )
        text = getattr(prompt, "prompt", None)
        if not isinstance(text, str) or not text.strip():
            compiled = getattr(prompt, "compile", None)
            if callable(compiled):
                text = compiled()
        if isinstance(text, str) and text.strip():
            _prompt_cache[name] = (now, text)
            return text
    except Exception as exc:  # noqa: BLE001
        logger.warning("Langfuse prompt %s fetch failed, fallback to local: %s", name, exc)
    return default
