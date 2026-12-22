"""Real-Chromium smoke test for the live view (skipped without a browser)."""
import asyncio
import json
import os
import urllib.parse

import pytest
from fastapi import FastAPI

from config import get_settings
from controllers import live_controller
from services.session_service import SessionService

KEY = "k" * 40
PAGE = """<body style="margin:0">
<input id=box style="position:absolute;left:20px;top:20px;width:200px;height:30px">
<p id=para style="position:absolute;left:20px;top:100px;margin:0;font:24px monospace">alpha bravo charlie</p>
</body>"""


class WsDriver:
    """Minimal in-loop ASGI websocket client (no sockets needed)."""

    def __init__(self, app, path, headers):
        self.to_app, self.from_app = asyncio.Queue(), asyncio.Queue()
        scope = {
            "type": "websocket", "path": path, "raw_path": path.encode(), "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "subprotocols": [], "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 17777),
            "scheme": "ws", "root_path": "", "app": app, "http_version": "1.1",
        }
        self.task = asyncio.create_task(app(scope, self.to_app.get, self.from_app.put))

    async def start(self):
        await self.to_app.put({"type": "websocket.connect"})
        msg = await asyncio.wait_for(self.from_app.get(), 10)
        assert msg["type"] == "websocket.accept", msg

    async def send(self, obj):
        await self.to_app.put({"type": "websocket.receive", "text": json.dumps(obj)})

    async def recv(self, timeout=10):
        return await asyncio.wait_for(self.from_app.get(), timeout)

    async def until(self, predicate, timeout=10):
        async def loop():
            while True:
                msg = await self.from_app.get()
                if predicate(msg):
                    return msg
        return await asyncio.wait_for(loop(), timeout)

    async def disconnect(self):
        await self.to_app.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 10)


async def test_live_view_real_chromium(allow_private_networks, monkeypatch):
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        if not os.path.exists(pw.chromium.executable_path):
            pytest.skip("Playwright Chromium is not installed")
    monkeypatch.setattr(get_settings(), "browse_key", KEY)
    service = SessionService()
    await service.initialize()

    async def get_service():
        return service

    monkeypatch.setattr(live_controller, "get_session_service", get_service)
    app = FastAPI()
    app.include_router(live_controller.router, prefix="/sessions")
    try:
        try:
            session = await service.create_session(
                {"live": True, "headed": False, "persist_profile": False,
                 "viewport": {"width": 800, "height": 600}}
            )
        except Exception as exc:  # launch blocked by host sandbox, etc.
            pytest.skip(f"Chromium could not launch: {exc}")
        page = session.page
        await page.goto("data:text/html," + urllib.parse.quote(PAGE))

        ws = WsDriver(app, f"/sessions/{session.session_id}/live",
                      {"host": "127.0.0.1:17777", "authorization": f"Bearer {KEY}"})
        await ws.start()
        # at least one JPEG frame, preceded by its metadata event
        frame = await ws.until(lambda m: m.get("bytes"))
        assert frame["bytes"][:2] == b"\xff\xd8"

        # click into the input and type
        for action in ("down", "up"):
            await ws.send({"type": "mouse", "action": action, "x": 60, "y": 35})
        for ch in "hi!":
            await ws.send({"type": "key", "action": "down", "key": ch, "text": ch})
            await ws.send({"type": "key", "action": "up", "key": ch})
        for _ in range(50):
            if await page.input_value("#box") == "hi!":
                break
            await asyncio.sleep(0.1)
        assert await page.input_value("#box") == "hi!"

        # select-all shortcut + backspace clears it
        await ws.send({"type": "key", "action": "down", "key": "a", "modifiers": ["Control"]})
        await ws.send({"type": "key", "action": "down", "key": "Backspace"})
        for _ in range(50):
            if await page.input_value("#box") == "":
                break
            await asyncio.sleep(0.1)
        assert await page.input_value("#box") == ""

        # double-click selects a word; H highlights it and it is reported
        for action in ("down", "up"):
            await ws.send({"type": "mouse", "action": action, "x": 40, "y": 112, "clickCount": 2})
        await asyncio.sleep(0.3)
        await ws.send({"type": "selection"})
        sel = await ws.until(lambda m: "text" in m and "selection" in m["text"])
        assert json.loads(sel["text"])["text"].strip() == "alpha"
        await ws.send({"type": "key", "action": "down", "key": "h", "text": "h"})
        evt = await ws.until(
            lambda m: "text" in m and '"highlights"' in m["text"] and '"alpha"' in m["text"]
        )
        assert json.loads(evt["text"])["highlights"][0]["text"] == "alpha"

        await ws.disconnect()
        # disconnect must not close the session
        assert session.session_id in service.active_sessions
        assert not page.is_closed()
    finally:
        await service.cleanup()
