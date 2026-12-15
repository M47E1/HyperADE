"""Explicit, in-process extension slots; no entry-point or filesystem scanning."""

class PluginRegistry:
    def __init__(self):
        self._entries = {}

    def register(self, name, plugin):
        if not isinstance(name, str) or not name or name in self._entries:
            raise ValueError("Invalid or duplicate plugin name")
        self._entries[name] = plugin

    def get(self, name, default=None):
        return self._entries.get(name, default)

    def adapter_factories(self):
        return {name[8:]: factory for name, factory in self._entries.items()
                if name.startswith("adapter:")}
