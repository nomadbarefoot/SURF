"""Browser-free regressions for injected JavaScript and capture lifetimes."""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.foundation import ValidationError
from services.browser_service import BrowserService
from utils.anti_detection import HumanMimicry, SmartWaiter


@pytest.mark.parametrize('filename', ['utils/anti_detection.py', 'services/browser_service.py'])
def test_javascript_source_is_not_interpolated(filename):
    tree = ast.parse((Path(__file__).resolve().parents[1] / filename).read_text())
    sinks = {'evaluate', 'wait_for_function', 'evaluate_handle', 'add_init_script'}
    assignments = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments.setdefault(target.id, []).append(node.value)

    def unsafe(node, seen=frozenset()):
        if isinstance(node, ast.Name) and node.id not in seen:
            return any(unsafe(value, seen | {node.id}) for value in assignments.get(node.id, []))
        if isinstance(node, ast.JoinedStr):
            return True
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            return True
        return any(unsafe(child, seen) for child in ast.iter_child_nodes(node))

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in sinks:
            source = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg in {'expression', 'script'}), None)
            assert source is None or not unsafe(source), f'{filename}:{node.lineno}'


@pytest.mark.asyncio
@pytest.mark.parametrize('selector', ['[title="a\'b"]', "x'); alert(1); //"])
async def test_selectors_are_arguments(selector, monkeypatch):
    page = SimpleNamespace(evaluate=AsyncMock(return_value='button'), wait_for_selector=AsyncMock(), wait_for_function=AsyncMock())
    monkeypatch.setattr(HumanMimicry, 'gaussian_delay', AsyncMock())
    await HumanMimicry.element_specific_timing(page, selector, 'click')
    source, argument = page.evaluate.call_args.args
    assert argument == selector
    assert selector not in source
    assert await SmartWaiter.wait_for_dynamic_content(page, selector)
    assert page.wait_for_function.call_args.kwargs['arg'] == selector
    assert selector not in page.wait_for_function.call_args.args[0]


@pytest.mark.asyncio
async def test_scroll_offsets(monkeypatch):
    service = BrowserService()
    element = SimpleNamespace(page=SimpleNamespace(evaluate=AsyncMock()), scroll_into_view_if_needed=AsyncMock())
    monkeypatch.setattr('services.browser_service.random_delay', AsyncMock())
    with pytest.raises(ValidationError):
        await service._perform_scroll(element, 'alert(1)', {})
    element.page.evaluate.assert_not_called()
    await service._perform_scroll(element, '120', {})
    element.page.evaluate.assert_awaited_once_with('offset => window.scrollBy(0, offset)', 120)
    service.initialized = True
    with pytest.raises(ValidationError):
        await service.scroll_page(SimpleNamespace(), amount='alert(1)')


@pytest.mark.asyncio
@pytest.mark.parametrize('cleanup', ['stop', 'session', 'service', 'replace'])
async def test_capture_is_bounded_and_removed(cleanup, monkeypatch):
    service = BrowserService()
    page = SimpleNamespace(on=Mock(), remove_listener=Mock())
    session = SimpleNamespace(session_id='test')
    monkeypatch.setattr(service, '_get_page_from_session', lambda _: page)
    monkeypatch.setattr('services.browser_service.resource_monitor.stop_monitoring', Mock())
    await service.start_network_capture(session)
    capture = service.network_captures['test']
    for _ in range(510):
        capture['handler'](None)
    assert len(capture['tasks']) == 500
    tasks = list(capture['tasks'])
    if cleanup == 'stop':
        await service.stop_network_capture(session)
    elif cleanup == 'session':
        service.cleanup_session('test')
    elif cleanup == 'replace':
        await service.start_network_capture(session)
    else:
        await service.cleanup()
    page.remove_listener.assert_called_once_with('response', capture['handler'])
    assert not capture['enabled']
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0)
    assert not capture['tasks']


@pytest.mark.asyncio
async def test_completed_capture_tasks_are_discarded(monkeypatch):
    service = BrowserService()
    page = SimpleNamespace(on=Mock(), remove_listener=Mock())
    session = SimpleNamespace(session_id='test')
    monkeypatch.setattr(service, '_get_page_from_session', lambda _: page)
    monkeypatch.setattr(service, '_network_response_matches', lambda *_: False)
    await service.start_network_capture(session)
    capture = service.network_captures['test']
    capture['handler'](None)
    await asyncio.gather(*capture['tasks'])
    await asyncio.sleep(0)
    assert not capture['tasks']
    await service.stop_network_capture(session)


@pytest.mark.asyncio
async def test_fingerprint_platform_is_serialized():
    import json
    from utils.anti_detection import FingerprintMasker

    platform = "x'; alert(1); //"
    page = SimpleNamespace(add_init_script=AsyncMock())
    await FingerprintMasker.mask_fingerprint(page, {'platform': platform})
    source = page.add_init_script.call_args.args[0]
    assert 'get: () => ' + json.dumps(platform) + ',' in source
    assert '__SURF_PLATFORM__' not in source
