"""Live view: schemas, auth, CDP input mapping, highlights REST, local-host gating."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from config import get_settings
from controllers import live_controller
from core.foundation import get_current_user, get_session_service
from models.live_schemas import parse_client_message
from services import live_view_service as lv
from services.outbound_policy import (
    OutboundPolicyError, get_outbound_policy, rewrite_local_url,
)

BROWSE_KEY = "b" * 40
UI_KEY = "u" * 40
HOST = {"host": "127.0.0.1:17777"}


# ---- schemas --------------------------------------------------------------

def test_valid_messages_parse():
    assert parse_client_message('{"type":"mouse","action":"down","x":1,"y":2,"clickCount":2}').clickCount == 2
    assert parse_client_message('{"type":"nav","action":"goto","url":"https://a.com"}').url
    assert parse_client_message('{"type":"viewport","width":800,"height":600,"deviceScaleFactor":2}')


@pytest.mark.parametrize("raw", [
    '{"type":"nope"}',
    '{"type":"mouse","action":"explode","x":1,"y":2}',
    '{"type":"mouse","action":"down","x":"a","y":2}',
    '{"type":"mouse","action":"down","x":1,"y":2,"extra":1}',
    '{"type":"key","action":"down","key":"","code":""}',
    '{"type":"key","action":"down","key":"a","modifiers":["Hyper"]}',
    '{"type":"viewport","width":10,"height":600}',
    '{"type":"nav","action":"sideways"}',
    'not json',
])
def test_invalid_messages_rejected(raw):
    with pytest.raises(ValidationError):
        parse_client_message(raw)


# ---- auth -----------------------------------------------------------------

@pytest.fixture
def live_app(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "browse_key", BROWSE_KEY)
    monkeypatch.setattr(settings, "ui_key", UI_KEY)
    monkeypatch.setattr(settings, "finance_key", "f" * 40)
    app = FastAPI()
    app.include_router(live_controller.router, prefix="/sessions")
    return app


def test_websocket_requires_auth(live_app, monkeypatch):
    monkeypatch.setattr(live_controller, "get_session_service", AsyncMock(side_effect=AssertionError("reached")))
    client = TestClient(live_app)
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer " + "f" * 40}):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/sessions/sess_x/live", headers={**HOST, **headers}):
                pass
    with pytest.raises(WebSocketDisconnect):  # bad origin even with valid key
        with client.websocket_connect(
            "/sessions/sess_x/live",
            headers={"Authorization": f"Bearer {UI_KEY}", "Origin": "https://evil.example", **HOST},
        ):
            pass


def test_websocket_bad_host_rejected(live_app):
    with pytest.raises(WebSocketDisconnect):
        with TestClient(live_app).websocket_connect(
            "/sessions/s/live", headers={"Authorization": f"Bearer {UI_KEY}", "host": "evil.example"}
        ):
            pass


def test_websocket_unknown_session_closes_4404(live_app, monkeypatch):
    from core.foundation import SessionNotFoundError
    service = SimpleNamespace(get_session=AsyncMock(side_effect=SessionNotFoundError("sess_x")))
    monkeypatch.setattr(live_controller, "get_session_service", AsyncMock(return_value=service))
    client = TestClient(live_app)
    with client.websocket_connect(
        "/sessions/sess_x/live", headers={"Authorization": f"Bearer {BROWSE_KEY}", **HOST}
    ) as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 4404


def test_subprotocol_bearer_accepted(live_app, monkeypatch):
    from core.foundation import SessionNotFoundError
    service = SimpleNamespace(get_session=AsyncMock(side_effect=SessionNotFoundError("s")))
    monkeypatch.setattr(live_controller, "get_session_service", AsyncMock(return_value=service))
    with TestClient(live_app).websocket_connect(
        "/sessions/s/live", subprotocols=["surf.live.v1", f"bearer.{UI_KEY}"], headers=HOST
    ) as ws:
        assert ws.accepted_subprotocol == "surf.live.v1"


def test_rest_requires_auth(live_app):
    # Without the middleware-provided principal the dependency must refuse.
    response = TestClient(live_app).get("/sessions/sess_x/highlights")
    assert response.status_code == 401


# ---- highlights REST ------------------------------------------------------

def make_session(sid="sess_h"):
    page = MagicMock()
    page.evaluate = AsyncMock(return_value="picked")
    return SimpleNamespace(
        session_id=sid, metadata={}, page=page, pages={"page_0": page},
        active_page_id="page_0", config=SimpleNamespace(allow_local=False),
    )


def test_highlights_rest_roundtrip(live_app):
    session = make_session()
    service = SimpleNamespace(get_session=AsyncMock(return_value=session))
    live_app.dependency_overrides[get_session_service] = lambda: service
    live_app.dependency_overrides[get_current_user] = lambda: {"profile": "ui"}
    lv._record_report(session, {"url": "https://a.com/x#frag", "title": "A",
                                "highlights": [{"id": "h1", "text": "one"}, {"id": "h2", "text": "two"}]})
    lv._record_report(session, {"url": "https://b.com/", "title": "B", "highlights": [{"id": "h1", "text": "three"}]})
    client = TestClient(live_app)
    data = client.get("/sessions/sess_h/highlights").json()
    assert data == [
        {"url": "https://a.com/x", "title": "A", "text": "one"},
        {"url": "https://a.com/x", "title": "A", "text": "two"},
        {"url": "https://b.com/", "title": "B", "text": "three"},
    ]
    assert client.get("/sessions/sess_h/selection").json() == {"text": "picked"}
    assert client.delete("/sessions/sess_h/highlights").json() == {"success": True, "cleared": 3}
    assert client.get("/sessions/sess_h/highlights").json() == []
    # empty report removes a URL
    lv._record_report(session, {"url": "https://a.com/x", "title": "A", "highlights": [{"text": "z"}]})
    lv._record_report(session, {"url": "https://a.com/x", "title": "A", "highlights": []})
    assert lv.get_highlights(session) == []


def test_report_notifies_listeners():
    session = make_session("sess_n")
    events = []
    lv._listeners["sess_n"] = {events.append}
    lv._record_report(session, {"url": "https://a.com", "title": "t", "highlights": [{"text": "q"}]})
    lv._listeners.pop("sess_n")
    assert events[0]["highlights"][0]["text"] == "q"


def test_highlighter_script_shape():
    assert "CSS.highlights" in lv.HIGHLIGHTER_JS and "#ffd54f" in lv.HIGHLIGHTER_JS


# ---- input dispatch (mock CDP) --------------------------------------------

@pytest.fixture
def conn():
    session = make_session("sess_c")
    cdp = MagicMock()
    cdp.send = AsyncMock(return_value={})
    cdp.detach = AsyncMock()
    page = session.page
    page.context.new_cdp_session = AsyncMock(return_value=cdp)
    page.set_viewport_size = AsyncMock()
    page.goto = AsyncMock()
    page.go_back = AsyncMock()
    page.is_closed = MagicMock(return_value=False)
    sent = []
    async def send_json(e): sent.append(e)
    c = lv.LiveConnection(session, send_json, AsyncMock(), AsyncMock())
    c.page, c.cdp = page, cdp
    c.sent = sent
    return c


def calls(c, method):
    return [a[1] for a, _ in (x for x in c.cdp.send.call_args_list) if a[0] == method]


async def test_mouse_mapping_and_drag_buttons(conn):
    await conn.handle(parse_client_message('{"type":"mouse","action":"move","x":5,"y":6}'))
    await conn.handle(parse_client_message('{"type":"mouse","action":"down","x":5,"y":6,"button":"left","modifiers":["Shift"]}'))
    await conn.handle(parse_client_message('{"type":"mouse","action":"move","x":9,"y":6}'))
    await conn.handle(parse_client_message('{"type":"mouse","action":"up","x":9,"y":6,"button":"left"}'))
    move, down, drag, up = calls(conn, "Input.dispatchMouseEvent")
    assert move["type"] == "mouseMoved" and move["button"] == "none"
    assert down["type"] == "mousePressed" and down["button"] == "left" and down["clickCount"] == 1 and down["modifiers"] == 8
    assert drag["type"] == "mouseMoved" and drag["button"] == "left" and drag["buttons"] == 1
    assert up["type"] == "mouseReleased" and up["buttons"] == 0


async def test_wheel_mapping(conn):
    await conn.handle(parse_client_message('{"type":"wheel","x":1,"y":2,"deltaX":3,"deltaY":-4}'))
    (p,) = calls(conn, "Input.dispatchMouseEvent")
    assert p == {"type": "mouseWheel", "x": 1, "y": 2, "deltaX": 3, "deltaY": -4, "modifiers": 0}


async def test_key_mapping(conn):
    for raw in (
        '{"type":"key","action":"down","key":"a","code":"KeyA","text":"a"}',
        '{"type":"key","action":"down","key":"Enter","code":"Enter"}',
        '{"type":"key","action":"down","key":"Backspace","code":"Backspace"}',
        '{"type":"key","action":"down","key":"ArrowLeft"}',
        '{"type":"key","action":"down","key":"a","modifiers":["Meta"]}',
        '{"type":"key","action":"down","key":"c","modifiers":["Control"]}',
        '{"type":"key","action":"up","key":"a","code":"KeyA"}',
    ):
        await conn.handle(parse_client_message(raw))
    a, enter, bs, left, sel_all, copy, up = calls(conn, "Input.dispatchKeyEvent")
    assert (a["type"], a["text"], a["windowsVirtualKeyCode"]) == ("keyDown", "a", 65)
    assert (enter["type"], enter["text"], enter["windowsVirtualKeyCode"]) == ("keyDown", "\r", 13)
    assert (bs["type"], bs["windowsVirtualKeyCode"]) == ("rawKeyDown", 8) and "text" not in bs
    assert (left["type"], left["windowsVirtualKeyCode"]) == ("rawKeyDown", 37)
    assert sel_all["commands"] == ["selectAll"] and sel_all["modifiers"] == 4 and "text" not in sel_all
    assert copy["commands"] == ["copy"] and copy["modifiers"] == 2
    assert up["type"] == "keyUp"


async def test_insert_text_viewport_and_screencast(conn):
    await conn.handle(parse_client_message('{"type":"insert_text","text":"héllo"}'))
    assert calls(conn, "Input.insertText") == [{"text": "héllo"}]
    await conn.handle(parse_client_message('{"type":"viewport","width":900,"height":700,"deviceScaleFactor":2}'))
    conn.page.set_viewport_size.assert_awaited_with({"width": 900, "height": 700})
    assert calls(conn, "Emulation.setDeviceMetricsOverride")[0]["deviceScaleFactor"] == 2
    await conn.handle(parse_client_message('{"type":"screencast","maxWidth":640,"maxHeight":400,"quality":30,"everyNthFrame":2}'))
    assert calls(conn, "Page.startScreencast") == [
        {"format": "jpeg", "quality": 30, "maxWidth": 640, "maxHeight": 400, "everyNthFrame": 2}
    ]


async def test_frame_is_sent_and_acked(conn):
    import base64
    conn.closed = asyncio.Event()
    await conn._on_frame({"data": base64.b64encode(b"JPEG").decode(), "sessionId": 7,
                          "metadata": {"deviceWidth": 100, "deviceHeight": 50}})
    assert conn.sent[0]["type"] == "frame" and conn.sent[0]["width"] == 100
    conn.cdp.send.assert_any_await("Page.screencastFrameAck", {"sessionId": 7})


async def test_close_stops_screencast_and_detaches(conn):
    cdp = conn.cdp
    await conn.close()
    cdp.send.assert_any_await("Page.stopScreencast")
    cdp.detach.assert_awaited()


async def test_nav_goto_blocked_by_policy(conn, deny_private_networks):
    await conn.handle(parse_client_message('{"type":"nav","action":"goto","url":"http://127.0.0.1:9/"}'))
    await asyncio.sleep(0.05)
    assert conn.sent[-1]["code"] == "outbound_blocked"
    conn.page.goto.assert_not_awaited()


async def test_nav_back(conn):
    await conn.handle(parse_client_message('{"type":"nav","action":"back"}'))
    await asyncio.sleep(0.05)
    conn.page.go_back.assert_awaited()


# ---- local host opt-in gating ---------------------------------------------

@pytest.mark.parametrize("env_flag,session_flag,allowed", [
    (False, False, False), (True, False, False), (False, True, False), (True, True, True),
])
async def test_local_host_gating(monkeypatch, deny_private_networks, env_flag, session_flag, allowed):
    monkeypatch.setattr(get_settings(), "live_allow_local", env_flag)
    policy = get_outbound_policy()
    monkeypatch.setattr(policy, "_resolve", AsyncMock(return_value=("172.17.0.1",)))
    for host in ("host.docker.internal", "localhost"):
        coro = policy.validate(f"http://{host}:5173/", allow_local=session_flag)
        if allowed:
            assert (await coro).host == host
        else:
            with pytest.raises(OutboundPolicyError):
                await coro


async def test_gating_is_host_scoped(monkeypatch, deny_private_networks):
    monkeypatch.setattr(get_settings(), "live_allow_local", True)
    policy = get_outbound_policy()
    monkeypatch.setattr(policy, "_resolve", AsyncMock(return_value=("10.0.0.5",)))
    with pytest.raises(OutboundPolicyError):
        await policy.validate("http://intranet.corp/", allow_local=True)
    with pytest.raises(OutboundPolicyError):
        await policy.validate("http://10.0.0.5/", allow_local=True)


def test_rewrite_local_url(monkeypatch):
    import services.outbound_policy as op
    monkeypatch.setattr(op, "running_in_docker", lambda: True)
    assert rewrite_local_url("http://localhost:3000/a?b=1") == "http://host.docker.internal:3000/a?b=1"
    assert rewrite_local_url("http://127.0.0.1/") == "http://host.docker.internal/"
    assert rewrite_local_url("https://example.com/") == "https://example.com/"
    monkeypatch.setattr(op, "running_in_docker", lambda: False)
    assert rewrite_local_url("http://localhost:3000/") == "http://localhost:3000/"


def test_allow_local_is_caller_config_key():
    from services.session_service import validate_caller_session_config
    validate_caller_session_config({"live": True, "allow_local": True})
