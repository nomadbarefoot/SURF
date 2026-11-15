"""Regression coverage for controller admission and outbound filter downloads."""
from contextlib import asynccontextmanager
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import HTTPException

from controllers.browser_controller import _execute_operation, navigate
from controllers.browse_controller import browse
from controllers.fetch_controller import fetch_request
from controllers.search_controller import search_extract, search_query
from models.schemas import BrowseRequest, FetchRequest, NavigateRequest, SearchExtractRequest, SearchRequest
from services.adblock_service import AdblockService, FALLBACK_FILTERS
from services.outbound_policy import OutboundPolicy, OutboundPolicyError
from services.request_guard import RequestGuard, _normalized_url, admit_request


@pytest.mark.parametrize('url', [
    'https://EXAMPLE.com/phishing%2Dkit',
    'https://example.com/?q=phishing%20kit',
    'https://example.com/?q=phishing+kit',
])
def test_encoded_url_is_blocked(url):
    with pytest.raises(HTTPException) as exc:
        admit_request(url=url)
    assert exc.value.status_code == 403


def test_matching_view_normalizes_host_and_preserves_userinfo():
    assert _normalized_url('https://USER@EXAMPLE.COM:443/a%2Db?q=one+two') == (
        'https://USER@example.com:443/a-b?q=one two'
    )


def test_missing_rules_fail_at_construction_and_module_import(tmp_path):
    with pytest.raises(FileNotFoundError):
        RequestGuard(tmp_path / 'missing.yaml')
    with patch.object(Path, 'exists', return_value=False):
        with pytest.raises(FileNotFoundError):
            runpy.run_path('services/request_guard.py')


@pytest.mark.asyncio
@pytest.mark.parametrize('endpoint', ['navigate', 'browse', 'fetch', 'extract', 'query'])
async def test_controllers_reject_before_service_work(endpoint):
    service = AsyncMock()
    session_service = Mock()
    url = 'https://example.com/phishing%2Dkit'
    guard = RequestGuard()
    calls = {
        'navigate': lambda: navigate(NavigateRequest(session_id='sess_test', url=url), service, session_service, {}),
        'browse': lambda: browse(BrowseRequest(url=url), service, {}),
        'fetch': lambda: fetch_request(FetchRequest(url='https://example.com/?existing=1', params={'q': 'phishing kit'}), service, session_service, service, guard, {}),
        'extract': lambda: search_extract(SearchExtractRequest(urls=[url]), service, guard, {}),
        'query': lambda: search_query(SearchRequest(query='phishing kit'), service, guard, {}),
    }
    with pytest.raises(HTTPException) as exc:
        await calls[endpoint]()
    assert exc.value.status_code == 403
    assert not service.mock_calls
    assert not session_service.mock_calls


@pytest.mark.asyncio
async def test_batch_navigation_rejects_encoded_path():
    service = AsyncMock()
    result = await _execute_operation(
        {'type': 'navigate', 'url': 'https://example.com/phishing%2Dkit'}, None, service,
    )
    assert result['success'] is False
    assert '403' in result['error']
    service.navigate_to_url.assert_not_awaited()


class Sessions:
    @asynccontextmanager
    async def session_operation(self, *_):
        yield SimpleNamespace(context_obj=object())


@pytest.mark.asyncio
@pytest.mark.parametrize('profile,session_id,method,blocked', [
    ('browse', 's', 'POST', True),
    ('browse', 's', 'DELETE', True),
    ('browse', 's', 'GET', False),
    ('browse', 's', 'HEAD', False),
    ('browse', None, 'POST', False),
    ('ui', 's', 'POST', False),
])
async def test_browse_session_fetch_is_read_only(profile, session_id, method, blocked):
    service = AsyncMock()
    service.request.return_value = {'status': 200, 'url': 'https://example.com/'}
    call = fetch_request(
        FetchRequest(url='https://example.com/', method=method, session_id=session_id),
        service, Sessions(), Mock(), RequestGuard(), {'profile': profile},
    )
    if blocked:
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 403
        service.request.assert_not_awaited()
    else:
        assert (await call).success
        service.request.assert_awaited_once()


@pytest.mark.parametrize('address,public', [
    ('::127.0.0.1', False), ('::ffff:0:127.0.0.1', False),
    ('::ffff:127.0.0.1', False), ('::10.0.0.1', False),
    ('::ffff:0:10.0.0.1', False), ('::', False), ('::1', False),
    ('8.8.8.8', True), ('::ffff:8.8.8.8', True),
    ('::8.8.8.8', True), ('::ffff:0:8.8.8.8', True),
    ('2606:4700:4700::1111', True),
])
def test_embedded_ipv4_policy(address, public):
    assert OutboundPolicy._is_public(address) is public


@pytest.mark.asyncio
@pytest.mark.parametrize('redirect_host', ['127.0.0.1', '[::127.0.0.1]', '[::ffff:0:127.0.0.1]'])
async def test_filter_redirect_private_target_rejected(monkeypatch, deny_private_networks, redirect_host):
    from config import get_settings
    monkeypatch.setattr(get_settings(), 'outbound_allowed_hosts', [])
    seen = []

    def respond(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={'location': f'http://{redirect_host}/filters'})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    assert await AdblockService()._download_filter_list('https://8.8.8.8/filters') is None
    assert seen == ['https://8.8.8.8/filters']


@pytest.mark.asyncio
@pytest.mark.parametrize('redirects,success', [(0, True), (5, True), (6, False)])
async def test_filter_redirect_limit_and_validation(monkeypatch, redirects, success):
    policy = AsyncMock()
    seen = []

    def respond(request):
        seen.append(str(request.url))
        if len(seen) <= redirects:
            return httpx.Response(302, headers={'location': f'/hop{len(seen)}'})
        return httpx.Response(200, text='||ads.example^')

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr('services.adblock_service.get_outbound_policy', lambda: policy)
    result = await AdblockService()._download_filter_list('https://example.com/filters')
    assert result == ('||ads.example^' if success else None)
    assert [call.args[0] for call in policy.validate.await_args_list] == seen
    assert len(seen) <= 6


@pytest.mark.asyncio
async def test_filter_initial_target_denied_and_fallback_preserved(monkeypatch, tmp_path):
    from services.adblock_service import settings
    policy = AsyncMock()
    policy.validate.side_effect = OutboundPolicyError('blocked')
    monkeypatch.setattr('services.adblock_service.get_outbound_policy', lambda: policy)
    monkeypatch.setattr(settings, 'adblock_filter_urls', ['http://127.0.0.1/filters'])
    monkeypatch.setattr(settings, 'adblock_cache_dir', str(tmp_path))
    with patch.object(httpx.AsyncClient, 'get', new_callable=AsyncMock) as get:
        service = AdblockService()
        assert await service._load_filters() == FALLBACK_FILTERS
        get.assert_not_awaited()
        assert service.filter_sources == ['fallback']
