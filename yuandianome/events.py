"""Small, neutral event contract for the yuandianome plugin kernel.

Core code emits events; plugins may consume them or publish custom ones through
Plugin.publish(). Event handling is synchronous, so listeners must return
quickly and put blocking work (network, playback, etc.) in their own worker.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class Event:
    name: str
    at: float
    data: Mapping[str, Any] = field(default_factory=dict)


DOOR_OPENED = "door.opened"
SESSION_STARTED = "session.started"
DOOR_CLOSED = "door.closed"
SESSION_SAVED = "session.saved"
SESSION_FAILED = "session.failed"
SERVICE_STARTED = "service.started"
SERVICE_STOPPED = "service.stopped"
