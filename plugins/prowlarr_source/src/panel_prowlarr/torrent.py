"""What a torrent client needs to know about .torrent files and magnet links."""

from __future__ import annotations

import base64
import hashlib
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from panel.sdk import PluginError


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
