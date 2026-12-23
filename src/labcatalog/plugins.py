"""Plugin registry: where backends, header readers and instrument-specific functions come from.

The core registers its own (posix/annex backends, the FITS header reader). Instrument plugins are
separate packages that declare an entry point in group `labcatalog.plugins`, e.g.

    [project.entry-points."labcatalog.plugins"]
    dtu = "labcatalog_dtu:plugin"

The entry point resolves to a Plugin: an object with `name`, `version` and `register(registry)`.
The core never imports a plugin by name. A plugin that fails to load is reported as a warning
and skipped, so profiles that need it fall back to zero-config behaviour.
"""
from __future__ import annotations

import warnings
from collections.abc import Callable
from importlib.metadata import entry_points
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from .backends import BUILTIN, Backend

if TYPE_CHECKING:
    from .config import SourceConfig
    from .extract.base import HeaderReader

ENTRY_POINT_GROUP = "labcatalog.plugins"


@runtime_checkable
class Plugin(Protocol):
    name: str
    version: str

    def register(self, registry: PluginRegistry) -> None: ...


class PluginRegistry:
    def __init__(self):
        self.backends: dict[str, type[Backend]] = {}
        self.readers: list[HeaderReader] = []
        self.functions: dict[str, Callable[..., Any]] = {}
        self.plugins: dict[str, str] = {}  # name -> version of each loaded plugin
        self.function_owner: dict[str, str] = {}  # function name -> plugin that registered it
        self._registering: str | None = None

    @classmethod
    def default(cls, load_entry_points: bool = True) -> PluginRegistry:
        """Core backends and readers, plus every installed plugin."""
        from .extract.fits import FitsHeaderReader

        reg = cls()
        for b in BUILTIN.values():
            reg.add_backend(b)
        reg.add_reader(FitsHeaderReader())
        if load_entry_points:
            reg.load_entry_points()
        return reg

    def load_entry_points(self, group: str = ENTRY_POINT_GROUP) -> None:
        for ep in entry_points(group=group):
            try:
                self.add_plugin(ep.load())
            except Exception as e:  # never let a broken plugin take the core down
                warnings.warn(f"labcatalog plugin {ep.name!r} failed to load: {e}", stacklevel=2)

    def add_plugin(self, plugin: Plugin) -> None:
        if not isinstance(plugin, Plugin):
            raise TypeError(f"{plugin!r} is not a labcatalog Plugin (name, version, register)")
        self._registering = plugin.name
        try:
            plugin.register(self)
        finally:
            self._registering = None
        self.plugins[plugin.name] = plugin.version

    def add_backend(self, cls: type[Backend], type: str | None = None) -> None:
        self.backends[type or cls.type] = cls

    def add_reader(self, reader: HeaderReader) -> None:
        self.readers.append(reader)

    def add_function(self, name: str, fn: Callable[..., Any]) -> None:
        """A named function profiles may reference (e.g. a derived-field computation). Results
        are recorded with the registering plugin's name and version."""
        if name in self.functions:
            warnings.warn(f"function {name!r} registered twice; the later one wins", stacklevel=2)
        self.functions[name] = fn
        self.function_owner[name] = self._registering or "core"

    def function_version(self, name: str) -> tuple[str, str]:
        """(plugin name, version) that provides a function."""
        owner = self.function_owner.get(name, "core")
        return owner, self.plugins.get(owner, "core")

    def function(self, name: str) -> Callable[..., Any] | None:
        fn = self.functions.get(name)
        if fn is None:
            warnings.warn(f"no plugin provides {name!r}; falling back to zero-config", stacklevel=2)
        return fn

    def backend(self, source: SourceConfig) -> Backend:
        try:
            return self.backends[source.type](source)
        except KeyError:
            raise ValueError(f"unknown source type {source.type!r}; "
                             f"known: {sorted(self.backends)}") from None
