"""The torrent clients Panel can drive, behind one interface.

Every client answers in the same vocabulary, the one of qBittorrent:

* ``info``: ``state`` (``error``, ``moving``, ``pausedDL``, ``queuedDL``, ``checkingDL``, ``downloading``...),
  ``category``, ``save_path`` and ``download_path`` (folder of unfinished files, if any); ``None`` if unknown;
* ``files``: ``index``, ``name`` (relative to ``save_path``, torrent folder included), ``size``,
  ``progress`` (0 to 1) and ``priority`` (0: not wanted).
"""

from __future__ import annotations

import asyncio
import base64
import posixpath
import xml.parsers.expat
import xmlrpc.client
from typing import Any, ClassVar
from urllib.parse import urlsplit

import httpx
from panel.sdk import AuthenticationError, PluginError, TemporaryError
from panel.sdk.http import PluginHttpClient


class TorrentClient:
    name: ClassVar[str]

    def __init__(self, http: PluginHttpClient, url: str, username: str, password: str):
        self._http = http
        self._url = url.rstrip("/")
        self._username = username
        self._password = password

    def _check(self, response: httpx.Response, what: str) -> httpx.Response:
        if response.status_code in (401, 403):
            raise AuthenticationError(f"{self.name} refused the user name or password", status_code=response.status_code)
        if not response.is_success:
            error = TemporaryError if response.status_code >= 500 else PluginError
            raise error(f"{self.name} answered HTTP {response.status_code} to {what}", status_code=response.status_code)
        return response

    async def version(self) -> str:
        raise NotImplementedError

    async def save_path(self) -> str:
        raise NotImplementedError

    async def info(self, torrent: str) -> dict[str, Any] | None:
        raise NotImplementedError

    async def files(self, torrent: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def add(self, category: str, *, torrent_id: str, torrent: bytes | None = None, magnet: str | None = None) -> None:
        """Add a torrent; a .torrent file is added stopped so that its files can be chosen first."""
        raise NotImplementedError

    async def set_priority(self, torrent: str, indexes: list[int], priority: int) -> None:
        """``priority`` 0 leaves the files out, 1 downloads them."""
        raise NotImplementedError

    async def start(self, torrent: str) -> None:
        raise NotImplementedError

    async def stop(self, torrent: str) -> None:
        raise NotImplementedError

    async def delete(self, torrent: str) -> None:
        raise NotImplementedError


class QBittorrent(TorrentClient):
    """Web API v2 (qBittorrent 4.1+)."""

    name = "qBittorrent"

    def __init__(self, http: PluginHttpClient, url: str, username: str, password: str):
        super().__init__(http, url, username or "admin", password)
        self._base = self._url + "/api/v2/"
        self._lock = asyncio.Lock()
        self._logged_in = False

    async def _login(self) -> None:
        credentials = {"username": self._username, "password": self._password}
        response = await self._http.post(self._base + "auth/login", data=credentials, raise_for_status=False)
        if response.status_code == 403:
            raise AuthenticationError("qBittorrent has banned this address after too many failed logins", status_code=403)
        if not response.is_success or response.text.strip() == "Fails.":
            raise AuthenticationError("qBittorrent refused the user name or password", status_code=response.status_code)
        self._logged_in = True

    async def _call(self, method: str, path: str, *, missing_ok: bool = False, **kwargs: Any) -> httpx.Response:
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
        if missing_ok and response.status_code == 404:
            return response
        return self._check(response, path)

    async def version(self) -> str:
        return (await self._call("GET", "app/version")).text.strip()

    async def save_path(self) -> str:
        return (await self._call("GET", "app/defaultSavePath")).text.strip()

    async def info(self, torrent: str) -> dict[str, Any] | None:
        rows = (await self._call("GET", "torrents/info", params={"hashes": torrent})).json()
        return rows[0] if rows else None

    async def files(self, torrent: str) -> list[dict[str, Any]]:
        response = await self._call("GET", "torrents/files", params={"hash": torrent}, missing_ok=True)
        if response.status_code == 404:
            return []
        return [{**f, "index": f.get("index", i)} for i, f in enumerate(response.json())]

    async def add(self, category: str, *, torrent_id: str, torrent: bytes | None = None, magnet: str | None = None) -> None:
        if category not in (await self._call("GET", "torrents/categories")).json():
            await self._call("POST", "torrents/createCategory", data={"category": category})
        data = {"category": category}
        if torrent is not None:
            data |= {"stopped": "true", "paused": "true"}  # qBittorrent 5 / 4
            response = await self._call("POST", "torrents/add", data=data, files={"torrents": ("panel.torrent", torrent, "application/x-bittorrent")})
        else:
            response = await self._call("POST", "torrents/add", data=data | {"urls": magnet or ""})
        if response.text.strip() == "Fails.":
            raise PluginError("qBittorrent refused the torrent")

    async def set_priority(self, torrent: str, indexes: list[int], priority: int) -> None:
        if indexes:
            await self._call("POST", "torrents/filePrio", data={"hash": torrent, "id": "|".join(map(str, indexes)), "priority": priority})

    async def _switch(self, torrent: str, action: str, legacy: str) -> None:
        response = await self._call("POST", f"torrents/{action}", data={"hashes": torrent}, missing_ok=True)
        if response.status_code == 404:  # qBittorrent 4
            await self._call("POST", f"torrents/{legacy}", data={"hashes": torrent})

    async def start(self, torrent: str) -> None:
        await self._switch(torrent, "start", "resume")

    async def stop(self, torrent: str) -> None:
        await self._switch(torrent, "stop", "pause")

    async def delete(self, torrent: str) -> None:
        await self._call("POST", "torrents/delete", data={"hashes": torrent, "deleteFiles": "true"})


class Transmission(TorrentClient):
    """RPC of Transmission 3 and 4; the category is a label."""

    name = "Transmission"

    def __init__(self, http: PluginHttpClient, url: str, username: str, password: str):
        super().__init__(http, url, username, password)
        path = urlsplit(self._url).path
        if not path:
            self._url += "/transmission/rpc"
        elif path.endswith("/transmission"):
            self._url += "/rpc"
        self._session = ""

    async def _call(self, method: str, **arguments: Any) -> dict[str, Any]:
        auth = httpx.BasicAuth(self._username, self._password) if self._username or self._password else None
        for _ in range(2):
            response = await self._http.post(
                self._url, json={"method": method, "arguments": arguments}, auth=auth,
                headers={"X-Transmission-Session-Id": self._session}, raise_for_status=False,
            )
            if response.status_code != 409:  # CSRF protection: the answer carries the session id to use
                break
            self._session = response.headers.get("X-Transmission-Session-Id", "")
        data = self._check(response, method).json()
        if data.get("result") != "success":
            raise PluginError(f"Transmission refused {method}: {data.get('result')}")
        return data.get("arguments", {})

    async def _torrent(self, torrent: str, *fields: str) -> dict[str, Any] | None:
        rows = (await self._call("torrent-get", ids=[torrent], fields=list(fields))).get("torrents", [])
        return rows[0] if rows else None

    async def version(self) -> str:
        return str((await self._call("session-get"))["version"])

    async def save_path(self) -> str:
        return str((await self._call("session-get"))["download-dir"])

    async def info(self, torrent: str) -> dict[str, Any] | None:
        row = await self._torrent(torrent, "status", "error", "labels", "downloadDir")
        if row is None:
            return None
        session = await self._call("session-get")
        status = row["status"]
        state = {0: "pausedDL", 1: "checkingDL", 2: "checkingDL", 3: "queuedDL"}.get(status, "downloading")
        labels = row.get("labels") or []
        return {
            "state": "error" if row.get("error") == 3 else state,  # 1 and 2 are tracker troubles
            "category": labels[0] if labels else "",
            "save_path": row["downloadDir"],
            "download_path": session.get("incomplete-dir") if session.get("incomplete-dir-enabled") else None,
        }

    async def files(self, torrent: str) -> list[dict[str, Any]]:
        row = await self._torrent(torrent, "files", "fileStats")
        if row is None:
            return []
        return [
            {
                "index": i, "name": f["name"], "size": f["length"],
                "progress": f["bytesCompleted"] / f["length"] if f["length"] else 1.0,
                "priority": 1 if stats["wanted"] else 0,
            }
            for i, (f, stats) in enumerate(zip(row["files"], row["fileStats"], strict=True))
        ]

    async def add(self, category: str, *, torrent_id: str, torrent: bytes | None = None, magnet: str | None = None) -> None:
        if torrent is not None:
            await self._call("torrent-add", metainfo=base64.b64encode(torrent).decode(), paused=True)
        else:
            await self._call("torrent-add", filename=magnet or "")
        await self._call("torrent-set", ids=[torrent_id], labels=[category])

    async def set_priority(self, torrent: str, indexes: list[int], priority: int) -> None:
        if indexes:  # an empty list would mean every file
            await self._call("torrent-set", ids=[torrent], **{"files-wanted" if priority else "files-unwanted": indexes})

    async def start(self, torrent: str) -> None:
        await self._call("torrent-start", ids=[torrent])

    async def stop(self, torrent: str) -> None:
        await self._call("torrent-stop", ids=[torrent])

    async def delete(self, torrent: str) -> None:
        await self._call("torrent-remove", ids=[torrent], **{"delete-local-data": True})


class Deluge(TorrentClient):
    """JSON-RPC of the Deluge 2 web interface (password only); the category needs the Label plugin."""

    name = "Deluge"

    def __init__(self, http: PluginHttpClient, url: str, username: str, password: str):
        super().__init__(http, url, username, password)
        if not self._url.endswith("/json"):
            self._url += "/json"
        self._lock = asyncio.Lock()
        self._ready = False

    async def _rpc(self, method: str, *params: Any) -> tuple[Any, dict[str, Any] | None]:
        response = await self._http.post(self._url, json={"method": method, "params": list(params), "id": 1}, raise_for_status=False)
        data = self._check(response, method).json()
        return data.get("result"), data.get("error")

    async def _connect(self) -> None:
        """Log in to the web interface, and have it connect to its daemon if it has not."""
        result, _ = await self._rpc("auth.login", self._password)
        if not result:
            raise AuthenticationError("Deluge refused the password", status_code=401)
        connected, _ = await self._rpc("web.connected")
        if not connected:
            hosts, _ = await self._rpc("web.get_hosts")
            if not hosts:
                raise TemporaryError("The Deluge web interface knows no daemon")
            await self._rpc("web.connect", hosts[0][0])
        self._ready = True

    async def _call(self, method: str, *params: Any) -> Any:
        for attempt in range(2):
            async with self._lock:
                if not self._ready:
                    await self._connect()
            result, error = await self._rpc(method, *params)
            if not error:
                return result
            if attempt == 0 and error.get("code") in (1, 2):  # session expired, or daemon disconnected
                self._ready = False
                continue
            raise PluginError(f"Deluge refused {method}: {error.get('message')}")

    async def _status(self, torrent: str, *keys: str) -> dict[str, Any]:
        return await self._call("core.get_torrent_status", torrent, list(keys)) or {}

    async def _labels(self) -> bool:
        return "Label" in await self._call("core.get_enabled_plugins")

    async def version(self) -> str:
        return str(await self._call("daemon.get_version"))

    async def save_path(self) -> str:
        return str(await self._call("core.get_config_value", "download_location"))

    async def info(self, torrent: str) -> dict[str, Any] | None:
        row = await self._status(torrent, "state", "download_location", "label")
        if not row:
            return None
        states = {"Error": "error", "Paused": "pausedDL", "Queued": "queuedDL", "Checking": "checkingDL", "Allocating": "allocating", "Moving": "moving"}
        return {
            "state": states.get(row["state"], "downloading"), "category": row.get("label", ""),
            "save_path": row["download_location"], "download_path": None,
        }

    async def files(self, torrent: str) -> list[dict[str, Any]]:
        row = await self._status(torrent, "files", "file_progress", "file_priorities")
        files, progress, priorities = (row.get(k) or [] for k in ("files", "file_progress", "file_priorities"))
        return [
            {
                "index": f["index"], "name": f["path"], "size": f["size"],
                "progress": progress[i] if i < len(progress) else 0.0,
                "priority": priorities[i] if i < len(priorities) else 1,
            }
            for i, f in enumerate(files)
        ]

    async def add(self, category: str, *, torrent_id: str, torrent: bytes | None = None, magnet: str | None = None) -> None:
        if torrent is not None:
            await self._call("core.add_torrent_file", "panel.torrent", base64.b64encode(torrent).decode(), {"add_paused": True})
        else:
            await self._call("core.add_torrent_magnet", magnet or "", {})
        if await self._labels():
            label = category.lower()
            if label not in await self._call("label.get_labels"):
                await self._call("label.add", label)
            await self._call("label.set_torrent", torrent_id, label)

    async def set_priority(self, torrent: str, indexes: list[int], priority: int) -> None:
        if not indexes:
            return
        priorities = list((await self._status(torrent, "file_priorities")).get("file_priorities") or [])
        for index in indexes:
            priorities[index] = 4 if priority else 0  # 4: normal
        await self._call("core.set_torrent_options", [torrent], {"file_priorities": priorities})

    async def start(self, torrent: str) -> None:
        await self._call("core.resume_torrent", torrent)

    async def stop(self, torrent: str) -> None:
        await self._call("core.pause_torrent", torrent)

    async def delete(self, torrent: str) -> None:
        await self._call("core.remove_torrent", torrent, True)


class RTorrent(TorrentClient):
    """XML-RPC over HTTP (the ``/RPC2`` of a web server, or ruTorrent's ``httprpc``); the category is ``custom1``."""

    name = "rTorrent"

    async def _call(self, method: str, *params: Any, missing_ok: bool = False) -> Any:
        auth = httpx.BasicAuth(self._username, self._password) if self._username or self._password else None
        response = await self._http.post(
            self._url, content=xmlrpc.client.dumps(params, method).encode(), auth=auth,
            headers={"Content-Type": "text/xml"}, raise_for_status=False,
        )
        self._check(response, method)
        try:
            return xmlrpc.client.loads(response.content, use_builtin_types=True)[0][0]
        except xmlrpc.client.Fault as exc:
            if missing_ok:
                return None
            raise PluginError(f"rTorrent refused {method}: {exc.faultString}") from exc
        except (xml.parsers.expat.ExpatError, IndexError) as exc:
            raise PluginError("The rTorrent address does not answer XML-RPC") from exc

    async def version(self) -> str:
        return str(await self._call("system.client_version"))

    async def save_path(self) -> str:
        return str(await self._call("directory.default"))

    async def info(self, torrent: str) -> dict[str, Any] | None:
        key = torrent.upper()
        label = await self._call("d.custom1", key, missing_ok=True)
        if label is None:
            return None
        if await self._call("d.hashing", key):
            state = "checkingDL"
        else:
            state = "downloading" if await self._call("d.state", key) else "pausedDL"
        return {"state": state, "category": label, "save_path": (await self._layout(key))[0], "download_path": None}

    async def _layout(self, key: str) -> tuple[str, str]:
        """``(save path, torrent folder)``: rTorrent's directory includes the folder of a multi-file torrent."""
        directory = str(await self._call("d.directory", key)).rstrip("/")
        if await self._call("d.is_multi_file", key):
            return posixpath.dirname(directory), posixpath.basename(directory)
        return directory, ""

    async def files(self, torrent: str) -> list[dict[str, Any]]:
        key = torrent.upper()
        rows = await self._call("f.multicall", key, "", "f.path=", "f.size_bytes=", "f.completed_chunks=", "f.size_chunks=", "f.priority=", missing_ok=True)
        if not rows or (len(rows) == 1 and rows[0][0].endswith(".meta")):  # a magnet still looking for its metadata
            return []
        folder = (await self._layout(key))[1]
        return [
            {"index": i, "name": posixpath.join(folder, path), "size": size, "progress": done / chunks if chunks else 1.0, "priority": priority}
            for i, (path, size, done, chunks, priority) in enumerate(rows)
        ]

    async def add(self, category: str, *, torrent_id: str, torrent: bytes | None = None, magnet: str | None = None) -> None:
        label = f'd.custom1.set="{category}"'
        if torrent is not None:
            await self._call("load.raw", "", xmlrpc.client.Binary(torrent), label)
        else:  # a magnet only fetches its metadata once started
            await self._call("load.start", "", magnet or "", label)
        for _ in range(20):  # loading is asynchronous
            if await self._call("d.hash", torrent_id.upper(), missing_ok=True):
                return
            await asyncio.sleep(0.25)
        raise PluginError("rTorrent did not load the torrent")

    async def set_priority(self, torrent: str, indexes: list[int], priority: int) -> None:
        key = torrent.upper()
        for index in indexes:
            await self._call("f.priority.set", f"{key}:f{index}", 1 if priority else 0)
        if indexes:
            await self._call("d.update_priorities", key)

    async def start(self, torrent: str) -> None:
        await self._call("d.open", torrent.upper())
        await self._call("d.start", torrent.upper())

    async def stop(self, torrent: str) -> None:
        await self._call("d.stop", torrent.upper())

    async def delete(self, torrent: str) -> None:
        """rTorrent forgets the torrent but keeps its files; Panel only deletes one it has just added."""
        await self._call("d.erase", torrent.upper())


CLIENTS: dict[str, type[TorrentClient]] = {"qbittorrent": QBittorrent, "transmission": Transmission, "deluge": Deluge, "rtorrent": RTorrent}
