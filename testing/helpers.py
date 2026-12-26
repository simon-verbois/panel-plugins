"""Helpers to build metadata/translation plugin instances in tests (no DB, no network)."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any

import httpx
from panel.sdk import Plugin, PluginContext, PluginHttpClient


class MemoryCache:
    """In-memory stand-in for the core's DB cache; records the TTLs it receives."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.ttls: dict[str, int | None] = {}

    async def get(self, key: str) -> Any | None:
        return self.data.get(key)

    async def set(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        self.data[key] = value
        self.ttls[key] = ttl_seconds

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)
        self.ttls.pop(key, None)


async def _emit(event: str, data: dict[str, Any]) -> None:
    return None


async def impersonator(method, url, *, headers, body, verify, user_agent):
    """Stands for curl_cffi: the same request, through the test's mocked network."""
    async with httpx.AsyncClient() as client:
        return await client.request(method, url, headers=headers, content=body)


def make_context(plugin_id: str, data_dir: Path | None = None) -> PluginContext:
    return PluginContext(
        plugin_id=plugin_id,
        instance_id=1,
        instance_name=plugin_id,
        logger=logging.getLogger(f"tests.plugins.{plugin_id}"),
        data_dir=data_dir or Path(tempfile.mkdtemp(prefix=f"panel-{plugin_id}-")),
        http=PluginHttpClient(max_retries=0, impersonator=impersonator),
        cache=MemoryCache(),
        emit=_emit,
    )


async def make_plugin[P: Plugin](cls: type[P], data_dir: Path | None = None, **config: Any) -> P:
    """Instantiate, validate the config, run ``setup`` and disable rate limiting for speed."""
    plugin = cls(make_context(cls.manifest.id, data_dir), cls.config_model.model_validate(config))
    await plugin.setup()
    plugin.ctx.http.set_rate_limit(None)
    return plugin
