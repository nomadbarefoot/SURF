"""Pinned egress, TLS identity and bounded response lifetime regression tests."""
from types import SimpleNamespace
import ssl
import sys
from unittest.mock import AsyncMock, Mock, patch

import httpcore
import pytest

from config import get_settings
from core.foundation import ResourceLimitError
from services.fetch_service import FetchService
from services.outbound_policy import OutboundPolicy, OutboundPolicyError, ValidatedTarget


def target(url="https://rebind.example/start", address="8.8.8.8"):
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    return ValidatedTarget(url, parts.scheme, parts.hostname, parts.port or 443, (address,))


@pytest.mark.asyncio
async def test_httpx_pins_each_hop_and_preserves_tls_identity(deny_private_networks):
    """Simulate DNS changing after validation, at the network connect boundary."""
    policy = OutboundPolicy()
    policy._resolve = AsyncMock(side_effect=[("8.8.8.8",), ("1.1.1.1",), ("1.1.1.1",)])
    connections, tls, writes = [], [], []
    replies = [
        b"HTTP/1.1 302 Found\r\nLocation: https://next.example/end\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
    ]

    class Stream(httpcore.AsyncNetworkStream):
        def __init__(self, reply):
            self.reply = reply

        async def read(self, max_bytes, timeout=None):
            reply, self.reply = self.reply, b""
            return reply

        async def write(self, buffer, timeout=None):
            writes.append(bytes(buffer))

        async def aclose(self):
            pass

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            tls.append((ssl_context, server_hostname))
            return self

        def get_extra_info(self, info):
            return None

    async def connect_tcp(_backend, host, port, **kwargs):
        # A second lookup of either original hostname now yields loopback.
        resolved = "127.0.0.1" if host.endswith(".example") else host
        connections.append(resolved)
        return Stream(replies.pop(0))

    with patch("services.fetch_service.get_outbound_policy", return_value=policy), patch(
        "httpcore._backends.auto.AutoBackend.connect_tcp", new=connect_tcp
    ):
        result = await FetchService()._request_with_redirects(
            "httpx", "GET", "https://rebind.example/start", {"Host": "attacker.example"},
            None, None, None, 1000, None, None, None,
        )
    assert connections == ["8.8.8.8", "1.1.1.1"]
    assert [name for _, name in tls] == ["rebind.example", "next.example"]
    assert all(ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED for ctx, _ in tls)
    wire = b"".join(writes).lower()
    assert b"host: rebind.example" in wire and b"host: next.example" in wire
    assert b"attacker.example" not in wire
    assert result["url"] == "https://next.example/end"
    assert result["text"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,headers,body,error", [
    (200, {"Content-Length": "6"}, b"123456", ResourceLimitError),
    (302, {"Location": "/next"}, b"", None),
    (200, {}, b"123456", ResourceLimitError),
    (200, {}, RuntimeError("read failed"), RuntimeError),
])
async def test_browser_limits_and_disposes(monkeypatch, status, headers, body, error):
    monkeypatch.setattr(get_settings(), "max_response_size", 5)
    response = SimpleNamespace(
        status=status, url="https://example.com", headers=headers,
        body=AsyncMock(), dispose=AsyncMock(),
    )
    if isinstance(body, Exception):
        response.body.side_effect = body
    else:
        response.body.return_value = body
    context = SimpleNamespace(request=SimpleNamespace(fetch=AsyncMock(return_value=response)))
    operation = FetchService()._request_browser_context(
        context, "GET", response.url, None, None, None, None, 1000,
    )
    if error:
        with pytest.raises(error):
            await operation
    else:
        await operation
    response.dispose.assert_awaited_once()
    if "Content-Length" in headers:
        response.body.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["8.8.8.8", "2606:4700:4700::1111"])
async def test_curl_resolve_preserves_hostname_and_verification(address):
    from curl_cffi import CurlOpt

    session = AsyncMock()
    session.__aenter__.return_value = session
    response = SimpleNamespace(status_code=200, url="https://rebind.example/start", headers={})

    async def request(method, url, **kwargs):
        assert url == response.url  # libcurl uses this hostname for Host and TLS.
        assert kwargs["allow_redirects"] is False
        assert kwargs["content_callback"](b"ok") == 2
        return response

    session.request.side_effect = request
    with patch("curl_cffi.requests.AsyncSession", return_value=session) as factory:
        result = await FetchService()._request_curl_cffi(
            "GET", response.url, None, None, None, None, 1000, None, None,
            target(address=address),
        )
    options = factory.call_args.kwargs
    literal = f"[{address}]" if ":" in address else address
    assert options["curl_options"][CurlOpt.RESOLVE] == [f"rebind.example:443:{literal}"]
    assert options["curl_options"][CurlOpt.PROXY] == ""
    assert options["verify"] is True and options["trust_env"] is False
    assert result["text"] == "ok"


@pytest.mark.asyncio
async def test_curl_callback_aborts_and_preserves_limit_error(monkeypatch):
    from curl_cffi.curl import CURL_WRITEFUNC_ERROR

    monkeypatch.setattr(get_settings(), "max_response_size", 5)
    session = AsyncMock()
    session.__aenter__.return_value = session

    async def request(*args, **kwargs):
        collect = kwargs["content_callback"]
        assert collect(b"1234") == 4
        assert collect(b"56") == CURL_WRITEFUNC_ERROR
        raise RuntimeError("curl write aborted")

    session.request.side_effect = request
    with patch("curl_cffi.requests.AsyncSession", return_value=session):
        with pytest.raises(ResourceLimitError):
            await FetchService()._request_curl_cffi(
                "GET", "https://rebind.example/start", None, None, None, None,
                1000, None, None, target(),
            )


@pytest.mark.asyncio
async def test_httpx_stream_stops_at_limit(monkeypatch):
    import httpx

    monkeypatch.setattr(get_settings(), "max_response_size", 5)
    chunks, closed = [], []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in (b"1234", b"56", b"never read"):
                chunks.append(chunk)
                yield chunk

        async def aclose(self):
            closed.append(True)

    async def handle(*args):
        return httpx.Response(200, stream=Body())

    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", new=handle):
        with pytest.raises(ResourceLimitError):
            await FetchService()._request_httpx(
                "GET", "https://rebind.example/start", None, None, None, None,
                1000, None, target(),
            )
    assert chunks == [b"1234", b"56"]
    assert closed == [True]


@pytest.mark.asyncio
async def test_cloudscraper_rejects_private_peer_and_closes(deny_private_networks, monkeypatch):
    monkeypatch.setattr(get_settings(), "outbound_allowed_hosts", [])
    response = Mock()
    response.raw._connection.sock.getpeername.return_value = ("127.0.0.1", 443)
    scraper = Mock()
    scraper.request.return_value = response
    with patch.dict(sys.modules, {"cloudscraper": SimpleNamespace(create_scraper=lambda: scraper)}):
        with pytest.raises(OutboundPolicyError):
            await FetchService()._request_cloudscraper(
                "GET", "https://rebind.example/start", None, None, None, None, 1000, None,
            )
    response.iter_content.assert_not_called()
    response.close.assert_called_once()
    scraper.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("url,hostname", [
    ("https://rebind.example.:8443/start", "rebind.example"),
    ("https://bücher.example:8443/start", "xn--bcher-kva.example"),
])
async def test_curl_normalizes_resolve_key_to_url_hostname(url, hostname):
    from curl_cffi import CurlOpt

    validated = target(url)
    validated = ValidatedTarget(url, "https", validated.host.rstrip("."), 8443, validated.addresses)
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.request.return_value = SimpleNamespace(status_code=200, url=url, headers={})
    with patch("curl_cffi.requests.AsyncSession", return_value=session) as factory:
        await FetchService()._request_curl_cffi(
            "GET", url, None, None, None, None, 1000, None, None, validated,
        )
    assert session.request.call_args.args[1] == f"https://{hostname}:8443/start"
    assert factory.call_args.kwargs["curl_options"][CurlOpt.RESOLVE] == [
        f"{hostname}:8443:8.8.8.8"
    ]
