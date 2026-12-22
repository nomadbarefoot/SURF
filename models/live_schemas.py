"""Message schemas for the SURF live-view WebSocket (client -> server)."""

from typing import Annotated, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

MODIFIER_BITS = {"Alt": 1, "Control": 2, "Ctrl": 2, "Meta": 4, "Cmd": 4, "Shift": 8}
Modifier = Literal["Alt", "Control", "Ctrl", "Meta", "Cmd", "Shift"]
Coord = Annotated[float, Field(ge=-100000, le=100000, allow_inf_nan=False)]


class _Msg(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MouseMessage(_Msg):
    type: Literal["mouse"]
    action: Literal["move", "down", "up"]
    x: Coord
    y: Coord
    button: Literal["none", "left", "middle", "right"] = "left"
    clickCount: int = Field(default=1, ge=0, le=3)
    modifiers: List[Modifier] = Field(default_factory=list, max_length=4)


class WheelMessage(_Msg):
    type: Literal["wheel"]
    x: Coord
    y: Coord
    deltaX: Coord = 0
    deltaY: Coord = 0
    modifiers: List[Modifier] = Field(default_factory=list, max_length=4)


class KeyMessage(_Msg):
    type: Literal["key"]
    action: Literal["down", "up"]
    key: str = Field(min_length=1, max_length=32)
    code: str = Field(default="", max_length=32)
    text: str = Field(default="", max_length=16)
    modifiers: List[Modifier] = Field(default_factory=list, max_length=4)
    repeat: bool = False


class InsertTextMessage(_Msg):
    type: Literal["insert_text"]
    text: str = Field(min_length=1, max_length=10000)


class NavMessage(_Msg):
    type: Literal["nav"]
    action: Literal["goto", "back", "forward", "reload", "stop"]
    url: Optional[str] = Field(default=None, max_length=2048)


class ViewportMessage(_Msg):
    type: Literal["viewport"]
    width: int = Field(ge=100, le=4096)
    height: int = Field(ge=100, le=4096)
    deviceScaleFactor: float = Field(default=1.0, ge=0.5, le=4)


class ScreencastMessage(_Msg):
    """(Re)start the screencast with new parameters."""

    type: Literal["screencast"]
    action: Literal["start", "stop"] = "start"
    maxWidth: int = Field(default=1280, ge=100, le=4096)
    maxHeight: int = Field(default=800, ge=100, le=4096)
    quality: int = Field(default=60, ge=1, le=100)
    everyNthFrame: int = Field(default=1, ge=1, le=30)


class QueryMessage(_Msg):
    type: Literal["selection", "highlights", "ping"]


ClientMessage = Annotated[
    Union[
        MouseMessage, WheelMessage, KeyMessage, InsertTextMessage, NavMessage,
        ViewportMessage, ScreencastMessage, QueryMessage,
    ],
    Field(discriminator="type"),
]
_adapter = TypeAdapter(ClientMessage)


def parse_client_message(raw: Union[str, bytes]):
    """Validate one client JSON message; raises pydantic.ValidationError."""
    return _adapter.validate_json(raw)


def modifier_mask(modifiers: List[str]) -> int:
    mask = 0
    for name in modifiers:
        mask |= MODIFIER_BITS[name]
    return mask
