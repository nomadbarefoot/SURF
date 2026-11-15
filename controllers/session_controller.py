"""Session management controller for Surf Browser Service"""
from typing import Dict, Any, List
from fastapi import APIRouter, Depends, HTTPException, status, Query
from pydantic import ValidationError as ModelValidationError
import structlog

from core.foundation import get_current_user, get_session_service, get_browser_service
from core.foundation import SessionNotFoundError, ResourceLimitError, SessionBusyError, ProfileInUseError, SurfException, ValidationError
from models.schemas import SessionCreateRequest, SessionResponse, SessionTouchRequest, SessionReapRequest
from services.session_service import SessionService, validate_caller_session_config
from services.browser_service import BrowserService

logger = structlog.get_logger()
router = APIRouter()


@router.post("/", response_model=SessionResponse)
async def create_session(
    request: SessionCreateRequest = SessionCreateRequest(),
    session_service: SessionService = Depends(get_session_service),
    user: Dict[str, Any] = Depends(get_current_user)
):
    """Create new browser session with smart defaults"""
    
    try:
        user_config = dict(request.config or {})
        for key in (
            "user_agent", "viewport", "silent", "stealth", "block_resources",
            "profile_id", "persist_profile",
        ):
            value = getattr(request, key, None)
            if value is not None:
                user_config[key] = value
        validate_caller_session_config(user_config)

        # Create session
        session_data = await session_service.create_session(
            user_config=user_config,
            user_id=user.get("username") if user else None
        )
        
        return SessionResponse(
            success=True,
            session_id=session_data.session_id,
            config=session_data.config.dict(exclude={"proxy"}),
            expires_at=session_data.context.expires_at
        )
        
    except ValidationError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except ModelValidationError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid session config")
    except ResourceLimitError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(e)
        )
    except ProfileInUseError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e)
        )
    except Exception as e:
        detail = session_creation_detail(e)
        logger.error("Session creation failed", error=str(e), error_type=type(e).__name__, detail=detail)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=detail
        )


def session_creation_detail(error: Exception) -> Dict[str, Any]:
    """Return local diagnostics for browser launch/session failures."""
    message = getattr(error, "message", str(error))
    detail: Dict[str, Any] = {
        "error": "Session creation failed",
        "type": type(error).__name__,
        "message": message,
    }
    if isinstance(error, SurfException):
        detail["code"] = error.error_code
        detail["details"] = error.details

    lower = message.lower()
    if "machportrendezvousserver" in lower or "bootstrap_check_in" in lower or "permission denied" in lower:
        detail["hint"] = "Chromium launch was blocked by the host sandbox. Use the configured SURF MCP server, not a sandboxed shell-launched process."
    elif "executable doesn't exist" in lower or "playwright install" in lower:
        detail["hint"] = "Playwright browser binaries are missing. Run `python -m playwright install chromium` in the SURF environment."
    elif "profile" in lower and "in use" in lower:
        detail["hint"] = "A persistent profile is already active. Use a different profile_id or close the existing session."
    return detail


@router.get("/", response_model=List[Dict[str, Any]])
async def list_sessions(
    user_id: str = Query(None, description="Filter by user ID"),
    session_service: SessionService = Depends(get_session_service),
    user: Dict[str, Any] = Depends(get_current_user)
):
    """List all active sessions"""
    
    try:
        sessions = await session_service.list_sessions(user_id=user_id)
        return sessions
        
    except Exception as e:
        logger.error("Failed to list sessions", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to list sessions"
        )


@router.get("/monitor")
async def monitor_sessions(
    session_service: SessionService = Depends(get_session_service),
    user: Dict[str, Any] = Depends(get_current_user)
):
    """Return session lifecycle and blocker state."""
    try:
        return {"success": True, "data": await session_service.monitor_sessions()}
    except Exception as e:
        logger.error("Failed to monitor sessions", error=str(e))
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to monitor sessions")


@router.post("/reap")
async def reap_sessions(
    request: SessionReapRequest = SessionReapRequest(),
    session_service: SessionService = Depends(get_session_service),
    user: Dict[str, Any] = Depends(get_current_user)
):
    """Manually reap idle or expired sessions."""
    try:
        return {"success": True, "data": await session_service.reap_idle_sessions(dry_run=request.dry_run)}
    except Exception as e:
        logger.error("Failed to reap sessions", error=str(e))
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to reap sessions")


@router.post("/{session_id}/touch")
async def touch_session(
    session_id: str,
    request: SessionTouchRequest = SessionTouchRequest(),
    session_service: SessionService = Depends(get_session_service),
    user: Dict[str, Any] = Depends(get_current_user)
):
    """Heartbeat a session to extend its idle lifetime."""
    try:
        return {"success": True, "data": await session_service.touch_session(session_id, reason=request.reason)}
    except SessionNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.error("Failed to touch session", error=str(e), session_id=session_id)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to touch session")


@router.get("/{session_id}/stats")
async def get_session_stats(
    session_id: str,
    session_service: SessionService = Depends(get_session_service),
    user: Dict[str, Any] = Depends(get_current_user)
):
    """Get detailed session statistics"""
    
    try:
        stats = await session_service.get_session_stats(session_id)
        return {"success": True, "stats": stats}
        
    except SessionNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )
    except Exception as e:
        logger.error("Failed to get session stats", error=str(e), session_id=session_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get session stats"
        )


@router.delete("/{session_id}")
async def close_session(
    session_id: str,
    force: bool = Query(False, description="Force close even if an operation is active"),
    session_service: SessionService = Depends(get_session_service),
    browser_service: BrowserService = Depends(get_browser_service),
    user: Dict[str, Any] = Depends(get_current_user)
):
    """Close browser session and cleanup resources"""

    try:
        browser_service.cleanup_session(session_id)
        await session_service.close_session(session_id, force=force)
        return {"success": True, "message": f"Session {session_id} closed"}

    except SessionNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )
    except SessionBusyError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e)
        )
    except Exception as e:
        logger.error("Session closure failed", error=str(e), session_id=session_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Session closure failed"
        )


@router.get("/{session_id}")
async def get_session_info(
    session_id: str,
    session_service: SessionService = Depends(get_session_service),
    user: Dict[str, Any] = Depends(get_current_user)
):
    """Get session information and statistics"""

    try:
        session = await session_service.get_session(session_id)
        stats = await session_service.get_session_stats(session_id)

        return {
            "success": True,
            "session": {
                "session_id": session.session_id,
                "status": session.context.status,
                "created_at": session.context.created_at,
                "last_activity": session.context.last_activity,
                "url": session.context.url,
                "title": session.context.title,
                "config": session.config.dict(exclude={"proxy"}),
                "stats": stats
            }
        }

    except SessionNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )
    except Exception as e:
        logger.error("Failed to get session info", error=str(e), session_id=session_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get session info"
        )
