"""Loopback SOCKS5 proxy for policy-checked, address-pinned browser TCP connections."""

import asyncio
import ipaddress
import re
import ssl
from urllib.parse import urlsplit

from python_socks import ProxyError, ProxyType
from python_socks.async_.asyncio.v2 import Proxy
from contextlib import suppress

from services.outbound_policy import OutboundPolicyError, get_outbound_policy


async def _destination(reader, allow_local=False):
    version, command, reserved, kind = await reader.readexactly(4)
    if (version, command, reserved) != (5, 1, 0):
        raise ValueError("Expected SOCKS5 CONNECT")
    if kind == 3:
        length = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(length)).decode("ascii")
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", host):
            raise ValueError("Invalid DNS name")
    elif kind in (1, 4):
        address = ipaddress.ip_address(await reader.readexactly(4 if kind == 1 else 16))
        host = f"[{address}]" if address.version == 6 else str(address)
    else:
        raise ValueError("Invalid SOCKS address type")
    port = int.from_bytes(await reader.readexactly(2), "big")
    return await get_outbound_policy().validate(f"http://{host}:{port}", allow_local=allow_local)


async def _pipe(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


class BrowserEgress:
    def __init__(self, upstream_proxy=None, allow_local=False):
        self.upstream_proxy = upstream_proxy
        self.allow_local = allow_local
        self.server = None
        self.clients = set()
        self.lock = asyncio.Lock()

    async def proxy(self):
        async with self.lock:
            if self.server is None:
                self.server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
            port = self.server.sockets[0].getsockname()[1]
            return {"server": f"socks5://127.0.0.1:{port}"}

    def _accept(self, reader, writer):
        task = asyncio.create_task(self._serve(reader, writer))
        self.clients.add(task)
        task.add_done_callback(self.clients.discard)

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        clients = list(self.clients)
        for client in clients:
            client.cancel()
        await asyncio.gather(*clients, return_exceptions=True)

    async def _connect(self, address, port):
        if not self.upstream_proxy:
            return await asyncio.open_connection(address, port)

        # Only the trusted server profile selects the upstream. It receives
        # the approved numeric destination for every tunnel, including redirects.
        config = self.upstream_proxy
        server = urlsplit(config["server"])
        types = {"http": ProxyType.HTTP, "https": ProxyType.HTTP, "socks5": ProxyType.SOCKS5}
        if server.scheme not in types or not server.hostname:
            raise ValueError("Unsupported upstream proxy")
        tunnel = Proxy(types[server.scheme], server.hostname,
                       server.port or {"http": 80, "https": 443, "socks5": 1080}[server.scheme],
                       username=config.get("username"), password=config.get("password"),
                       proxy_ssl=ssl.create_default_context() if server.scheme == "https" else None)
        stream = await tunnel.connect(address, port)
        return stream.reader, stream.writer

    async def _serve(self, reader, writer):
        upstream = None
        try:
            async with asyncio.timeout(15):
                version, count = await reader.readexactly(2)
                methods = await reader.readexactly(count)
                if version != 5 or 0 not in methods:
                    writer.write(bytes([5, 255]))
                    return
                writer.write(bytes([5, 0]))
                target = await _destination(reader, self.allow_local)
                for address in target.addresses:
                    try:
                        remote, upstream = await self._connect(address, target.port)
                        break
                    except (OSError, ProxyError):
                        continue
                if upstream is None:
                    raise ConnectionError("No reachable address")
            writer.write(bytes([5, 0, 0, 1]) + bytes(6))
            try:
                async with asyncio.TaskGroup() as pipes:
                    pipes.create_task(_pipe(reader, upstream))
                    pipes.create_task(_pipe(remote, writer))
            except* OSError:
                pass
        except (ValueError, OutboundPolicyError, OSError, EOFError):
            if upstream is None:
                writer.write(bytes([5, 2, 0, 1]) + bytes(6))
        finally:
            for stream in (upstream, writer):
                if stream:
                    stream.close()
                    with suppress(OSError):
                        await stream.wait_closed()
