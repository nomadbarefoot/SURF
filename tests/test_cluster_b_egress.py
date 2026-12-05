"""WebSocket policy enforcement and installed Chromium redirect characterization."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import async_playwright

from config import get_settings
from services.outbound_policy import OutboundResolutionError
from services.session_service import SessionService


@pytest.fixture
def public_only(deny_private_networks, monkeypatch):
    monkeypatch.setattr(get_settings(), "outbound_allowed_hosts", [])


@pytest.mark.parametrize("url", ["ws://127.0.0.1/socket", "wss://127.0.0.1/socket", "ws://[::1]/socket"])
async def test_private_websocket_blocked(public_only, url):
    route = SimpleNamespace(url=url, close=AsyncMock(), connect_to_server=Mock())
    await SessionService()._handle_web_socket(route)
    route.close.assert_awaited_once_with(code=1008, reason="Outbound target blocked")
    route.connect_to_server.assert_not_called()


async def test_public_websocket_connects(public_only):
    route = SimpleNamespace(url="wss://8.8.8.8/socket", close=AsyncMock(), connect_to_server=Mock())
    await SessionService()._handle_web_socket(route)
    route.connect_to_server.assert_called_once_with()
    route.close.assert_not_awaited()


async def test_websocket_dns_failure_blocks(monkeypatch):
    policy = SimpleNamespace(validate=AsyncMock(side_effect=OutboundResolutionError("DNS failed")))
    monkeypatch.setattr("services.session_service.get_outbound_policy", lambda: policy)
    route = SimpleNamespace(url="wss://missing.example/socket", close=AsyncMock(), connect_to_server=Mock())
    await SessionService()._handle_web_socket(route)
    route.connect_to_server.assert_not_called()
    route.close.assert_awaited_once()


@asynccontextmanager
async def local_http_server():
    received = []

    async def handle(reader, writer):
        header = await reader.readuntil(b"\r\n\r\n")
        received.append(header.split(b" ")[1].decode())
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", received
    finally:
        server.close()
        await server.wait_closed()


async def test_installed_chromium_fulfilled_redirect_does_not_reenter_handler():
    """A fulfilled 3xx cannot safely implement per-hop egress checks in this SDK."""
    async with local_http_server() as (base, received), async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context = await browser.new_context()
            routed = []

            async def handle(route):
                routed.append(route.request.url)
                await route.fulfill(status=302, headers={"location": f"{base}/next"})

            await context.route("**/*", handle)
            page = await context.new_page()
            response = await page.goto(f"{base}/start")
            assert response.status == 200
            assert routed == [f"{base}/start"]
            assert received == ["/next"]
        finally:
            await browser.close()


async def test_installed_chromium_private_websocket_never_connects(public_only):
    async with local_http_server() as (base, received), async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context = await browser.new_context()
            await context.route_web_socket("**/*", SessionService()._handle_web_socket)
            page = await context.new_page()
            await page.goto("about:blank")
            result = await page.evaluate("""url => new Promise(resolve => {
                const socket = new WebSocket(url);
                socket.onclose = event => resolve(event.code);
                socket.onopen = () => resolve('unexpected connection');
            })""", base.replace("http:", "ws:") + "/socket")
            assert result == 1008
            assert received == []
        finally:
            await browser.close()


async def test_browser_policy_proxy_enforces_destination_before_connect(public_only, monkeypatch):
    from playwright.async_api import Error
    from models.schemas import SessionConfig

    service = SessionService()
    async with local_http_server() as (base, received), async_playwright() as playwright:
        service.playwright = playwright
        try:
            context = await service._create_browser_context(SessionConfig(headed=False, persist_profile=False), "egress-test")
            page = await context.new_page()
            # A fulfilled redirect exercises the transport beneath Playwright routing.
            await page.route("https://source.example/", lambda route: route.fulfill(
                status=302, headers={"location": base + "/blocked"}
            ))
            with pytest.raises(Error):
                await page.goto("https://source.example/")
            assert received == []
            monkeypatch.setattr(get_settings(), "outbound_allowed_hosts", ["127.0.0.1"])
            page = await context.new_page()
            response = await page.goto(base + "/allowed")
            assert response.status == 200
            assert "/allowed" in received
        finally:
            await service._shutdown_browser_runtime("test")


async def test_trusted_http_proxy_receives_only_pinned_destination(public_only, monkeypatch):
    from services.browser_egress import BrowserEgress
    from services.outbound_policy import get_outbound_policy

    received = []
    async def accept(reader, writer):
        received.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    async with server:
        relay = BrowserEgress({"server": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"})
        try:
            local = await relay.proxy()
            from python_socks.async_.asyncio.v2 import Proxy
            from python_socks import ProxyError
            client = Proxy.from_url(local["server"])
            with pytest.raises(ProxyError):
                await client.connect("127.0.0.1", 443)
            assert received == []
            monkeypatch.setattr(get_outbound_policy(), "_resolve", AsyncMock(return_value=("8.8.8.8",)))
            stream = await client.connect("example.org", 443)
            await stream.close()
            assert received[0].startswith(b"CONNECT 8.8.8.8:443 HTTP/")
        finally:
            await relay.close()
