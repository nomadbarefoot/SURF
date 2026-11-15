"""Ingress authority, keyless peer, and profile boundary regressions."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config.settings import Settings, get_settings
from core.foundation import HostAllowlistMiddleware, SecurityMiddleware
from surfctl import build_headers, build_mcp_server


@pytest.fixture
def ingress(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "host", "127.0.0.1")
    monkeypatch.setattr(settings, "keyless_web_enabled", False)
    monkeypatch.setattr(settings, "mcp_allowed_hosts", ["surf:17777", "worker:*"])
    monkeypatch.setattr(settings, "cors_origins", ["http://localhost:17777"])
    monkeypatch.setattr(settings, "browse_key", "b" * 32)
    monkeypatch.setattr(settings, "ui_key", "u" * 32)
    app = FastAPI()
    app.add_middleware(SecurityMiddleware)
    app.add_middleware(HostAllowlistMiddleware)

    @app.get("/")
    @app.get("/fetch/request")
    @app.post("/browser/download/click")
    async def endpoint():
        return {"ok": True}

    return app, settings


@pytest.mark.parametrize("host", [
    "127.0.0.1:17777", "localhost:17777", "[::1]:17777",
    "127.0.0.1", "localhost", "[::1]", "surf:17777", "worker:80",
])
def test_allowed_host(ingress, host):
    app, _ = ingress
    with TestClient(app, client=("127.0.0.1", 1234)) as client:
        assert client.get("/", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("host", [
    "evil.example", "localhost.evil:17777", "localhost:17777:80",
    "localhost:bad", "localhost:999999999999999999999999", "surf:80", "",
])
def test_invalid_host_rejected_before_auth(ingress, host):
    app, _ = ingress
    with TestClient(app, client=("203.0.113.1", 1234)) as client:
        response = client.get("/", headers={"Host": host})
    assert response.status_code == 400


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1"])
@pytest.mark.parametrize("header", ["Forwarded", "X-Forwarded-For"])
def test_forwarded_keyless_requires_override(ingress, peer, header):
    app, settings = ingress
    with TestClient(app, base_url="http://localhost", client=(peer, 1234)) as client:
        assert client.get("/").status_code == 200
        assert client.get("/", headers={header: ""}).status_code == 401
        settings.keyless_web_enabled = True
        assert client.get("/", headers={header: "for=127.0.0.1"}).status_code == 200


def test_remote_peer_and_nonloopback_bind_require_override(ingress):
    app, settings = ingress
    with TestClient(app, base_url="http://localhost", client=("203.0.113.1", 1234)) as client:
        assert client.get("/").status_code == 401
        settings.keyless_web_enabled = True
        assert client.get("/").status_code == 200
    settings.keyless_web_enabled = False
    settings.host = "0.0.0.0"
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        assert client.get("/").status_code == 401


@pytest.mark.parametrize("override", [False, True])
def test_keyless_origin_is_checked_even_with_override(ingress, override):
    app, settings = ingress
    settings.keyless_web_enabled = override
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        for origin in ["https://evil.example", "null", ""]:
            assert client.get("/", headers={"Origin": origin}).status_code == 403
        assert client.get("/", headers={"Origin": "http://localhost:17777"}).status_code == 200
        assert client.get("/fetch/request", headers={
            "Origin": "https://evil.example", "Authorization": f"Bearer {'b' * 32}",
        }).status_code == 200


def test_download_click_requires_ui_and_obsolete_header_is_absent(ingress):
    app, _ = ingress
    with TestClient(app, base_url="http://localhost") as client:
        assert client.post("/browser/download/click", headers={
            "Authorization": f"Bearer {'b' * 32}",
        }).status_code == 403
        response = client.post("/browser/download/click", headers={
            "Authorization": f"Bearer {'u' * 32}",
        })
    assert response.status_code == 200
    assert "x-xss-protection" not in response.headers
    assert response.headers["x-content-type-options"] == "nosniff"


def test_dotenv_profile_keys_and_shared_host_list(tmp_path, monkeypatch):
    for name in ("SURF_BROWSE_KEY", "SURF_MCP_ALLOWED_HOSTS"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(f"SURF_BROWSE_KEY={'d' * 32}\nSURF_MCP_ALLOWED_HOSTS=surf:17777, worker:*\n")
    settings = Settings(_env_file=env_file)
    settings.validate_runtime_security()
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    assert build_headers(None, {}, "browse")["Authorization"] == f"Bearer {'d' * 32}"
    assert "Authorization" not in build_headers(None, {}, "web")
    assert build_headers(None, {"Authorization": "Bearer explicit"}, "browse")["Authorization"] == "Bearer explicit"
    server = build_mcp_server("web", embedded=True)
    assert server.settings.transport_security.allowed_hosts == settings.ingress_allowed_hosts()
    assert "surf:17777" in settings.ingress_allowed_hosts()


def test_main_host_guard_precedes_auth_and_cors(ingress):
    from main import app

    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        assert client.get("/", headers={"Host": "evil.example"}).status_code == 400
        assert client.options("/", headers={
            "Host": "evil.example", "Origin": "http://localhost:17777",
            "Access-Control-Request-Method": "GET",
        }).status_code == 400
        response = client.get("/", headers={"Origin": "http://localhost:17777"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:17777"
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize("authority", ["127.0.0.1:17777", "localhost", "surf:17777"])
def test_mcp_handshake_uses_same_ingress_hosts(ingress, authority):
    from main import app

    with TestClient(app, base_url=f"http://{authority}", client=("127.0.0.1", 1234)) as client:
        response = client.post("/mcp/web", headers={
            "Accept": "application/json, text/event-stream",
        }, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "cluster-a-test", "version": "1"},
            },
        })
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "SURF web"
