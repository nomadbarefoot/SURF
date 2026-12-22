"""Live view: CDP screencast + input relay + page highlighter for SURF sessions."""

from __future__ import annotations

import asyncio
import base64
import time
from contextlib import asynccontextmanager, suppress
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urldefrag

import structlog

from models.live_schemas import (
    InsertTextMessage, KeyMessage, MouseMessage, NavMessage, ScreencastMessage,
    ViewportMessage, WheelMessage, modifier_mask,
)
from services.outbound_policy import (
    OutboundPolicyError, get_outbound_policy, local_access_enabled, rewrite_local_url,
)

logger = structlog.get_logger()

# --------------------------------------------------------------------------
# Highlighter (injected with add_init_script on sessions created with live=true)
# --------------------------------------------------------------------------

HIGHLIGHTER_JS = r"""
(() => {
  if (window.top !== window || window.__surfHL) return;
  if (!(window.CSS && CSS.highlights && window.Highlight)) return;
  const items = [];
  const hl = new Highlight();
  CSS.highlights.set('surf-hl', hl);
  try {
    const sheet = new CSSStyleSheet();
    sheet.replaceSync('::highlight(surf-hl){background-color:#ffd54f;color:#000}');
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
  } catch (e) {}
  const CTX = 32, RETRY_MS = 10000;
  let seq = 0, btn = null;
  let pending = [];       // stored highlights whose text is not on the page (yet)
  let restored = false;   // never report before restoring: an empty report deletes
  let observer = null, timer = 0, stopTimer = 0, visit = 0;
  const pageUrl = () => location.href.split('#')[0];
  let currentUrl = pageUrl();
  const report = () => {
    if (!restored) return;
    try {
      if (window.__surfHighlightReport) window.__surfHighlightReport({
        url: location.href, title: document.title,
        highlights: [...items, ...pending].map(
          i => ({id: i.id, text: i.text, before: i.before, after: i.after, start: i.start})),
      });
    } catch (e) {}
  };
  const overlaps = (a, b) =>
    a.compareBoundaryPoints(Range.END_TO_START, b) < 0 &&
    a.compareBoundaryPoints(Range.START_TO_END, b) > 0;
  const drop = (it) => {
    hl.delete(it.range); items.splice(items.indexOf(it), 1);
  };
  // Concatenated page text plus the offset of each text node within it.
  const textIndex = () => {
    const nodes = []; let full = '';
    if (document.body) {
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
        acceptNode: n => n.parentElement && n.parentElement.closest('script,style,noscript,[data-surf-hl-btn]')
          ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT,
      });
      while (walker.nextNode()) {
        nodes.push({node: walker.currentNode, start: full.length});
        full += walker.currentNode.data;
      }
    }
    return {nodes, full};
  };
  const anchor = (range, text) => {
    const {nodes, full} = textIndex();
    const first = nodes.find(n => range.intersectsNode(n.node) &&
      !(n.node === range.startContainer && range.startOffset === n.node.length));
    if (!first) return {before: '', after: '', start: 0};
    const from = first.start + (first.node === range.startContainer ? range.startOffset : 0);
    const start = Math.max(0, full.indexOf(text, from));
    const end = start + text.length;
    return {before: full.slice(Math.max(0, start - CTX), start), after: full.slice(end, end + CTX), start};
  };
  // Best occurrence: most matching context, then closest to the original offset.
  const locate = (it, {nodes, full}) => {
    let best = -1, bestScore = -1, bestGap = Infinity;
    for (let at = full.indexOf(it.text); at >= 0; at = full.indexOf(it.text, at + 1)) {
      const end = at + it.text.length;
      const score = (full.slice(Math.max(0, at - CTX), at) === it.before ? 1 : 0) +
        (full.slice(end, end + CTX) === it.after ? 1 : 0);
      const gap = Math.abs(at - it.start);
      if (score > bestScore || (score === bestScore && gap < bestGap)) {
        best = at; bestScore = score; bestGap = gap;
      }
    }
    if (best < 0) return null;
    const end = best + it.text.length;
    const a = nodes.findLast(n => n.start <= best), b = nodes.findLast(n => n.start < end);
    const range = document.createRange();
    range.setStart(a.node, best - a.start);
    range.setEnd(b.node, end - b.start);
    return range;
  };
  const paint = () => {
    // A re-render collapses live ranges; queue those to be found again.
    items.filter(i => i.range.collapsed).forEach(i => { drop(i); pending.push(i); });
    if (!pending.length) return;
    const index = textIndex();
    pending = pending.filter(it => {
      const range = locate(it, index);
      if (!range) return true;
      it.range = range; items.push(it); hl.add(range);
      return false;
    });
  };
  const stopWatching = () => {
    if (observer) observer.disconnect();
    clearTimeout(timer); clearTimeout(stopTimer);
    observer = null; timer = 0;
  };
  const restore = async () => {
    const mine = ++visit;
    restored = false; stopWatching();
    items.slice().forEach(drop); pending = [];
    let stored;
    try { stored = await window.__surfHighlightRestore(); } catch (e) { stored = null; }
    if (mine !== visit) return;
    pending = (stored || []).map(h => ({...h, id: 'h' + (++seq)}));
    restored = true;
    if (!pending.length) return;
    paint(); report();
    observer = new MutationObserver(() => {
      if (!timer) timer = setTimeout(() => { timer = 0; paint(); }, 200);
    });
    observer.observe(document.documentElement, {childList: true, subtree: true, characterData: true});
    stopTimer = setTimeout(stopWatching, RETRY_MS);
  };
  const editable = (el) => !!el && (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || el.isContentEditable);
  const toggle = () => {
    const sel = getSelection();
    if (!sel || !sel.rangeCount) return false;
    const r = sel.getRangeAt(0);
    let hit;
    if (r.collapsed) {
      hit = items.filter(i => { try { return i.range.isPointInRange(r.startContainer, r.startOffset); } catch (e) { return false; } });
    } else {
      hit = items.filter(i => overlaps(r, i.range));
    }
    if (hit.length) { hit.forEach(drop); report(); return true; }
    if (r.collapsed) return false;
    const text = r.toString().trim();
    if (!text) return false;
    const range = r.cloneRange();
    const kept = text.slice(0, 20000);
    items.push({id: 'h' + (++seq), range, text: kept, ...anchor(range, kept)});
    hl.add(range);
    sel.removeAllRanges();
    report();
    return true;
  };
  const hideBtn = () => { if (btn) btn.style.display = 'none'; };
  const showBtn = () => {
    const sel = getSelection();
    if (!sel || !sel.rangeCount || sel.isCollapsed || !document.body ||
        editable(document.activeElement)) { hideBtn(); return; }
    const rect = sel.getRangeAt(0).getBoundingClientRect();
    if (!btn) {
      btn = document.createElement('button');
      btn.textContent = 'Highlight';
      btn.setAttribute('data-surf-hl-btn', '1');
      btn.style.cssText = 'position:fixed;z-index:2147483647;padding:2px 8px;font:12px system-ui;' +
        'background:#ffd54f;color:#000;border:1px solid #c9a227;border-radius:4px;cursor:pointer';
      btn.addEventListener('mousedown', e => { e.preventDefault(); e.stopPropagation(); }, true);
      btn.addEventListener('click', e => { e.preventDefault(); e.stopPropagation(); toggle(); hideBtn(); }, true);
      document.body.appendChild(btn);
    }
    btn.style.left = Math.max(0, rect.left) + 'px';
    btn.style.top = Math.max(0, rect.top - 28) + 'px';
    btn.style.display = 'block';
  };
  addEventListener('mouseup', () => setTimeout(showBtn, 0), true);
  addEventListener('keydown', e => {
    if (e.key && e.key.toLowerCase() === 'h' && !e.metaKey && !e.ctrlKey && !e.altKey &&
        !editable(e.target) && toggle()) {
      e.preventDefault(); e.stopPropagation(); hideBtn();
    }
  }, true);
  window.__surfHL = {
    clear() { items.slice().forEach(drop); pending = []; report(); },
    selection() { const s = getSelection(); return s ? s.toString() : ''; },
  };
  addEventListener('DOMContentLoaded', restore);
  // Single-page apps change URL without a load; swap to that URL's highlights.
  if (window.navigation) navigation.addEventListener('currententrychange', () => {
    if (pageUrl() !== currentUrl) { currentUrl = pageUrl(); if (document.readyState !== 'loading') restore(); }
  });
})();
"""

_MAX_HIGHLIGHTS_PER_URL = 500
_CONTEXT_CHARS = 32
_listeners: Dict[str, set] = {}


def _norm_url(url: str) -> str:
    return urldefrag(url)[0][:2048]


def get_highlights(session) -> List[Dict[str, str]]:
    store = session.metadata.get("highlights", {})
    return [
        {"url": url, "title": entry["title"], "text": item["text"]}
        for url, entry in store.items() for item in entry["items"]
    ]


async def install_highlighter(context, session) -> None:
    async def report(source, payload):
        _record_report(session, payload)

    async def restore(source):
        # Keyed on the real frame URL so a page cannot read another site's highlights.
        frame = source["frame"]
        if frame.parent_frame is not None:
            return []
        entry = session.metadata.get("highlights", {}).get(_norm_url(frame.url))
        return entry["items"] if entry else []

    await context.expose_binding("__surfHighlightReport", report)
    await context.expose_binding("__surfHighlightRestore", restore)
    await context.add_init_script(HIGHLIGHTER_JS)


def _record_report(session, payload: Any) -> None:
    if not isinstance(payload, dict) or not isinstance(payload.get("url"), str):
        return
    url = _norm_url(payload["url"])
    title = str(payload.get("title") or "")[:500]
    items = [
        {
            "text": h["text"][:20000],
            "before": str(h.get("before") or "")[:_CONTEXT_CHARS],
            "after": str(h.get("after") or "")[:_CONTEXT_CHARS],
            "start": h["start"] if isinstance(h.get("start"), int) else 0,
        }
        for h in (payload.get("highlights") or [])[:_MAX_HIGHLIGHTS_PER_URL]
        if isinstance(h, dict) and isinstance(h.get("text"), str)
    ]
    store = session.metadata.setdefault("highlights", {})
    if items:
        store[url] = {"title": title, "items": items}
    else:
        store.pop(url, None)
    event = {"type": "highlights", "highlights": get_highlights(session)}
    for callback in list(_listeners.get(session.session_id, ())):
        with suppress(Exception):
            callback(event)


async def clear_highlights(session) -> int:
    count = sum(len(e["items"]) for e in session.metadata.get("highlights", {}).values())
    session.metadata["highlights"] = {}
    for page in list((session.pages or {}).values()) or [session.page]:
        with suppress(Exception):
            await page.evaluate("window.__surfHL && window.__surfHL.clear()")
    event = {"type": "highlights", "highlights": []}
    for callback in list(_listeners.get(session.session_id, ())):
        with suppress(Exception):
            callback(event)
    return count


async def read_selection(page) -> str:
    try:
        return str(await page.evaluate("getSelection() ? getSelection().toString() : ''"))
    except Exception:
        return ""


# --------------------------------------------------------------------------
# Live connection
# --------------------------------------------------------------------------

BUTTON_BITS = {"left": 1, "right": 2, "middle": 4}
_VK = {
    "Backspace": 8, "Tab": 9, "Enter": 13, "Shift": 16, "Control": 17, "Alt": 18,
    "Escape": 27, " ": 32, "PageUp": 33, "PageDown": 34, "End": 35, "Home": 36,
    "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40,
    "Insert": 45, "Delete": 46, "Meta": 91,
    **{f"F{i}": 111 + i for i in range(1, 13)},
}
_COMMANDS = {
    "a": "selectAll", "c": "copy", "x": "cut", "v": "paste", "z": "undo", "y": "redo",
}
_TEXT_KEYS = {"Enter": "\r"}
_SHORTCUT_MASK = 2 | 4  # Control | Meta


def key_event_params(msg: KeyMessage) -> Dict[str, Any]:
    mask = modifier_mask(msg.modifiers)
    key = msg.key
    params: Dict[str, Any] = {"key": key, "modifiers": mask}
    if msg.code:
        params["code"] = msg.code
    vk = _VK.get(key)
    if vk is None and len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    if vk is not None:
        params["windowsVirtualKeyCode"] = vk
        params["nativeVirtualKeyCode"] = vk
    if msg.action == "up":
        params["type"] = "keyUp"
        return params
    shortcut = bool(mask & _SHORTCUT_MASK) and not mask & 1
    if shortcut:
        command = _COMMANDS.get(key.lower())
        params["type"] = "rawKeyDown"
        if command:
            params["commands"] = [command]
        return params
    text = msg.text or _TEXT_KEYS.get(key) or (key if len(key) == 1 else "")
    if msg.repeat:
        params["autoRepeat"] = True
    if text:
        params.update(type="keyDown", text=text, unmodifiedText=text)
    else:
        params["type"] = "rawKeyDown"
    return params


class LiveConnection:
    """One viewer attached to one session page. Never closes the session."""

    def __init__(
        self,
        session,
        send_json: Callable[[Dict[str, Any]], Awaitable[None]],
        send_bytes: Callable[[bytes], Awaitable[None]],
        touch: Callable[[], Awaitable[Any]],
        operation: Optional[Callable[[str], Any]] = None,
    ):
        self.session = session
        self._send_json = send_json
        self._send_bytes = send_bytes
        self._touch = touch
        self._operation = operation or (lambda name: _null_operation())
        self.page = None
        self.cdp = None
        self.closed = asyncio.Event()
        self._buttons = 0
        self._seq = 0
        self._tasks: set = set()
        self._send_lock = asyncio.Lock()
        self._main_frame_id: Optional[str] = None
        self._last_nav: Optional[tuple] = None
        self._last_touch = 0.0
        self._screencasting = False
        self._heartbeat: Optional[asyncio.Task] = None

    # -- lifecycle ---------------------------------------------------------

    def _active_page(self):
        pages = self.session.pages or {}
        return pages.get(self.session.active_page_id) or self.session.page

    async def open(self, screencast: Optional[ScreencastMessage] = None) -> None:
        self.page = self._active_page()
        self.cdp = await self.page.context.new_cdp_session(self.page)
        self.cdp.on("Page.screencastFrame", lambda p: self._spawn(self._on_frame(p)))
        self.cdp.on("Page.frameStartedLoading", lambda p: self._on_loading(p, True))
        self.cdp.on("Page.frameStoppedLoading", lambda p: self._on_loading(p, False))
        await self.cdp.send("Page.enable")
        with suppress(Exception):
            tree = await self.cdp.send("Page.getFrameTree")
            self._main_frame_id = tree["frameTree"]["frame"]["id"]
        self.page.on("framenavigated", self._on_navigated)
        self.page.on("close", lambda *_: self.closed.set())
        _listeners.setdefault(self.session.session_id, set()).add(self._on_highlights)
        await self.start_screencast(screencast or ScreencastMessage(type="screencast"))
        await self.emit_nav_state(force=True)
        await self._send(
            {"type": "highlights", "highlights": get_highlights(self.session)}
        )
        self._heartbeat = asyncio.create_task(self._heartbeat_loop())

    async def close(self) -> None:
        self.closed.set()
        if self._heartbeat:
            self._heartbeat.cancel()
        for task in list(self._tasks):
            task.cancel()
        listeners = _listeners.get(self.session.session_id)
        if listeners is not None:
            listeners.discard(self._on_highlights)
            if not listeners:
                _listeners.pop(self.session.session_id, None)
        if self.page is not None:
            with suppress(Exception):
                self.page.remove_listener("framenavigated", self._on_navigated)
        if self.cdp is not None:
            with suppress(Exception):
                await self.cdp.send("Page.stopScreencast")
            with suppress(Exception):
                await self.cdp.detach()
            self.cdp = None

    # -- outbound ----------------------------------------------------------

    async def _send(self, event: Dict[str, Any]) -> None:
        async with self._send_lock:
            await self._send_json(event)

    def _spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def start_screencast(self, msg: ScreencastMessage) -> None:
        if self._screencasting:
            with suppress(Exception):
                await self.cdp.send("Page.stopScreencast")
            self._screencasting = False
        if msg.action == "stop":
            return
        await self.cdp.send("Page.startScreencast", {
            "format": "jpeg", "quality": msg.quality,
            "maxWidth": msg.maxWidth, "maxHeight": msg.maxHeight,
            "everyNthFrame": msg.everyNthFrame,
        })
        self._screencasting = True

    async def _on_frame(self, params: Dict[str, Any]) -> None:
        meta = params.get("metadata", {})
        try:
            data = base64.b64decode(params["data"])
            self._seq += 1
            async with self._send_lock:
                await self._send_json({
                    "type": "frame", "seq": self._seq,
                    "width": meta.get("deviceWidth"), "height": meta.get("deviceHeight"),
                    "offsetTop": meta.get("offsetTop", 0),
                    "pageScaleFactor": meta.get("pageScaleFactor", 1),
                    "scrollOffsetX": meta.get("scrollOffsetX", 0),
                    "scrollOffsetY": meta.get("scrollOffsetY", 0),
                })
                await self._send_bytes(data)
        except Exception:
            self.closed.set()
        finally:
            if self.cdp is not None:
                with suppress(Exception):
                    await self.cdp.send(
                        "Page.screencastFrameAck", {"sessionId": params.get("sessionId")}
                    )

    def _on_loading(self, params: Dict[str, Any], loading: bool) -> None:
        if self._main_frame_id and params.get("frameId") != self._main_frame_id:
            return
        self._spawn(self._send({"type": "loading", "loading": loading}))

    def _on_navigated(self, frame) -> None:
        if frame == self.page.main_frame:
            self._spawn(self.emit_nav_state())

    def _on_highlights(self, event: Dict[str, Any]) -> None:
        self._spawn(self._send(event))

    async def emit_nav_state(self, force: bool = False) -> None:
        try:
            history = await self.cdp.send("Page.getNavigationHistory")
            index, entries = history["currentIndex"], history["entries"]
            title = await self.page.title()
        except Exception:
            return
        state = (self.page.url, title, index > 0, index < len(entries) - 1)
        if not force and state == self._last_nav:
            return
        self._last_nav = state
        await self._send({
            "type": "nav_state", "url": state[0], "title": state[1],
            "canGoBack": state[2], "canGoForward": state[3],
        })

    async def _heartbeat_loop(self) -> None:
        ticks = 0
        while not self.closed.is_set():
            await asyncio.sleep(2)
            if self.page.is_closed():
                self.closed.set()
                break
            ticks += 1
            await self.emit_nav_state()  # picks up title/SPA changes
            if ticks % 5 == 0:
                await self._touch_now()

    async def _touch_now(self) -> None:
        self._last_touch = time.monotonic()
        try:
            await self._touch()
        except Exception:
            self.closed.set()

    # -- inbound -----------------------------------------------------------

    async def handle(self, msg) -> None:
        if time.monotonic() - self._last_touch > 1.0:
            await self._touch_now()
        if isinstance(msg, MouseMessage):
            await self._mouse(msg)
        elif isinstance(msg, WheelMessage):
            await self.cdp.send("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": msg.x, "y": msg.y,
                "deltaX": msg.deltaX, "deltaY": msg.deltaY,
                "modifiers": modifier_mask(msg.modifiers),
            })
        elif isinstance(msg, KeyMessage):
            await self.cdp.send("Input.dispatchKeyEvent", key_event_params(msg))
        elif isinstance(msg, InsertTextMessage):
            await self.cdp.send("Input.insertText", {"text": msg.text})
        elif isinstance(msg, NavMessage):
            self._spawn(self._nav_guarded(msg))
        elif isinstance(msg, ViewportMessage):
            await self._viewport(msg)
        elif isinstance(msg, ScreencastMessage):
            await self.start_screencast(msg)
        else:
            kind = msg.type
            if kind == "selection":
                await self._send({"type": "selection", "text": await read_selection(self.page)})
            elif kind == "highlights":
                await self._send(
                    {"type": "highlights", "highlights": get_highlights(self.session)}
                )
            elif kind == "ping":
                await self._send({"type": "pong"})

    async def _mouse(self, msg: MouseMessage) -> None:
        bit = BUTTON_BITS.get(msg.button, 0)
        params: Dict[str, Any] = {"x": msg.x, "y": msg.y, "modifiers": modifier_mask(msg.modifiers)}
        if msg.action == "move":
            held = next((n for n, b in BUTTON_BITS.items() if self._buttons & b), "none")
            params.update(type="mouseMoved", button=held, buttons=self._buttons)
        elif msg.action == "down":
            self._buttons |= bit
            params.update(type="mousePressed", button=msg.button,
                          buttons=self._buttons, clickCount=max(1, msg.clickCount))
        else:
            self._buttons &= ~bit
            params.update(type="mouseReleased", button=msg.button,
                          buttons=self._buttons, clickCount=max(1, msg.clickCount))
        await self.cdp.send("Input.dispatchMouseEvent", params)

    async def _viewport(self, msg: ViewportMessage) -> None:
        await self.page.set_viewport_size({"width": msg.width, "height": msg.height})
        if msg.deviceScaleFactor != 1.0:
            await self.cdp.send("Emulation.setDeviceMetricsOverride", {
                "width": msg.width, "height": msg.height,
                "deviceScaleFactor": msg.deviceScaleFactor, "mobile": False,
            })
        else:
            await self.cdp.send("Emulation.clearDeviceMetricsOverride")
            await self.page.set_viewport_size({"width": msg.width, "height": msg.height})

    async def _nav_guarded(self, msg: NavMessage) -> None:
        try:
            await self._nav(msg)
        except OutboundPolicyError as exc:
            await self._send({"type": "error", "code": "outbound_blocked", "message": str(exc)})
        except Exception as exc:
            await self._send({"type": "error", "code": "nav_failed", "message": str(exc)[:300]})

    async def _nav(self, msg: NavMessage) -> None:
        async with self._operation("live_nav"):
            if msg.action == "stop":
                await self.cdp.send("Page.stopLoading")
            elif msg.action == "back":
                await self.page.go_back(wait_until="commit")
            elif msg.action == "forward":
                await self.page.go_forward(wait_until="commit")
            elif msg.action == "reload":
                await self.page.reload(wait_until="commit")
            else:
                url = (msg.url or "").strip()
                if not url:
                    raise ValueError("goto requires url")
                if "://" not in url:
                    url = "https://" + url
                local = local_access_enabled(getattr(self.session.config, "allow_local", False))
                await get_outbound_policy().validate(
                    rewrite_local_url(url) if local else url, allow_local=local
                )
                await self.page.goto(url, wait_until="commit", timeout=15000)


@asynccontextmanager
async def _null_operation():
    yield
