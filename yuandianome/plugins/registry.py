"""Plugin discovery, configuration, capability slots and event dispatch.

The kernel depends only on this module and the small Plugin base class.  It
never imports a concrete camera/microphone/speaker implementation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib
import logging
import pkgutil
from typing import Any, Iterable

from ..events import Event
from .base import Plugin

log = logging.getLogger("yuandianome.plugins")


class PluginError(RuntimeError):
    pass


class PluginRegistry:
    def __init__(self):
        self._classes: dict[str, type[Plugin]] = {}
        self.discovery_errors: dict[str, str] = {}

    def register(self, plugin_class: type[Plugin]) -> None:
        plugin_id = getattr(plugin_class, "plugin_id", "")
        if not plugin_id or plugin_id == "base":
            raise ValueError("plugin class needs a non-empty plugin_id: %r" % plugin_class)
        if not issubclass(plugin_class, Plugin):
            raise TypeError("plugin must inherit Plugin: %r" % plugin_class)
        if plugin_id in self._classes and self._classes[plugin_id] is not plugin_class:
            raise ValueError("duplicate plugin id: %s" % plugin_id)
        self._classes[plugin_id] = plugin_class

    def discover(self) -> "PluginRegistry":
        """Import every module in yuandianome.plugins and register PLUGIN."""
        package = importlib.import_module("yuandianome.plugins")
        for module_info in pkgutil.iter_modules(package.__path__):
            if module_info.name.startswith("_") or module_info.name in ("base", "registry"):
                continue
            module_name = "yuandianome.plugins." + module_info.name
            try:
                module = importlib.import_module(module_name)
            except Exception as exc:  # keep the kernel alive; report on `plugins`
                self.discovery_errors[module_name] = "%s: %s" % (type(exc).__name__, exc)
                log.exception("could not import plugin module %s", module_name)
                continue
            plugin_class = getattr(module, "PLUGIN", None)
            if plugin_class is not None:
                self.register(plugin_class)
        return self

    def class_for(self, plugin_id: str) -> type[Plugin] | None:
        return self._classes.get(plugin_id)

    def ids(self) -> list[str]:
        return sorted(self._classes)


class PluginManager:
    """Owns plugin instances and routes domain events to their listeners."""

    def __init__(self, registry: PluginRegistry):
        self.registry = registry
        self.plugins: list[Plugin] = []
        self.by_id: dict[str, Plugin] = {}
        self.capabilities: dict[str, Plugin] = {}
        self.failures: dict[str, str] = {}
        self._started: list[Plugin] = []

    def load(self, entries: Iterable[Any]) -> "PluginManager":
        """Instantiate enabled plugins from config entries (id/enabled/settings)."""
        for entry in entries:
            plugin_id = str(getattr(entry, "id", "") or "")
            if not getattr(entry, "enabled", True):
                log.info("plugin disabled: %s", plugin_id)
                continue
            cls = self.registry.class_for(plugin_id)
            if cls is None:
                message = "unknown plugin id %r (known: %s)" % (
                    plugin_id, ", ".join(self.registry.ids()) or "none")
                self.failures[plugin_id or "?"] = message
                log.error("%s", message)
                continue
            try:
                instance = cls(dict(getattr(entry, "settings", {}) or {}))
            except Exception as exc:
                self.failures[plugin_id] = "%s: %s" % (type(exc).__name__, exc)
                log.exception("could not construct plugin %s", plugin_id)
                continue
            capability = getattr(instance, "capability", None)
            if capability and capability in self.capabilities:
                message = "capability %r configured more than once (%s)" % (capability, plugin_id)
                self.failures[plugin_id] = message
                log.error("%s", message)
                continue
            instance.bind(self)
            self.plugins.append(instance)
            self.by_id[plugin_id] = instance
            if capability:
                self.capabilities[capability] = instance
        return self

    def startup(self) -> "PluginManager":
        for plugin in self.plugins:
            try:
                plugin.startup()
                self._started.append(plugin)
            except Exception as exc:
                self.failures[plugin.plugin_id] = "%s: %s" % (type(exc).__name__, exc)
                log.exception("plugin startup failed: %s", plugin.plugin_id)
        return self

    def get(self, capability: str) -> Any | None:
        instance = self.capabilities.get(capability)
        return instance if instance in self._started else None

    def require(self, capability: str) -> Any:
        instance = self.get(capability)
        if instance is None:
            detail = "; ".join("%s: %s" % item for item in self.failures.items())
            raise PluginError("no active plugin provides %r capability%s" % (
                capability, " (" + detail + ")" if detail else ""))
        return instance

    def active_ids(self) -> list[str]:
        return [plugin.plugin_id for plugin in self._started]

    def emit(self, event: Event) -> None:
        """Synchronously deliver an event; one faulty plugin cannot stop others."""
        for plugin in list(self._started):
            try:
                plugin.on_event(event)
            except Exception:
                log.exception("plugin %s failed handling event %s", plugin.plugin_id, event.name)

    def shutdown(self) -> None:
        for plugin in reversed(self._started):
            try:
                plugin.shutdown()
            except Exception:
                log.exception("plugin shutdown failed: %s", plugin.plugin_id)
        self._started.clear()
