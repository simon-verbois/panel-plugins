"""Each torrent client speaks its own protocol and answers in the vocabulary the source expects."""

import json
import xmlrpc.client

import httpx
import pytest
import respx
from helpers import make_plugin
from panel.sdk import AuthenticationError
from panel.sdk.http import PluginHttpClient
from panel_prowlarr import ProwlarrSource
from panel_prowlarr.clients import CLIENTS
from panel_prowlarr.plugin import ProwlarrConfig

FILES = [{"index": 0, "name": "Kingdom/T01.cbz", "size": 100, "progress": 1.0, "priority": 0}]


def client(kind: str, url: str, password: str = "pw"):
    return CLIENTS[kind](PluginHttpClient(max_retries=0), url, "user", password)


def test_settings_of_version_1_0_are_read_as_qbittorrent():
    old = {"url": "http://p", "api_key": "k", "qbittorrent_url": "http://qbit", "qbittorrent_username": "me", "qbittorrent_password": "enc:x"}
    assert ProwlarrConfig.upgrade(old) == {"url": "http://p", "api_key": "k", "client_url": "http://qbit", "client_username": "me", "client_password": "enc:x"}
    config = ProwlarrConfig.model_validate(old)
    assert (config.client, config.client_url, config.client_password.get_secret_value()) == ("qbittorrent", "http://qbit", "enc:x")


@pytest.mark.parametrize("kind", ["qbittorrent", "transmission", "deluge", "rtorrent"])
async def test_the_source_drives_the_chosen_client(kind):
    plugin = await make_plugin(ProwlarrSource, url="http://p", api_key="k", client=kind, client_url="http://client:1234")
    assert type(plugin._client) is CLIENTS[kind]


@respx.mock
async def test_transmission():
    calls = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.headers["X-Transmission-Session-Id"] != "session":
            return httpx.Response(409, headers={"X-Transmission-Session-Id": "session"})
        body = json.loads(request.content)
        calls.append((body["method"], body["arguments"]))
        arguments = {
            "session-get": {"download-dir": "/done", "incomplete-dir": "/part", "incomplete-dir-enabled": True, "version": "4"},
            "torrent-get": {"torrents": [{
                "status": 0, "error": 2, "labels": ["panel"], "downloadDir": "/done",
                "files": [{"name": "Kingdom/T01.cbz", "length": 100, "bytesCompleted": 100}], "fileStats": [{"wanted": False}],
            }]},
        }.get(body["method"], {})
        return httpx.Response(200, json={"result": "success", "arguments": arguments})

    respx.post("http://tr:9091/transmission/rpc").mock(side_effect=answer)
    transmission = client("transmission", "http://tr:9091/")
    assert await transmission.info("abc") == {"state": "pausedDL", "category": "panel", "save_path": "/done", "download_path": "/part"}
    assert await transmission.files("abc") == FILES
    calls.clear()
    await transmission.set_priority("abc", [], 0)  # an empty list would mean every file
    assert not calls
    await transmission.add("panel", torrent_id="abc", torrent=b"d")
    await transmission.set_priority("abc", [0], 0)
    assert calls == [
        ("torrent-add", {"metainfo": "ZA==", "paused": True}),
        ("torrent-set", {"ids": ["abc"], "labels": ["panel"]}),
        ("torrent-set", {"ids": ["abc"], "files-unwanted": [0]}),
    ]


@respx.mock
async def test_deluge():
    calls = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method, params = body["method"], body["params"]
        calls.append((method, params))
        status = {"state": "Seeding", "download_location": "/done", "files": [{"index": 0, "path": "Kingdom/T01.cbz", "size": 100}],
                  "file_progress": [1.0], "file_priorities": [0]}
        result = {
            "auth.login": params == ["pw"],
            "web.connected": False,
            "web.get_hosts": [["host", "127.0.0.1", 58846, "localclient"]],
            "core.get_torrent_status": {key: status[key] for key in params[1] if key in status} if method == "core.get_torrent_status" else None,
            "core.get_enabled_plugins": [],
        }.get(method)
        return httpx.Response(200, json={"result": result, "error": None, "id": 1})

    respx.post("http://deluge:8112/json").mock(side_effect=answer)
    deluge = client("deluge", "http://deluge:8112")
    assert await deluge.info("abc") == {"state": "downloading", "category": "", "save_path": "/done", "download_path": None}
    assert ("web.connect", ["host"]) in calls
    assert await deluge.files("abc") == FILES
    await deluge.set_priority("abc", [0], 1)
    assert calls[-1] == ("core.set_torrent_options", [["abc"], {"file_priorities": [4]}])
    calls.clear()
    await deluge.add("panel", torrent_id="abc", magnet="magnet:?x")  # without the Label plugin
    assert [method for method, _ in calls] == ["core.add_torrent_magnet", "core.get_enabled_plugins"]
    with pytest.raises(AuthenticationError):
        await client("deluge", "http://deluge:8112", "wrong").version()


@respx.mock
async def test_rtorrent():
    calls = []

    def answer(request: httpx.Request) -> httpx.Response:
        params, method = xmlrpc.client.loads(request.content)
        calls.append((method, params))
        result = {
            "d.custom1": "panel", "d.hashing": 0, "d.state": 0, "d.directory": "/done/Kingdom", "d.is_multi_file": 1,
            "f.multicall": [["T01.cbz", 100, 4, 4, 0]],
        }.get(method, 0)
        return httpx.Response(200, content=xmlrpc.client.dumps((result,), methodresponse=True).encode())

    respx.post("http://rt/RPC2").mock(side_effect=answer)
    rtorrent = client("rtorrent", "http://rt/RPC2")
    assert await rtorrent.info("abc") == {"state": "pausedDL", "category": "panel", "save_path": "/done", "download_path": None}
    assert await rtorrent.files("abc") == FILES
    await rtorrent.set_priority("abc", [0], 1)
    assert calls[-2:] == [("f.priority.set", ("ABC:f0", 1)), ("d.update_priorities", ("ABC",))]


@respx.mock
@pytest.mark.parametrize("kind", ["transmission", "rtorrent"])
async def test_a_refused_password_is_reported(kind):
    respx.post(url__startswith="http://client").respond(401)
    with pytest.raises(AuthenticationError):
        await client(kind, "http://client/x").version()
