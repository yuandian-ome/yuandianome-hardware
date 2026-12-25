"""Plugin contract shared by all yuandianome hardware adapters."""

from __future__ import annotations

from collections.abc import Mapping
import time
from typing import Any, TYPE_CHECKING

from ..events import Event

if TYPE_CHECKING:
    from .registry import PluginManager


class Plugin:
    """Base class for a configurable hardware or event plugin.

    ``capability`` is a core slot such as distance/camera/microphone.  Plugins
    with ``capability = None`` are event-only extensions (for example a
    speaker or uploader).  Event handlers must be non-blocking; publish is
    provided for plugins that detect their own events (e.g. a keyword spotter).
    """

    plugin_id: str = ""
    capability: str | None = None

    def __init__(self, settings: Mapping[str, Any] | None = None):
        self.settings: dict[str, Any] = dict(settings or {})
        self.manager: PluginManager | None = None

    def bind(self, manager: "PluginManager") -> None:
        self.manager = manager

    def startup(self) -> None:
        """Acquire long-lived resources. Must be safe to call once."""

    def shutdown(self) -> None:
        """Release resources; called once in reverse startup order."""

    def on_event(self, event: Event) -> None:
        """Handle one event from the kernel. Keep it short and non-blocking."""

    def publish(self, name: str, **data: Any) -> None:
        if self.manager is not None:
            self.manager.emit(Event(name, time.monotonic(), data))
