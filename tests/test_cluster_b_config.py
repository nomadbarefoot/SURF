"""Caller config boundaries and trusted profile proxy serialization."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from controllers.session_controller import router, get_session_info
from core.foundation import get_current_user, get_session_service
from models.schemas import SessionConfig
from services.session_service import SessionService


@pytest.fixture
def session_api():
    service = AsyncMock()
    service.create_session.side_effect = lambda **kw: SimpleNamespace(
        session_id="sess_12345678",
        config=SessionService()._build_session_config(kw["user_config"]),
        context=SimpleNamespace(expires_at=None),
    )
    app = FastAPI()
    app.include_router(router, prefix="/sessions")
    app.dependency_overrides[get_session_service] = lambda: service
    app.dependency_overrides[get_current_user] = lambda: {"username": "tester"}
    return app, service


@pytest.mark.parametrize("key", ["proxy", "ignore_https_errors", "browser_type", "unknown"])
async def test_caller_server_options_rejected_with_400(session_api, key):
    app, service = session_api
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post("/sessions/", json={"config": {key: "secret"}})
    assert result.status_code == 400
    assert key in result.json()["detail"]
    assert "secret" not in result.text
    service.create_session.assert_not_awaited()


async def test_allowed_options_are_applied(session_api):
    app, service = session_api
    config = {
        "viewport": {"width": 900, "height": 700}, "user_agent": "test-agent",
        "headed": False, "silent": True, "stealth": False,
        "block_resources": ["image"], "block_mode": "off", "content_mode": "compact",
        "profile_id": "throwaway", "persist_profile": False, "timeout": 1234,
        "locale": "en-GB", "timezone_id": "UTC",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post("/sessions/", json={"config": config})
    assert result.status_code == 200
    returned = result.json()["config"]
    for key, value in config.items():
        assert returned[key] == value
    assert service.create_session.await_args.kwargs["user_config"] == config


async def test_invalid_option_value_returns_400(session_api):
    app, _ = session_api
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post("/sessions/", json={"config": {"timeout": "not-an-int"}})
    assert result.status_code == 400


async def test_trusted_proxy_is_applied_without_leaking_in_payload_or_log(monkeypatch):
    import services.session_service as module

    service = SessionService()
    page = Mock()
    context = AsyncMock()
    context.pages = [page]
    service.ensure_browser_runtime = AsyncMock()
    service._create_browser_context = AsyncMock(return_value=context)
    monkeypatch.setattr(module, "setup_stealth_mode", AsyncMock())
    log = Mock()
    monkeypatch.setattr(module, "logger", log)
    proxy = {"server": "http://alice:password@proxy.example:8080", "username": "alice", "password": "password"}
    session = await service.create_session(user_config={
        "proxy": proxy, "stealth_strategy": "none", "headed": False, "persist_profile": False,
    })
    assert service._create_browser_context.await_args.args[0].proxy == proxy
    context.route_web_socket.assert_awaited_once_with("**/*", service._handle_web_socket)
    logged = log.info.call_args.kwargs["config"]
    assert "proxy" not in logged
    assert "password" not in repr(log.info.call_args_list)

    api, fake_service = session_api_with_proxy(session)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        result = await client.post("/sessions/", json={})
    assert result.status_code == 200
    assert "proxy" not in result.json()["config"]
    assert "password" not in result.text

    fake_service.get_session.return_value = session
    fake_service.get_session_stats.return_value = {}
    info = await get_session_info(session.session_id, session_service=fake_service, user={})
    assert "proxy" not in info["session"]["config"]
    assert "password" not in repr(info)


def session_api_with_proxy(session):
    service = AsyncMock()
    service.create_session.return_value = session
    app = FastAPI()
    app.include_router(router, prefix="/sessions")
    app.dependency_overrides[get_session_service] = lambda: service
    app.dependency_overrides[get_current_user] = lambda: {}
    return app, service


async def test_trusted_proxy_reaches_playwright_context_options(allow_private_networks):
    service = SessionService()
    service.playwright = Mock()
    service.browser = AsyncMock()
    proxy = {"server": "http://proxy.example:8080", "username": "alice", "password": "password"}
    config = SessionConfig(headed=False, persist_profile=False, proxy=proxy)
    await service._create_browser_context(config, "sess_12345678")
    assert service.browser.new_context.await_args.kwargs["proxy"] == proxy
