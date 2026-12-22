"""Live view WebSocket + highlight REST endpoints for browser sessions."""
import asyncio
import json
import secrets
from contextlib import suppress
from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, status
from pydantic import ValidationError as ModelValidationError

from config.settings import get_settings
from core.foundation import (
    InvalidSessionError, SessionNotFoundError, get_current_user, get_session_service,
)
from models.live_schemas import ScreencastMessage, parse_client_message
from services.live_view_service import (
    LiveConnection, clear_highlights, get_highlights, read_selection,
)

logger = structlog.get_logger()
router = APIRouter()

LIVE_PROFILES = frozenset({"browse", "ui"})
SUBPROTOCOL = "surf.live.v1"
MAX_MESSAGE_BYTES = 65536


def _host_allowed(host: str) -> bool:
    allowed = get_settings().ingress_allowed_hosts()
    if host in allowed:
        return True
    base, sep, port = host.rpartition(":")
    return bool(sep) and port.isascii() and port.isdigit() and f"{base}:*" in allowed


def authenticate_websocket(ws: WebSocket) -> Optional[Dict[str, Any]]:
    """Authenticate with a browse/ui profile key.

    HTTP middleware does not see WebSocket scopes, so every check is made here:
    Host allowlist, Origin allowlist (when sent), and a bearer key supplied as
    ``Authorization: Bearer <key>`` or as subprotocol ``bearer.<key>``.
    """
    settings = get_settings()
    hosts = ws.headers.getlist("host")
    if len(hosts) != 1 or not _host_allowed(hosts[0]):
        return None
    origin = ws.headers.get("origin")
    if origin is not None and origin not in settings.cors_origins:
        return None
    token = ""
    header = ws.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
    else:
        for proto in (p.strip() for p in ws.headers.get("sec-websocket-protocol", "").split(",")):
            if proto.startswith("bearer."):
                token = proto[len("bearer."):]
    if not token:
        return None
    for profile, expected in settings.profile_keys().items():
        if profile in LIVE_PROFILES and expected and secrets.compare_digest(token, expected):
            return {"username": f"surf-{profile}", "profile": profile}
    return None


@router.websocket("/{session_id}/live")
async def live_view(websocket: WebSocket, session_id: str):
    principal = authenticate_websocket(websocket)
    if principal is None:
        await websocket.close(code=1008)  # rejected before accept -> HTTP 403
        return
    offered = [p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",")]
    await websocket.accept(subprotocol=SUBPROTOCOL if SUBPROTOCOL in offered else None)

    try:
        screencast = ScreencastMessage(
            type="screencast", **{
                k: int(v) for k, v in websocket.query_params.items()
                if k in {"maxWidth", "maxHeight", "quality", "everyNthFrame"}
            }
        )
    except (ModelValidationError, ValueError):
        await websocket.close(code=1007, reason="invalid screencast parameters")
        return

    service = await get_session_service()
    try:
        session = await service.get_session(session_id)
    except (SessionNotFoundError, InvalidSessionError):
        await websocket.close(code=4404, reason="session not found")
        return

    async def send_json(event):
        await websocket.send_text(json.dumps(event))

    conn = LiveConnection(
        session, send_json, websocket.send_bytes,
        touch=lambda: service.get_session(session_id),
        operation=lambda name: service.session_operation(session_id, name),
    )
    try:
        await conn.open(screencast)
        closed = asyncio.ensure_future(conn.closed.wait())
        while True:
            receive = asyncio.ensure_future(websocket.receive())
            done, _ = await asyncio.wait({receive, closed}, return_when=asyncio.FIRST_COMPLETED)
            if receive not in done:
                receive.cancel()
                break
            message = receive.result()
            if message["type"] == "websocket.disconnect":
                break
            raw = message.get("text")
            if raw is None or len(raw) > MAX_MESSAGE_BYTES:
                await send_json({"type": "error", "code": "invalid_message",
                                 "message": "Expected a JSON text message under 64 KiB"})
                continue
            try:
                msg = parse_client_message(raw)
            except ModelValidationError as exc:
                await send_json({"type": "error", "code": "invalid_message",
                                 "message": exc.errors()[0]["msg"] if exc.errors() else "invalid"})
                continue
            try:
                await conn.handle(msg)
            except Exception as exc:  # keep the viewer alive on per-event failures
                logger.warning("Live message failed", session_id=session_id, error=str(exc))
                await send_json({"type": "error", "code": "dispatch_failed", "message": str(exc)[:300]})
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception as exc:
        logger.error("Live view failed", session_id=session_id, error=str(exc))
    finally:
        await conn.close()  # stops screencast + detaches CDP; session stays open
        with suppress(Exception):
            await websocket.close()


async def _session_or_404(session_id: str, service):
    try:
        return await service.get_session(session_id)
    except (SessionNotFoundError, InvalidSessionError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")


@router.get("/{session_id}/highlights", response_model=List[Dict[str, str]])
async def list_highlights(
    session_id: str,
    service=Depends(get_session_service),
    user: Dict[str, Any] = Depends(get_current_user),
):
    """Highlights collected in the session, one entry per highlighted text."""
    return get_highlights(await _session_or_404(session_id, service))


@router.delete("/{session_id}/highlights")
async def delete_highlights(
    session_id: str,
    service=Depends(get_session_service),
    user: Dict[str, Any] = Depends(get_current_user),
):
    session = await _session_or_404(session_id, service)
    return {"success": True, "cleared": await clear_highlights(session)}


@router.get("/{session_id}/selection")
async def current_selection(
    session_id: str,
    service=Depends(get_session_service),
    user: Dict[str, Any] = Depends(get_current_user),
):
    session = await _session_or_404(session_id, service)
    pages = session.pages or {}
    page = pages.get(session.active_page_id) or session.page
    return {"text": await read_selection(page)}
