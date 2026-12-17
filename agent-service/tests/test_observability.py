from app import observability
from app.config import Settings


async def test_observability_is_noop_without_keys(monkeypatch):
    observability.reset_observability()
    settings = Settings(langfuse_public_key="", langfuse_secret_key="")
    assert observability.init_observability(settings) is False
    assert observability.is_observability_enabled() is False
    assert observability.get_langfuse_client() is None
    assert observability.resolve_prompt("orchestrator", "local prompt") == "local prompt"

    async with observability.observe_span("test.span", input={"a": 1}) as obs:
        obs.update(output={"ok": True})
    async with observability.observe_generation(
        "test.gen", model="qwen2.5:7b", input={"x": 1}
    ) as obs:
        obs.update(output={"ok": True}, usage_details={"input": 1, "output": 2})
    observability.flush_observability()
    observability.shutdown_observability()


def test_resolve_prompt_falls_back_when_langfuse_unavailable(monkeypatch):
    class BrokenClient:
        def get_prompt(self, *args, **kwargs):
            raise RuntimeError("langfuse down")

    observability.reset_observability()
    monkeypatch.setattr(observability, "_client", BrokenClient())
    monkeypatch.setattr(observability, "_enabled", True)
    try:
        assert observability.is_observability_enabled() is True
        assert observability.resolve_prompt("lesson_critic", "local critic") == "local critic"
    finally:
        monkeypatch.setattr(observability, "_client", None)
        monkeypatch.setattr(observability, "_enabled", False)
        observability.reset_observability()


def test_resolve_prompt_uses_remote_and_caches(monkeypatch):
    class RemotePrompt:
        prompt = "remote orchestrator prompt"

    class FakeClient:
        def __init__(self) -> None:
            self.calls = 0

        def get_prompt(self, name, **kwargs):
            self.calls += 1
            assert name == "yishixun-orchestrator-system"
            return RemotePrompt()

    client = FakeClient()
    observability.reset_observability()
    monkeypatch.setattr(observability, "_client", client)
    monkeypatch.setattr(observability, "_enabled", True)
    try:
        assert observability.resolve_prompt("orchestrator", "local") == "remote orchestrator prompt"
        assert observability.resolve_prompt("orchestrator", "local") == "remote orchestrator prompt"
        assert client.calls == 1  # TTL 缓存命中
    finally:
        monkeypatch.setattr(observability, "_client", None)
        monkeypatch.setattr(observability, "_enabled", False)
        observability.reset_observability()
