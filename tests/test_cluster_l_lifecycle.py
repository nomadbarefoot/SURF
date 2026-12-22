"""Session lifecycle regressions, using only fake browser objects."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.foundation import InvalidSessionError, SessionNotFoundError
from models.schemas import SessionConfig, WaitUntil
from services.browser_service import BrowserService
from services.browse_service import BrowseService
from services.session_service import SessionService

pytestmark = pytest.mark.asyncio


def fake_context():
    page = Mock(url="about:blank")
    page.close = AsyncMock()
    return SimpleNamespace(
        pages=[page], route=AsyncMock(), route_web_socket=AsyncMock(),
        add_init_script=AsyncMock(), new_page=AsyncMock(side_effect=lambda: Mock(url="about:blank", close=AsyncMock())),
        close=AsyncMock(), on=Mock(),
    )


async def make_session(monkeypatch):
    service = SessionService()
    context = fake_context()
    monkeypatch.setattr(service, "ensure_browser_runtime", AsyncMock())
    monkeypatch.setattr(service, "_create_browser_context", AsyncMock(return_value=context))
    session = await service.create_session({"headed": False, "persist_profile": False, "stealth_strategy": "none"})
    return service, session, context


@pytest.mark.parametrize("failure", [RuntimeError("init failed"), asyncio.CancelledError()])
async def test_failed_creation_closes_context(monkeypatch, failure):
    service = SessionService()
    context = fake_context()
    context.add_init_script.side_effect = failure
    monkeypatch.setattr(service, "ensure_browser_runtime", AsyncMock())
    monkeypatch.setattr(service, "_create_browser_context", AsyncMock(return_value=context))
    with pytest.raises(type(failure)):
        await service.create_session({"headed": False, "persist_profile": False})
    context.close.assert_awaited_once()
    assert not service.active_sessions
    assert not service.operation_locks
    assert not service.profile_leases


async def test_creation_cleanup_survives_cancellation(monkeypatch):
    service = SessionService()
    context = fake_context()
    closing, release = asyncio.Event(), asyncio.Event()

    async def close():
        closing.set()
        await release.wait()

    context.close.side_effect = close
    context.route.side_effect = RuntimeError("failed setup")
    monkeypatch.setattr(service, "ensure_browser_runtime", AsyncMock())
    monkeypatch.setattr(service, "_create_browser_context", AsyncMock(return_value=context))
    task = asyncio.create_task(service.create_session({"headed": False, "persist_profile": False}))
    await closing.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    context.close.assert_awaited_once()


@pytest.mark.parametrize("load_state", ["domcontentloaded", WaitUntil.LOAD])
async def test_browse_readiness_and_cancellation(load_state):
    sessions = SimpleNamespace(create_session=AsyncMock(return_value=SimpleNamespace(session_id="sess_fake")), close_session=AsyncMock())
    browser = BrowserService()
    browser._get_page_from_session = Mock(return_value=SimpleNamespace())
    page = SimpleNamespace(goto=AsyncMock(side_effect=asyncio.CancelledError()))

    async def navigate(**kwargs):
        assert isinstance(kwargs["wait_until"], WaitUntil)
        await browser._navigate_with_retry(page, kwargs["url"], kwargs["wait_until"], kwargs["timeout"])

    browser.navigate_to_url = navigate
    profile = SimpleNamespace(session_overrides={}, proxy_mode="direct", proxy_entry=None)
    service = BrowseService(sessions, browser, SimpleNamespace(resolve=lambda **kwargs: profile))
    await service.initialize()
    with pytest.raises(asyncio.CancelledError):
        await service.browse("https://example.com", readiness={"load_state": load_state})
    assert page.goto.await_args.kwargs["wait_until"] == WaitUntil(load_state).value
    sessions.close_session.assert_awaited_once_with("sess_fake")


async def test_engine_pool_and_shutdown():
    service = SessionService()
    engines = {engine: SimpleNamespace(launch=AsyncMock(return_value=SimpleNamespace(new_context=AsyncMock(), close=AsyncMock()))) for engine in ("chromium", "firefox")}
    service.playwright = SimpleNamespace(**engines, stop=AsyncMock())
    for engine in ("chromium", "firefox", "chromium"):
        await service._create_browser_context(SessionConfig(browser_type=engine, headed=False, persist_profile=False), "sess_fake")
    for engine in engines.values():
        engine.launch.assert_awaited_once()
    await service._shutdown_browser_runtime("test")
    for engine in engines.values():
        engine.launch.return_value.close.assert_awaited_once()
    assert not service.browsers


async def test_page_ids_survive_middle_close(monkeypatch):
    service, session, _ = await make_session(monkeypatch)
    await service.create_page(session.session_id)
    await service.create_page(session.session_id)
    live_page = session.pages["page_2"]
    await service.close_page(session.session_id, "page_1")
    result = await service.create_page(session.session_id)
    assert result["page_id"] == "page_3"
    assert set(session.pages) == {"page_0", "page_2", "page_3"}
    assert session.pages["page_2"] is live_page
    assert set(session.page_locks) == set(session.pages)


async def test_expiry_close_race_deregisters_before_await(monkeypatch):
    service, session, context = await make_session(monkeypatch)
    session.context.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    entered, release = asyncio.Event(), asyncio.Event()

    async def close():
        entered.set()
        await release.wait()

    context.close.side_effect = close
    expiry = asyncio.create_task(service.get_session(session.session_id))
    await entered.wait()
    assert session.session_id not in service.active_sessions
    assert session.session_id not in service.operation_locks
    closer = asyncio.create_task(service.close_session(session.session_id))
    lookup = asyncio.create_task(service.get_session(session.session_id))
    release.set()
    with pytest.raises(InvalidSessionError):
        await expiry
    await closer
    with pytest.raises(SessionNotFoundError):
        await lookup
    context.close.assert_awaited_once()


@pytest.mark.parametrize("path", ["expiry", "reaper", "explicit", "shutdown", "limit"])
async def test_every_close_cleans_browser_buffers(monkeypatch, path):
    service, session, context = await make_session(monkeypatch)
    browser = BrowserService(session_service=service)
    page = context.pages[0]
    browser.network_captures[session.session_id] = {"enabled": True, "tasks": [], "handler": Mock(), "page": page}
    browser.console_captures[f"{session.session_id}:page_0"] = {"page": page, "listener": Mock(), "close_listener": Mock()}
    if path == "expiry":
        session.context.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        with pytest.raises(InvalidSessionError):
            await service.get_session(session.session_id)
    elif path == "limit":
        monkeypatch.setattr(type(service.session_limits), "check_limits", lambda *_: ["test limit"])
        with pytest.raises(InvalidSessionError):
            await service.get_session(session.session_id)
    elif path == "reaper":
        monkeypatch.setattr(service, "_expiration_reason", lambda *_: "idle_timeout")
        await service.reap_idle_sessions()
    elif path == "shutdown":
        await service.cleanup()
    else:
        await service.close_session(session.session_id)
    browser.cleanup_session(session.session_id)
    assert not browser.network_captures
    assert not browser.console_captures
    context.close.assert_awaited_once()
