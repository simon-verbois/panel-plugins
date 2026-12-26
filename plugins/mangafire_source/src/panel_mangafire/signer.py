"""MangaFire's API, through the JavaScript the site itself signs its requests with.

Every request carries a token and every answer is encrypted. Both are done by one of the site's scripts, loaded here in
Panel's JavaScript sandbox: it has no access to anything, the requests are made by Panel.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
from time import monotonic
from typing import Any

from panel.sdk import NotFoundError, PluginContext, PluginError
from panel.sdk.reader import allowed_url, public_request
from panel.sdk.sandbox import JsSandbox

ASSETS = ("mfcdn.nl",)
_REFRESH_SECONDS = 6 * 3600
_MAIN = re.compile(r'<script[^>]+src="(https://[^"]+/main-[\w-]+\.js)"')
_IMPORT = re.compile(r'(?:from|import)\s*"\./([\w.-]+\.js)"')
_SIGNER = re.compile(r'import\{([^}]*)\}from"\./(polyfill-[\w.-]+\.js)"')
_SIGN = re.compile(r"interceptors\.request\.use\(([\w$]+)=>([\w$]+)\(\1,")
_DECRYPT = re.compile(r"interceptors\.response\.use\(([\w$]+)=>\((?:[\w$]+\(\1\),)*([\w$]+)\(\1\)\)")

# What the script looks for in a browser.
_BROWSER = """
const store = new Map();
const storage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) };
const element = () => ({ style: {}, setAttribute() {}, getAttribute: () => null, appendChild() {}, getContext: () => null });
class XMLHttpRequest { open() {} send() {} setRequestHeader() {} addEventListener() {} }
Object.assign(XMLHttpRequest.prototype, { readyState: 0, status: 0, response: null, responseText: "", responseURL: "",
  withCredentials: false, timeout: 0, onreadystatechange: null, onloadend: null });
const globals = {
  window: globalThis, self: globalThis, localStorage: storage, sessionStorage: storage, XMLHttpRequest,
  XMLHttpRequestUpload: class {}, Document: class {}, HTMLElement: class {}, Element: class {}, Node: class {},
  MutationObserver: class { observe() {} }, screen: { width: 1920, height: 1080, colorDepth: 24 }, history: { length: 1 },
  addEventListener() {}, removeEventListener() {},
  location: new URL("SITE/browse"),
  navigator: { userAgent: "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
    appCodeName: "Mozilla", appName: "Netscape", product: "Gecko", vendor: "Google Inc.", language: "en-US", languages: ["en-US"],
    platform: "Linux x86_64", webdriver: false, hardwareConcurrency: 8, onLine: true, cookieEnabled: true },
  document: { cookie: "", referrer: "", documentElement: element(), head: element(), body: element(), createElement: element,
    querySelector: () => null, addEventListener() {} },
};
for (const [name, value] of Object.entries(globals)) Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
"""

_ENTRY = """
import "./browser.js";
import { SIGN as sign, DECRYPT as decrypt } from "./POLYFILL";
const address = (config) => {
  const url = new URL((config.baseURL ?? "") + config.url, "SITE");
  for (const [key, value] of Object.entries(config.params ?? {})) {
    if (value && typeof value === "object") for (const [sub, part] of Object.entries(value)) url.searchParams.append(`${key}[${sub}]`, part);
    else if (value !== undefined) url.searchParams.append(key, value);
  }
  return url.pathname + url.search;
};
const signed = new Map();
export default async (input) => {
  if (input.path) {
    const config = await sign({ baseURL: "/api/v2", url: input.path, method: "get", params: input.params, headers: {} }, address);
    signed.set(config.url, config);
    return config.url;
  }
  const config = signed.get(input.url);
  signed.delete(input.url);
  const data = Uint8Array.from(atob(input.body), (c) => c.charCodeAt(0)).buffer;
  return (await decrypt({ data, status: input.status, headers: input.headers, config, request: {} })).data;
};
"""


class SiteApi:
    def __init__(self, ctx: PluginContext, site: str):
        self.ctx = ctx
        self.site = site
        self._box: JsSandbox | None = None
        self._loaded = 0.0
        # A token and its answer are handled by the same loaded script.
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        async with self._lock:
            await self._drop()

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        async with self._lock:
            if self._box is None or monotonic() - self._loaded > _REFRESH_SECONDS:
                await self._load()
            assert self._box
            try:
                return await self._get(self._box, path, params or {})
            except NotFoundError:
                raise
            except PluginError:
                # The site may have published a new script.
                await self._drop()
                raise

    async def _get(self, box: JsSandbox, path: str, params: dict[str, Any]) -> Any:
        url = await box.call({"path": path, "params": params})
        if not isinstance(url, str) or not url.startswith(f"{self.site}/api/v2/"):
            raise PluginError("MangaFire's script did not sign the request.")
        response = await public_request(
            self.ctx, url, headers={"Accept": "application/json", "Referer": f"{self.site}/browse"}, raise_for_status=False,
        )
        if response.status_code == 404:
            raise NotFoundError("Not found on MangaFire")
        if response.status_code != 200:
            raise PluginError(f"MangaFire refused the request (HTTP {response.status_code}).")
        if not response.headers.get("x-enc"):
            return response.json()
        data = await box.call({
            "url": url, "status": response.status_code, "headers": dict(response.headers),
            "body": base64.b64encode(response.content).decode("ascii"),
        })
        return json.loads(data) if isinstance(data, str) else data

    async def _asset(self, url: str) -> str:
        if not allowed_url(url, ASSETS):
            raise PluginError("MangaFire serves its scripts from an unexpected address.")
        return (await public_request(self.ctx, url)).text

    async def _load(self) -> None:
        await self._drop()
        page = (await public_request(self.ctx, f"{self.site}/browse")).text
        if not (found := _MAIN.search(page)):
            raise PluginError("MangaFire changed: its main script was not found.")
        main_url = found[1]
        main = await self._asset(main_url)
        signer, sign, decrypt = _SIGNER.search(main), _SIGN.search(main), _DECRYPT.search(main)
        if not (signer and sign and decrypt):
            raise PluginError("MangaFire changed: the way it signs its requests was not recognised.")
        # ``a as M``: the name the script exports, by the name the main script gives it.
        exported = {parts[-1]: parts[0] for item in signer[1].split(",") if (parts := item.split(" as "))}
        if sign[2] not in exported or decrypt[2] not in exported:
            raise PluginError("MangaFire changed: the way it signs its requests was not recognised.")

        modules: dict[str, str] = {"browser.js": _BROWSER.replace("SITE", self.site)}
        base = main_url.rsplit("/", 1)[0]

        async def add(name: str, depth: int = 0) -> None:
            if name in modules:
                return
            if depth > 3:
                raise PluginError("MangaFire changed: its scripts were not recognised.")
            source = await self._asset(f"{base}/{name}")
            for dependency in _IMPORT.findall(source):
                await add(dependency, depth + 1)
            modules[name] = source

        await add(signer[2])
        modules["entry.js"] = (
            _ENTRY.replace("SIGN as", f"{exported[sign[2]]} as").replace("DECRYPT as", f"{exported[decrypt[2]]} as")
            .replace("POLYFILL", signer[2]).replace("SITE", self.site)
        )
        self._box = JsSandbox(modules)
        self._loaded = monotonic()

    async def _drop(self) -> None:
        if self._box:
            await self._box.close()
            self._box = None
