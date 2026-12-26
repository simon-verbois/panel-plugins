"""Fake :class:`PluginContext` for plugin unit tests (no database, no network)."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from panel.sdk import PluginConfig, PluginContext, PluginHttpClient


class MemoryCache:
    def __init__(self) -> None:
        self.data: dict[str, tuple[Any, float | None]] = {}

    async def get(self, key: str) -> Any | None:
        item = self.data.get(key)
        if item is None:
            return None
        value, expires = item
        if expires is not None and expires < time.monotonic():
            self.data.pop(key, None)
            return None
        return value

    async def set(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        self.data[key] = (value, time.monotonic() + ttl_seconds if ttl_seconds else None)

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)


def make_context(tmp_path: Path, plugin_id: str = "test") -> PluginContext:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(event: str, data: dict[str, Any]) -> None:
        events.append((event, data))

    data_dir = tmp_path / "plugin-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ctx = PluginContext(
        plugin_id=plugin_id,
        instance_id=1,
        instance_name=plugin_id,
        logger=logging.getLogger(f"test.plugin.{plugin_id}"),
        data_dir=data_dir,
        http=PluginHttpClient(max_retries=0),
        cache=MemoryCache(),
        emit=emit,
    )
    ctx.settings["_events"] = events
    return ctx


def make_plugin(cls: type, tmp_path: Path, **config: Any):
    """Instantiate a plugin class with a validated config and a fake context."""
    model: type[PluginConfig] = cls.config_model
    return cls(make_context(tmp_path, cls.manifest.id), model.model_validate(config))
