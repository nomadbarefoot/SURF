"""Playwright-MCP parity tools: file upload, dialogs, tabs, back navigation, drag."""
import asyncio
import base64
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError as SchemaError

import surfctl
from config import get_settings
from controllers import browser_controller as ctl
from core.foundation import BrowserOperationError, ValidationError, _route_profiles
from models.schemas import (
    DialogRequest, DragRequest, FileUploadRequest, MAX_UPLOAD_FILES, NavigateBackRequest,
    TabsRequest, WaitUntil,
)
from services import browser_service as browser_module
from services.browser_service import BrowserService
from services.outbound_policy import OutboundPolicyError
from services.session_service import DIALOG_HISTORY_LIMIT, SessionService

NEW_TOOLS = {
    "browser_file_upload": "/browser/file-upload",
    "browser_handle_dialog": "/browser/dialog",
    "browser_tabs": "/browser/tabs",
    "browser_navigate_back": "/browser/back",
    "browser_drag": "/browser/drag",
}
SID = "sess_12345678"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class SessionOperations:
    def __init__(self, session):
        self.session = session

    @asynccontextmanager
    async def session_operation(self, session_id, operation):
        yield self.session


class FakeBridge:
    def __init__(self):
        self.calls = []

    async def request(self, method, path, data=None, headers=None):
        self.calls.append((method, path, data))
        return {"ok": True, "json": {"success": True}}


# ---- MCP membership and route authorization ---------------------------------

@pytest.mark.asyncio
async def test_new_tools_are_ui_only():
    ui = {tool.name for tool in await surfctl.build_mcp_server("ui").list_tools()}
    browse = {tool.name for tool in await surfctl.build_mcp_server("browse").list_tools()}
    assert set(NEW_TOOLS) <= ui
    assert not set(NEW_TOOLS) & browse
    assert not set(NEW_TOOLS) & surfctl.BROWSE_TOOLS


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), [
    ("browser_file_upload", {"selector": "#f", "files": [{"name": "a.txt", "content_base64": "aGk="}]}),
    ("browser_handle_dialog", {"action": "accept", "prompt_text": "yes"}),
    ("browser_tabs", {"action": "select", "page_id": "page_1"}),
    ("browser_navigate_back", {}),
    ("browser_drag", {"source_selector": "#a", "target_selector": "#b"}),
])
async def test_mcp_tools_forward_to_their_routes(tool, args):
    bridge = FakeBridge()
    token = surfctl.MCP_BRIDGE.set(bridge)
    try:
        await surfctl.build_mcp_server("ui").call_tool(tool, {"session_id": SID, **args})
    finally:
        surfctl.MCP_BRIDGE.reset(token)
    method, path, data = bridge.calls[-1]
    assert (method, path) == ("POST", NEW_TOOLS[tool])
    assert data["session_id"] == SID and all(data[key] == value for key, value in args.items())


def test_route_matrix_marks_new_routes_ui_only():
    for path in NEW_TOOLS.values():
        assert _route_profiles("POST", path) == {"ui"}


def test_browse_key_is_forbidden_on_new_routes(monkeypatch):
    for name in ("SURF_API_TOKEN", "SURF_ADMIN_TOKEN", "SURF_AUTH_MODE"):
        monkeypatch.delenv(name, raising=False)
    settings = get_settings()
    monkeypatch.setattr(settings, "browse_key", "b" * 32)
    monkeypatch.setattr(settings, "ui_key", "u" * 32)
    from main import app

    with TestClient(app) as client:
        for path in NEW_TOOLS.values():
            body = {"session_id": "sess_missing0"}
            browse = client.post(path, json=body, headers={"Authorization": f"Bearer {'b' * 32}"})
            ui = client.post(path, json=body, headers={"Authorization": f"Bearer {'u' * 32}"})
            assert browse.status_code == 403, path
            assert ui.status_code not in {401, 403}, path


# ---- Schemas ------------------------------------------------------------------

@pytest.mark.parametrize("files", [
    [{"path": "/etc/passwd"}],
    [{"name": "../../etc/passwd", "content_base64": "aGk="}],
    [{"name": "C:\\x.txt", "content_base64": "aGk="}],
    [{"name": "a", "content_base64": "aGk=", "artifact_id": "art_1"}],
    [{"content_base64": "aGk="}],
    [{"artifact_id": "../../etc/passwd"}],
    [{"name": f"{i}.txt", "content_base64": "aGk="} for i in range(MAX_UPLOAD_FILES + 1)],
    [{"name": "big.bin", "content_base64": "A" * (8 * 1024 * 1024)}],
])
def test_upload_schema_rejects_paths_and_oversize(files):
    with pytest.raises(SchemaError):
        FileUploadRequest(session_id=SID, selector="#f", files=files)


def test_target_unions_are_exact():
    with pytest.raises(SchemaError):
        FileUploadRequest(session_id=SID, files=[])
    with pytest.raises(SchemaError):
        DragRequest(session_id=SID, source_selector="#a", source_handle="h", target_selector="#b")
    with pytest.raises(SchemaError):
        TabsRequest(session_id=SID, action="close")
    with pytest.raises(SchemaError):
        DialogRequest(session_id=SID, action="maybe")
    assert TabsRequest(session_id=SID, action="new", url="https://example.com").url


# ---- File upload ----------------------------------------------------------------

def upload_page(target):
    locator = SimpleNamespace(count=AsyncMock(return_value=1))
    locator.first = SimpleNamespace(element_handle=AsyncMock(return_value=target))
    return SimpleNamespace(locator=Mock(return_value=locator))


@pytest.mark.asyncio
async def test_upload_sets_inline_payloads():
    service = BrowserService()
    target = SimpleNamespace(set_input_files=AsyncMock())
    session = SimpleNamespace(session_id=SID, active_page_id="page_0", page=upload_page(target))
    spec = FileUploadRequest(session_id=SID, selector="#f", files=[{"name": "a.txt", "content_base64": b64(b"hello")}])
    result = await service.upload_files(session, spec.files, selector="#f", timeout=1000)
    payload = target.set_input_files.await_args.args[0]
    assert payload == [{"name": "a.txt", "mimeType": "text/plain", "buffer": b"hello"}]
    assert result["files"] == [{"name": "a.txt", "mime_type": "text/plain", "size_bytes": 5}]


@pytest.mark.asyncio
async def test_upload_reads_only_sandboxed_artifacts(tmp_path):
    service = BrowserService()
    artifact = tmp_path / "report.pdf"
    artifact.write_bytes(b"%PDF-1")
    service.artifact_service = SimpleNamespace(
        path_for=Mock(return_value=artifact),
        get_download=Mock(return_value={"filename": "report.pdf", "content_type": "application/pdf"}),
    )
    target = SimpleNamespace(set_input_files=AsyncMock())
    session = SimpleNamespace(session_id=SID, active_page_id="page_0", page=upload_page(target))
    spec = FileUploadRequest(session_id=SID, selector="#f", files=[{"artifact_id": "art_abc"}])
    await service.upload_files(session, spec.files, selector="#f", timeout=1000)
    service.artifact_service.path_for.assert_called_once_with("art_abc")
    assert target.set_input_files.await_args.args[0][0]["buffer"] == b"%PDF-1"


@pytest.mark.asyncio
async def test_upload_unknown_artifact_is_rejected_by_store(tmp_path, monkeypatch):
    service = BrowserService()
    service.artifact_service.root = tmp_path
    service.artifact_service.index_path = tmp_path / "index.json"
    spec = FileUploadRequest(session_id=SID, selector="#f", files=[{"artifact_id": "etc_passwd"}])
    with pytest.raises(ValidationError):
        await service.upload_files(SimpleNamespace(page=None), spec.files, selector="#f")


@pytest.mark.asyncio
async def test_upload_enforces_decoded_and_total_limits(monkeypatch):
    service = BrowserService()
    session = SimpleNamespace(session_id=SID, active_page_id="page_0", page=upload_page(None))
    monkeypatch.setattr(browser_module, "MAX_UPLOAD_FILE_BYTES", 4)
    one = FileUploadRequest(session_id=SID, selector="#f", files=[{"name": "a", "content_base64": b64(b"12345")}])
    with pytest.raises(ValidationError, match="upload size limit"):
        await service.upload_files(session, one.files, selector="#f")
    monkeypatch.setattr(browser_module, "MAX_UPLOAD_FILE_BYTES", 10)
    monkeypatch.setattr(browser_module, "MAX_UPLOAD_TOTAL_BYTES", 6)
    two = FileUploadRequest(session_id=SID, selector="#f", files=[
        {"name": "a", "content_base64": b64(b"1234")}, {"name": "b", "content_base64": b64(b"1234")},
    ])
    with pytest.raises(ValidationError, match="total upload size"):
        await service.upload_files(session, two.files, selector="#f")
    bad = FileUploadRequest(session_id=SID, selector="#f", files=[{"name": "a", "content_base64": "%%%"}])
    with pytest.raises(ValidationError, match="not valid base64"):
        await service.upload_files(session, bad.files, selector="#f")


@pytest.mark.asyncio
async def test_upload_controller_maps_validation_to_400_and_ambiguous_target_to_message():
    browser = AsyncMock()
    browser.upload_files.side_effect = ValidationError("files", "File exceeds the upload size limit")
    request = FileUploadRequest(session_id=SID, selector="#f", files=[])
    with pytest.raises(HTTPException) as exc:
        await ctl.file_upload(request, browser, SessionOperations(object()), {})
    assert exc.value.status_code == 400 and "upload size limit" in exc.value.detail["message"]
    browser.upload_files.side_effect = BrowserOperationError("file_upload", "Target matched 0 elements")
    with pytest.raises(HTTPException) as exc:
        await ctl.file_upload(request, browser, SessionOperations(object()), {})
    assert exc.value.status_code == 500 and "Target matched 0 elements" in exc.value.detail


# ---- Dialogs --------------------------------------------------------------------

def fake_dialog(kind="confirm", page=None):
    return SimpleNamespace(type=kind, message="Sure?", default_value="", page=page,
                           accept=AsyncMock(), dismiss=AsyncMock())


@pytest.mark.asyncio
async def test_unarmed_dialog_is_dismissed_and_recorded():
    page = object()
    session = SimpleNamespace(session_id=SID, metadata={}, pages={"page_0": page})
    dialog = fake_dialog("alert", page)
    await SessionService._on_dialog(session, dialog)
    dialog.dismiss.assert_awaited_once()
    dialog.accept.assert_not_awaited()
    assert session.metadata["dialogs"][-1] | {"timestamp_ms": 0} == {
        "type": "alert", "message": "Sure?", "default_value": "", "page_id": "page_0",
        "action": "dismiss", "armed": False, "prompt_text": None, "timestamp_ms": 0,
    }


@pytest.mark.asyncio
async def test_armed_prompt_accepts_once_with_text_then_reverts_to_dismiss():
    service = BrowserService()
    session = SimpleNamespace(session_id=SID, metadata={}, pages={})
    armed = await service.handle_dialog(session, "accept", "Ada")
    assert armed["armed"] == {"action": "accept", "prompt_text": "Ada"}
    first, second = fake_dialog("prompt"), fake_dialog("prompt")
    await SessionService._on_dialog(session, first)
    await SessionService._on_dialog(session, second)
    first.accept.assert_awaited_once_with("Ada")
    second.dismiss.assert_awaited_once()
    status = await service.handle_dialog(session, "status")
    assert status["armed"] is None and [d["action"] for d in status["recent_dialogs"]] == ["accept", "dismiss"]
    await service.handle_dialog(session, "dismiss")
    assert (await service.handle_dialog(session, "clear"))["armed"] is None


@pytest.mark.asyncio
async def test_dialog_history_is_bounded_and_resolution_errors_do_not_raise():
    session = SimpleNamespace(session_id=SID, metadata={}, pages={})
    for _ in range(DIALOG_HISTORY_LIMIT + 5):
        dialog = fake_dialog()
        dialog.dismiss.side_effect = RuntimeError("already handled")
        await SessionService._on_dialog(session, dialog)
    assert len(session.metadata["dialogs"]) == DIALOG_HISTORY_LIMIT


# ---- Tabs -------------------------------------------------------------------------

class FakePage:
    def __init__(self, url="about:blank"):
        self.url = url
        self.handlers = {}
        self.close = AsyncMock()

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    async def title(self):
        return "t"


def tab_session(*pages):
    registry = {f"page_{i}": page for i, page in enumerate(pages)}
    return SimpleNamespace(
        session_id=SID, pages=registry, page_locks={k: asyncio.Lock() for k in registry},
        active_page_id="page_0", page=pages[0], metadata={"next_page_number": len(pages)},
        context=SimpleNamespace(page_id="", url=None, title=None),
    )


@pytest.mark.asyncio
async def test_popup_is_adopted_once_without_stealing_selection_and_forgotten_on_close():
    first = FakePage()
    session = tab_session(first)
    popup = FakePage("https://example.com/")
    service = SessionService()
    assert service._adopt_page(session, popup) == "page_1"
    assert service._adopt_page(session, popup) == "page_1"
    assert session.active_page_id == "page_0" and set(session.pages) == {"page_0", "page_1"}
    session.active_page_id, session.page = "page_1", popup
    for handler in popup.handlers["close"]:
        handler()
    assert set(session.pages) == {"page_0"} and session.active_page_id == "page_0" and session.page is first


@pytest.mark.asyncio
async def test_popups_beyond_page_cap_are_closed(monkeypatch):
    service = SessionService()
    session = tab_session(FakePage())
    monkeypatch.setattr(get_settings(), "max_pages_per_session", 1)
    extra = FakePage()
    assert service._adopt_page(session, extra) is None
    await asyncio.sleep(0)
    extra.close.assert_awaited_once()
    assert session.metadata["closed_popups"] == 1


@pytest.mark.asyncio
async def test_manage_tabs_list_select_close_and_failures():
    first, second = FakePage("https://a.example/"), FakePage("https://b.example/")
    session = tab_session(first, second)
    sessions = SessionService()
    sessions.active_sessions[SID] = session
    sessions.session_limits = SimpleNamespace(check_limits=lambda stats: [])
    session.stats = None
    session.context.last_activity = None
    sessions._hard_expired = lambda *_: False
    service = BrowserService(session_service=sessions)

    listed = await service.manage_tabs(session, "list")
    assert [(t["page_id"], t["active"]) for t in listed["tabs"]] == [("page_0", True), ("page_1", False)]
    selected = await service.manage_tabs(session, "select", "page_1")
    assert selected["active_page_id"] == "page_1" and session.page is second
    with pytest.raises(ValidationError, match="Unknown tab"):
        await service.manage_tabs(session, "select", "page_9")
    closed = await service.manage_tabs(session, "close", "page_1")
    assert closed["active_page_id"] == "page_0" and session.page is first
    with pytest.raises(ValidationError, match="only tab"):
        await service.manage_tabs(session, "close", "page_0")


@pytest.mark.asyncio
async def test_new_tab_url_is_policy_checked_before_opening(monkeypatch, deny_private_networks):
    sessions = SimpleNamespace(create_page=AsyncMock(), register_close_hook=Mock())
    service = BrowserService(session_service=sessions)
    with pytest.raises(OutboundPolicyError):
        await service.manage_tabs(tab_session(FakePage()), "new", url="http://169.254.169.254/latest")
    sessions.create_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_session_wires_tabs_dialogs_and_context_stealth(monkeypatch):
    import services.session_service as module

    service = SessionService()
    page = Mock()
    context = AsyncMock()
    context.pages = [page]
    context.on = Mock()
    service.ensure_browser_runtime = AsyncMock()
    service._create_browser_context = AsyncMock(return_value=context)
    stealth = AsyncMock()
    monkeypatch.setattr(module, "setup_stealth_mode", stealth)
    await service.create_session(user_config={"stealth_strategy": "minimal", "persist_profile": False})
    assert {call.args[0] for call in context.on.call_args_list} == {"page", "dialog"}
    assert stealth.await_args.args[0] is context
    context.route.assert_awaited_once()


# ---- Back navigation and drag -----------------------------------------------------

@pytest.mark.asyncio
async def test_navigate_back_reports_missing_history():
    service = BrowserService()
    page = SimpleNamespace(url="https://a.example/", evaluate=AsyncMock(return_value=False), go_back=AsyncMock())
    session = SimpleNamespace(session_id=SID, active_page_id="page_0", page=page)
    with pytest.raises(ValidationError, match="No previous page"):
        await service.navigate_back(session)
    page.go_back.assert_not_awaited()
    page.evaluate.return_value = None  # engines without the Navigation API
    page.go_back.return_value = None
    with pytest.raises(ValidationError, match="No previous page"):
        await service.navigate_back(session)


@pytest.mark.asyncio
async def test_navigate_back_success():
    service = BrowserService()
    page = SimpleNamespace(url="https://a.example/two", evaluate=AsyncMock(return_value=True), title=AsyncMock(return_value="One"))

    async def go_back(**kwargs):
        page.url = "https://a.example/one"
        return SimpleNamespace(status=200)

    page.go_back = AsyncMock(side_effect=go_back)
    session = SimpleNamespace(session_id=SID, active_page_id="page_0", page=page, context=SimpleNamespace(url=None, title=None))
    result = await service.navigate_back(session, WaitUntil.LOAD, 1000)
    page.go_back.assert_awaited_once_with(wait_until="load", timeout=1000)
    assert result["url"] == "https://a.example/one" and result["status"] == 200
    assert session.context.url == "https://a.example/one"


def drag_element(box):
    return SimpleNamespace(scroll_into_view_if_needed=AsyncMock(), bounding_box=AsyncMock(return_value=box))


@pytest.mark.asyncio
async def test_drag_uses_pointer_sequence_and_always_releases(monkeypatch):
    service = BrowserService()
    mouse = SimpleNamespace(move=AsyncMock(), down=AsyncMock(), up=AsyncMock())
    session = SimpleNamespace(session_id=SID, active_page_id="page_0", page=SimpleNamespace(mouse=mouse))
    source = drag_element({"x": 0, "y": 0, "width": 10, "height": 10})
    target = drag_element({"x": 100, "y": 100, "width": 20, "height": 20})
    monkeypatch.setattr(service, "_resolve_target", AsyncMock(side_effect=[source, target]))
    result = await service.drag(session, source_selector="#a", target_selector="#b", steps=7, timeout=1000)
    assert mouse.move.await_args_list[0].args == (5, 5)
    assert mouse.move.await_args_list[-1].args == (110, 110) and mouse.move.await_args_list[-1].kwargs == {"steps": 7}
    mouse.down.assert_awaited_once()
    mouse.up.assert_awaited_once()
    assert result["to"] == {"x": 110, "y": 110}

    hidden = drag_element(None)
    mouse.up.reset_mock()
    monkeypatch.setattr(service, "_resolve_target", AsyncMock(side_effect=[source, hidden]))
    with pytest.raises(BrowserOperationError, match="Target element is not visible"):
        await service.drag(session, source_selector="#a", target_selector="#b", timeout=1000)
    mouse.up.assert_awaited_once()


@pytest.mark.asyncio
async def test_drag_requires_unique_selector():
    service = BrowserService()
    locator = SimpleNamespace(count=AsyncMock(return_value=2))
    page = SimpleNamespace(locator=Mock(return_value=locator))
    session = SimpleNamespace(session_id=SID, active_page_id="page_0", page=page)
    with pytest.raises(BrowserOperationError, match="matched 2 elements"):
        await service.drag(session, source_selector=".item", target_selector="#b", timeout=1000)


# ---- Real Chromium (skipped only when a browser cannot launch here) ----------------

@pytest.fixture
async def live(deny_private_networks):
    sessions = SessionService()
    try:
        await sessions.initialize()
        session = await sessions.create_session(user_config={"persist_profile": False, "stealth_strategy": "none"})
    except Exception as exc:  # pragma: no cover - environment dependent
        await sessions.cleanup()
        pytest.skip(f"Chromium session cannot launch in this environment: {exc}")
    service = BrowserService(session_service=sessions)
    service.initialized = True
    try:
        yield sessions, service, session
    finally:
        await sessions.cleanup()


def blocked_urls(session):
    return [sample["url"] for sample in session.metadata["blocker"]["blocked_samples"]]


@pytest.mark.asyncio
async def test_live_popup_and_new_tab_share_outbound_policy(live):
    sessions, service, session = live
    await session.page.set_content("<a id='pop' target='_blank' href='http://10.255.255.1/popup'>open</a>")
    async with session.page.expect_popup() as popup_info:
        await session.page.click("#pop")
    popup = await popup_info.value
    for _ in range(30):
        if "http://10.255.255.1/popup" in blocked_urls(session):
            break
        await asyncio.sleep(0.1)
    tabs = await service.manage_tabs(session, "list")
    assert len(tabs["tabs"]) == 2 and tabs["active_page_id"] == "page_0"
    assert any(page is popup for page in session.pages.values())
    assert "http://10.255.255.1/popup" in blocked_urls(session)

    opened = await service.manage_tabs(session, "new")
    assert session.active_page_id == opened["page_id"]
    with pytest.raises(Exception):
        await session.page.goto("http://10.255.255.1/tab", timeout=5000)
    assert "http://10.255.255.1/tab" in blocked_urls(session)
    with pytest.raises(OutboundPolicyError):
        await service.manage_tabs(session, "new", url="http://10.255.255.1/x")
    await service.manage_tabs(session, "select", page_id="page_0")
    assert session.page is session.pages["page_0"]


@pytest.mark.asyncio
async def test_live_unhandled_dialog_does_not_hang_and_armed_prompt_is_used(live):
    _, service, session = live
    page = session.page
    await page.set_content(
        "<button id='c' onclick='window.r = confirm(\"Sure?\")'>c</button>"
        "<button id='p' onclick='window.n = prompt(\"Name?\", \"x\")'>p</button>"
    )
    await asyncio.wait_for(page.click("#c", timeout=3000), 5)
    assert await page.evaluate("window.r") is False
    await service.handle_dialog(session, "accept", "Ada")
    await asyncio.wait_for(page.click("#p", timeout=3000), 5)
    assert await page.evaluate("window.n") == "Ada"
    recent = (await service.handle_dialog(session, "status"))["recent_dialogs"]
    assert [(d["type"], d["action"]) for d in recent] == [("confirm", "dismiss"), ("prompt", "accept")]


@pytest.mark.asyncio
async def test_live_upload_back_and_drag(live):
    _, service, session = live
    page = session.page
    await page.set_content(
        "<input id='f' type='file' multiple>"
        "<div id='src' draggable='true' style='width:50px;height:50px;background:red'>s</div>"
        "<div id='dst' style='width:80px;height:80px;margin-top:40px;background:blue'>d</div>"
        "<div id='knob' style='position:absolute;left:300px;top:20px;width:30px;height:30px;background:green'></div>"
        "<div id='rail' style='position:absolute;left:500px;top:20px;width:30px;height:30px'></div>"
        "<script>window.dropped=null; dst.ondragover=e=>e.preventDefault();"
        "dst.ondrop=e=>{e.preventDefault(); window.dropped=e.dataTransfer.getData('text/plain')};"
        "src.ondragstart=e=>e.dataTransfer.setData('text/plain','payload');"
        "let down=false; knob.onpointerdown=()=>down=true;"
        "document.onpointerup=e=>{if(down){window.released=e.clientX;down=false}}</script>"
    )
    spec = FileUploadRequest(session_id=SID, selector="#f", files=[{"name": "hello.txt", "content_base64": b64(b"hi")}])
    await service.upload_files(session, spec.files, selector="#f", timeout=3000)
    assert await page.evaluate("[f.files[0].name, f.files[0].size]") == ["hello.txt", 2]

    await service.drag(session, source_selector="#src", target_selector="#dst", timeout=5000)
    assert await page.evaluate("window.dropped") == "payload"
    await service.drag(session, source_selector="#knob", target_selector="#rail", timeout=5000)
    assert await page.evaluate("window.released") == 515

    with pytest.raises(ValidationError, match="No previous page"):
        await service.navigate_back(session, timeout=3000)
    # Test-only page route (checked before the context policy route) serves two documents.
    await page.route("https://parity.test/**", lambda route: route.fulfill(body="<p>ok</p>", content_type="text/html"))
    await page.goto("https://parity.test/one")
    await page.goto("https://parity.test/two")
    result = await service.navigate_back(session, timeout=5000)
    assert result["url"] == "https://parity.test/one" and result["previous_url"] == "https://parity.test/two"


@pytest.mark.asyncio
async def test_live_beforeunload_does_not_block_navigation_unless_armed(live):
    _, service, session = live
    page = session.page

    async def dirty_page():
        await page.set_content(
            "<input id='a'><script>window.onbeforeunload = e => { e.preventDefault(); return 'x'; }</script>"
        )
        await page.click("#a")
        await page.keyboard.type("hi")

    await dirty_page()
    await page.goto("data:text/html,<title>next</title>", timeout=5000)
    assert await page.title() == "next"

    await dirty_page()
    await service.handle_dialog(session, "dismiss")
    with pytest.raises(Exception):
        await page.goto("data:text/html,<title>other</title>", timeout=5000)
    assert await page.title() != "other"
