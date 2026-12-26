"""Minimal qBittorrent Web API client (v4.1+), and what it needs to know about .torrent files."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from panel.sdk import AuthenticationError, PluginError, TemporaryError
from panel.sdk.http import PluginHttpClient


def torrent_hash(data: bytes) -> str:
    """Hash qBittorrent identifies a .torrent with (v1 SHA-1, or truncated SHA-256 for v2-only)."""

    def skip(pos: int, depth: int = 0) -> int:
        if depth > 50:
            raise ValueError("nesting")
        lead = data[pos : pos + 1]
        if lead == b"i":
            return data.index(b"e", pos) + 1
        if lead in (b"l", b"d"):
            pos += 1
            while data[pos : pos + 1] != b"e":
                pos = skip(pos, depth + 1)
            return pos + 1
        colon = data.index(b":", pos)
        end = colon + 1 + int(data[pos:colon])
        if end > len(data):
            raise ValueError("truncated")
        return end

    try:
        if data[:1] != b"d":
            raise ValueError("not a dictionary")
        pos = 1
        while data[pos : pos + 1] != b"e":
            value = skip(pos)
            end = skip(value)
            if data[pos:value] == b"4:info":
                info = data[value:end]
                v2_only = b"12:meta versioni2e" in info and b"6:pieces" not in info
                return hashlib.sha256(info).hexdigest()[:40] if v2_only else hashlib.sha1(info).hexdigest()
            pos = end
    except (ValueError, IndexError) as exc:
        raise PluginError("The indexer did not return a valid .torrent file") from exc
    raise PluginError("The indexer did not return a valid .torrent file")


def torrent_files(data: bytes) -> list[str]:
    """Paths of the files described by a .torrent (v1 or hybrid)."""

    def read(pos: int, depth: int = 0) -> tuple[Any, int]:
        if depth > 50:
            raise ValueError("nesting")
        lead = data[pos : pos + 1]
        if lead == b"i":
            end = data.index(b"e", pos)
            return int(data[pos + 1 : end]), end + 1
        if lead in (b"l", b"d"):
            items, pos = [], pos + 1
            while data[pos : pos + 1] != b"e":
                item, pos = read(pos, depth + 1)
                items.append(item)
            return (items if lead == b"l" else dict(zip(items[::2], items[1::2], strict=True))), pos + 1
        colon = data.index(b":", pos)
        end = colon + 1 + int(data[pos:colon])
        if end > len(data):
            raise ValueError("truncated")
        return data[colon + 1 : end], end

    try:
        info = read(0)[0][b"info"]
        name = info[b"name"].decode("utf-8", "replace")
        return ["/".join([name, *(p.decode("utf-8", "replace") for p in f[b"path"])]) for f in info[b"files"]] if b"files" in info else [name]
    except (ValueError, IndexError, KeyError, TypeError, AttributeError) as exc:
        raise PluginError("The indexer did not return a valid .torrent file") from exc


def magnet_hash(magnet: str) -> str:
    for topic in parse_qs(urlparse(magnet).query).get("xt", []):
        if match := re.fullmatch(r"urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})", topic):
            value = match.group(1)
            return value.lower() if len(value) == 40 else base64.b32decode(value.upper()).hex()
    raise PluginError("The indexer returned an unusable magnet link")


class QBittorrent:
    def __init__(self, http: PluginHttpClient, url: str, username: str, password: str):
        self._http = http
        self._base = url.rstrip("/") + "/api/v2/"
        self._credentials = {"username": username, "password": password}
        self._lock = asyncio.Lock()
        self._logged_in = False

    async def _login(self) -> None:
        response = await self._http.post(self._base + "auth/login", data=self._credentials, raise_for_status=False)
        if response.status_code == 403:
            raise AuthenticationError("qBittorrent has banned this address after too many failed logins", status_code=403)
        if not response.is_success or response.text.strip() == "Fails.":
            raise AuthenticationError("qBittorrent refused the user name or password", status_code=response.status_code)
        self._logged_in = True

    async def call(self, method: str, path: str, *, missing_ok: bool = False, **kwargs: Any) -> httpx.Response:
        """The session cookie lives in the shared HTTP client; log in again once when it has expired."""
        for attempt in range(2):
            async with self._lock:
                if not self._logged_in:
                    await self._login()
            response = await self._http.request(method, self._base + path, raise_for_status=False, **kwargs)
            if response.status_code == 403 and attempt == 0:
                self._logged_in = False
                continue
            break
        if response.is_success or (missing_ok and response.status_code == 404):
            return response
        error = TemporaryError if response.status_code >= 500 else PluginError
        raise error(f"qBittorrent answered HTTP {response.status_code} to {path}", status_code=response.status_code)

    async def version(self) -> str:
        return (await self.call("GET", "app/version")).text.strip()

    async def save_path(self) -> str:
        return (await self.call("GET", "app/defaultSavePath")).text.strip()

    async def info(self, torrent: str) -> dict[str, Any] | None:
        rows = (await self.call("GET", "torrents/info", params={"hashes": torrent})).json()
        return rows[0] if rows else None

    async def files(self, torrent: str) -> list[dict[str, Any]]:
        response = await self.call("GET", "torrents/files", params={"hash": torrent}, missing_ok=True)
        if response.status_code == 404:
            return []
        return [{**f, "index": f.get("index", i)} for i, f in enumerate(response.json())]

    async def add(self, category: str, *, torrent: bytes | None = None, magnet: str | None = None) -> None:
        """Add a torrent; a .torrent file is added stopped so that its files can be chosen first."""
        if category not in (await self.call("GET", "torrents/categories")).json():
            await self.call("POST", "torrents/createCategory", data={"category": category})
        data = {"category": category}
        if torrent is not None:
            data |= {"stopped": "true", "paused": "true"}  # qBittorrent 5 / 4
            response = await self.call("POST", "torrents/add", data=data, files={"torrents": ("panel.torrent", torrent, "application/x-bittorrent")})
        else:
            response = await self.call("POST", "torrents/add", data=data | {"urls": magnet or ""})
        if response.text.strip() == "Fails.":
            raise PluginError("qBittorrent refused the torrent")

    async def set_priority(self, torrent: str, indexes: list[int], priority: int) -> None:
        if indexes:
            await self.call("POST", "torrents/filePrio", data={"hash": torrent, "id": "|".join(map(str, indexes)), "priority": priority})

    async def _switch(self, torrent: str, action: str, legacy: str) -> None:
        response = await self.call("POST", f"torrents/{action}", data={"hashes": torrent}, missing_ok=True)
        if response.status_code == 404:  # qBittorrent 4
            await self.call("POST", f"torrents/{legacy}", data={"hashes": torrent})

    async def start(self, torrent: str) -> None:
        await self._switch(torrent, "start", "resume")

    async def stop(self, torrent: str) -> None:
        await self._switch(torrent, "stop", "pause")

    async def delete(self, torrent: str) -> None:
        await self.call("POST", "torrents/delete", data={"hashes": torrent, "deleteFiles": "true"})
