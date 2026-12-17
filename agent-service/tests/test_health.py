from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app


def test_health_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            response = client.get("/health")
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        assert payload["service"] == "yishixun-agent"
        assert payload["version"] == "0.2.0"
        assert payload["langgraph"] not in ("", "unknown")
        assert payload["runtimeDb"].startswith(str(tmp_path))
    finally:
        get_settings.cache_clear()
